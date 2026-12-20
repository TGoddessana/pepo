"""The one line at the top of a worker's terminal or chat that says when it closes, with Keep open:
"Closes 2 min after finishing" while it works, "Finished · closes in 1:42" once it reported.

Port of tmp/orca/src/renderer/src/components/terminal-pane/worker-lifetime/worker-auto-close-banner.tsx
(gone once the worker is kept open or closed). The time comes from Dispatch.auto_close_at and ticks
here, once a second while the line is on screen.

It is a row of its own above the terminal, so the terminal widget gets one row less and tells its
program so, as after any resize: nothing is drawn over it. It never takes the focus: Keep open is a
click, or Ctrl+] then o (the app's prefix works while a program has the keys).
"""

from __future__ import annotations

import logging
from typing import Any

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.css.query import NoMatches
from textual.timer import Timer
from textual.widgets import Static

from pepo.contracts.ids import now_ms
from pepo.contracts.models import Dispatch
from pepo.tui import glyphs
from pepo.tui.i18n import t
from pepo.tui.worker_book import GRACE_MIN, WorkerBook, book_of, countdown

log = logging.getLogger("pepo.tui.worker_strip")


class KeepOpen(Static):
    DEFAULT_CSS = """
    KeepOpen { width: auto; height: 1; padding: 0 1; margin-left: 2; background: $button; }
    KeepOpen:hover { background: $pane-row-focus; text-style: bold; }
    """

    async def on_click(self, event: events.Click) -> None:
        event.stop()
        strip = next((w for w in self.ancestors if isinstance(w, WorkerStrip)), None)
        if strip is not None:
            strip.keep_open()


class WorkerStrip(Horizontal):
    DEFAULT_CSS = """
    WorkerStrip { height: 1; background: $pane-sidebar; padding: 0 1; display: none; }
    WorkerStrip.-shown { display: block; layout: horizontal; }
    WorkerStrip > #strip-text { width: auto; height: 1; color: $text-muted; }
    """

    def __init__(
        self, *, terminal_id: str | None = None, chat_id: str | None = None, **kw: Any
    ) -> None:
        super().__init__(**kw)
        self.terminal_id = terminal_id
        self.chat_id = chat_id
        self.book: WorkerBook | None = None
        self._off: Any = None
        self._timer: Timer | None = None
        self._kept: str | None = None  # a Keep open on its way: that Dispatch

    def compose(self) -> ComposeResult:
        yield Static(id="strip-text", markup=False)
        label = Text(t("orch.close.keep_open"))
        label.append(f" {t('orch.close.key')}", "dim")
        yield KeepOpen(label)

    def on_mount(self) -> None:
        self.book = book_of(self.app)
        if self.book is not None:
            self._off = self.book.watch(self.refresh_state)
        self.refresh_state()

    def on_unmount(self) -> None:
        if self._off:
            self._off()
            self._off = None

    # ------------------------------------------------------------------ state

    @property
    def dispatch(self) -> Dispatch | None:
        if self.book is None:
            return None
        return self.book.worker_of(terminal_id=self.terminal_id, chat_id=self.chat_id)

    def _agent(self) -> str | None:
        state = getattr(self.app, "state", None)
        if state is None or self.terminal_id is None:
            return None
        a = state.agent_for_terminal(self.terminal_id)
        return a.agent if a is not None else None

    def _now(self) -> int:
        return getattr(self.app, "now", now_ms)()

    def refresh_state(self) -> None:
        if not self.is_attached or self.book is None:
            return
        d = self.dispatch
        closes, at = self.book.closing(d, self._agent())
        if d is not None and d.id == self._kept:
            closes = False
        self.set_class(closes, "-shown")
        if closes and at is not None:
            if self._timer is None:
                self._timer = self.set_interval(1, self._tick)
        elif self._timer is not None:
            self._timer.stop()
            self._timer = None
        if not closes:
            return
        if at is None:
            text = t("orch.close.running", minutes=GRACE_MIN)
        else:
            text = t("orch.close.finished", countdown=countdown(at, self._now()))
        try:
            self.query_one("#strip-text", Static).update(glyphs.sym(text))
        except NoMatches:  # not composed yet
            self.call_after_refresh(self.refresh_state)

    def _tick(self) -> None:
        if self.is_on_screen:  # a tab that is not shown reads the time when it is
            self.refresh_state()

    def on_show(self) -> None:
        self.refresh_state()

    # ------------------------------------------------------------------ keep open

    def keep_open(self) -> bool:
        """False when there is nothing to keep open here."""
        d = self.dispatch
        if d is None or not self.has_class("-shown"):
            return False
        self._kept = d.id  # gone at once, back if the daemon refuses (worker-auto-close.ts:236)
        self.refresh_state()
        self.run_worker(self._keep(d), group="keep-open")
        return True

    async def _keep(self, d: Dispatch) -> None:
        try:
            await self.app.client.call(  # type: ignore[attr-defined]
                "orchestration.worker-keep-open", {"dispatch_id": d.id}
            )
        except Exception as e:
            log.info("worker-keep-open %s failed: %s", d.id, e)
            self._kept = None
            if self.is_attached:
                detail = getattr(e, "message", None) or str(e) or type(e).__name__
                self.app.notify(
                    t("orch.close.failed", detail=detail), severity="error", markup=False
                )
                self.refresh_state()
            return
        if self.book is not None:
            now = self.book.dispatches.get(d.id, d)
            self.book.put(now.model_copy(update={"keep_open": True, "auto_close_at": None}))
        self._kept = None
        self.refresh_state()
