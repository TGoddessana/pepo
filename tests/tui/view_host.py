"""Test host: one P2 view (chat, bot chat, room, item) alone in a small app.

It implements ext.Host like PepoApp does, so a view's tests need no sidebar or tab area. When the
view opens something else (ctx.open / ctx.open_agent) it writes the layout through the client
(layout.set with if_rev), which the tests then read back.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Static

import pepo.tui
from pepo.contracts.ids import now_ms
from pepo.contracts.models import LayoutValue
from pepo.contracts.rpc import TOPICS as ALL_TOPICS
from pepo.tui import glyphs
from pepo.tui.ext import RECONNECTED, OpenView, ViewContext, view_factory
from pepo.tui.i18n import t
from pepo.tui.layout_store import aupdate_layout
from pepo.tui.state import add_view_tab, focus_terminal_tab
from pepo.tui.theme import THEMES

log = logging.getLogger("pepo.tui.view")


class ViewApp(App):
    CSS_PATH = str(Path(pepo.tui.__file__).parent / "theme.tcss")
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [Binding("ctrl+q", "quit", show=False)]

    def __init__(
        self,
        kind: str,
        target: str,
        *,
        client: Any = None,
        layout_key: str = "main",
        now: Callable[[], int] | None = None,
    ) -> None:
        super().__init__()
        glyphs.install_ascii_filter(self)
        self.kind = kind
        self.target = target
        self.client = client
        self.layout_key = layout_key
        self.now = now or now_ms
        self._listeners: list[tuple[frozenset[str], Any]] = []
        for th in THEMES:
            self.register_theme(th)
        self.theme = THEMES[0].name

    def compose(self) -> ComposeResult:
        yield Static(t("daemon.starting"), id="view-wait")

    async def on_mount(self) -> None:
        self.run_worker(self._start(), exclusive=True)

    async def _start(self) -> None:
        if self.client is None:
            from pepo.client import AsyncClient

            self.client = AsyncClient(client="tui")
            await self._connect()
        factory = view_factory(self.kind)
        wait = self.query_one("#view-wait", Static)
        if factory is None:
            wait.update(t("view.later", kind=self.kind))
            return
        await wait.remove()
        view = factory(ViewContext(self, self.target))
        await self.mount(view)
        # keys (A accept, 1-9 pick, y/n on cards) go to the focused widget: focus the view, or
        # nothing has focus and the pane looks dead until Tab (found in the hands-on check)
        self.call_after_refresh(self._focus_view, view)

    def _focus_view(self, view: Any) -> None:
        if self.focused is not None:
            return
        if view.can_focus:
            view.focus()
            return
        target = next((w for w in view.query("*") if w.can_focus), None)
        if target is not None:
            target.focus()

    async def _connect(self) -> None:
        while True:
            try:
                await self.client.connect(self._on_event, on_close=self._on_drop)
                await self.client.subscribe(sorted(ALL_TOPICS))
                return
            except (ConnectionError, OSError):
                await asyncio.sleep(2)

    def _on_drop(self) -> None:
        """The daemon went away: reconnect, then tell the view (ext.RECONNECTED) to reload."""
        self.run_worker(self._reconnect(), exclusive=True, group="connect")

    async def _reconnect(self) -> None:
        await self._connect()
        await self._on_event(RECONNECTED, 0, {})

    async def _on_event(self, topic: str, seq: int, data: dict[str, Any]) -> None:
        for topics, cb in list(self._listeners):
            if topic in topics or "*" in topics:
                try:
                    r = cb(topic, data)
                    if asyncio.iscoroutine(r):
                        await r
                except Exception:
                    log.exception("event listener failed (%s)", topic)

    # ------------------------------------------------------------------ ext.Host

    def add_listener(self, topics: list[str], cb: Any) -> Callable[[], None]:
        entry = (frozenset(topics), cb)
        self._listeners.append(entry)

        def off() -> None:
            if entry in self._listeners:
                self._listeners.remove(entry)

        return off

    async def _mutate_layout(self, fn: Callable[[LayoutValue], LayoutValue]) -> None:
        try:
            await aupdate_layout(self.client, self.layout_key, fn)
        except Exception as e:
            self.notify(str(e), severity="error")

    async def open_view(self, ov: OpenView) -> None:
        await self._mutate_layout(lambda v: add_view_tab(v, ov))

    async def open_agent(self, agent_id: str) -> None:
        res = await self.client.call("agent.list", {"include_ended": True})
        a = next((x for x in res.get("agents", []) if x["id"] == agent_id), None)
        if a is None:
            return
        if a.get("chat_session_id") and not a.get("terminal_id"):
            ov = OpenView("agent-session", a["chat_session_id"], group=a.get("worktree_id"))
            await self.open_view(ov)
        elif a.get("terminal_id") and a.get("worktree_id"):
            wt, tid = a["worktree_id"], a["terminal_id"]
            await self._mutate_layout(lambda v: focus_terminal_tab(v, wt, tid))
