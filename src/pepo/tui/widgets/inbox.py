"""Activity inbox: what needed you, what finished and what failed, newest first, with read marks
(activity.list / activity.read, live through activity.changed). Opened from the palette.

Filters: All / Needs you / Done / Failed (Tab cycles). Enter opens the subject (item:<uid> -> the
item view, agent:<id> -> that agent, access:<id> -> the access request) and marks it read; a marks everything shown as read.
Read marks are one-way.
"""

from __future__ import annotations

import logging
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from pepo.contracts.models import ActivityEntry
from pepo.contracts.status import LOOK_DONE, LOOK_FAILED, LOOK_QUESTION
from pepo.tui import ext, glyphs
from pepo.tui.i18n import t
from pepo.tui.state import RELATIVE_TIMES, relative_time
from pepo.tui.theme import TOKENS

from .rows import two_sided

log = logging.getLogger("pepo.tui.inbox")

DIM = TOKENS["section-label"]
FILTERS: list[str | None] = [None, "needs_you", "done", "failed"]
LOOKS = {"needs_you": LOOK_QUESTION, "done": LOOK_DONE, "failed": LOOK_FAILED}


class Inbox(Vertical):
    """The inbox body; InboxScreen wraps it as a modal, a host may also mount it directly."""

    DEFAULT_CSS = """
    Inbox { height: auto; max-height: 30; width: 90; background: $pane-panel; padding: 1 2; }
    Inbox .inbox-title { color: $section-label; text-style: bold; height: 1; }
    Inbox .inbox-filters { height: 1; margin: 1 0 0 0; }
    Inbox OptionList { border: none; background: $pane-panel; height: auto; max-height: 22;
        margin: 1 0 0 0; padding: 0; }
    Inbox OptionList:focus { border: none; }
    Inbox OptionList > .option-list--option-highlighted { background: $pane-row-focus; }
    Inbox .inbox-empty { color: $text-muted; height: 1; margin: 1 0 0 0; }
    Inbox .inbox-keys { color: $text-muted; height: 1; margin: 1 0 0 0; }
    """
    BINDINGS = [
        Binding("tab", "filter(1)", show=False, priority=True),
        Binding("shift+tab", "filter(-1)", show=False, priority=True),
        Binding("a", "read_all", show=False),
    ]

    def __init__(self, ctx: ext.ViewContext, on_open: Any = None) -> None:
        super().__init__(id="inbox", classes=RELATIVE_TIMES)
        self.ctx = ctx
        self.on_open = on_open
        self.kind: str | None = None
        self.entries: list[ActivityEntry] = []
        self.unread = 0
        self._off: Any = None

    def compose(self) -> ComposeResult:
        yield Static(t("items.inbox.title").upper(), classes="inbox-title", id="inbox-title")
        yield Static("", classes="inbox-filters", id="inbox-filters")
        yield OptionList(id="inbox-list")
        yield Static(t("items.inbox.empty"), classes="inbox-empty", id="inbox-empty")
        yield Static(t("items.inbox.keys"), classes="inbox-keys")

    async def on_mount(self) -> None:
        self._off = self.ctx.on_event(["activity.changed"], self._on_event)
        await self.load()
        self.query_one(OptionList).focus()

    def on_unmount(self) -> None:
        if self._off:
            self._off()

    async def load(self) -> None:
        params: dict[str, Any] = {"limit": 100}
        if self.kind:
            params["kind"] = self.kind
        try:
            res = await self.ctx.client.call("activity.list", params)
        except Exception:
            log.exception("activity.list failed")
            res = {"entries": []}
        self.entries = [ActivityEntry.model_validate(e) for e in res["entries"]]
        self.render_rows()

    async def _on_event(self, topic: str, data: dict[str, Any]) -> None:
        self.unread = int(data.get("unread", self.unread))
        entry = data.get("entry")
        if entry and (self.kind is None or entry.get("kind") == self.kind):
            self.entries.insert(0, ActivityEntry.model_validate(entry))
        read = set(data.get("read_ids") or [])
        if read:
            self.entries = [
                e.model_copy(update={"read": True}) if e.id in read else e for e in self.entries
            ]
        self.render_rows()

    def render_rows(self) -> None:
        now = self.ctx.now()
        filt = Text()
        for i, k in enumerate(FILTERS):
            if i:
                filt.append("   ")
            word = t(f"items.inbox.filter.{k or 'all'}")
            filt.append(word, "bold underline" if k == self.kind else DIM)
        self.query_one("#inbox-filters", Static).update(filt)
        ol = self.query_one(OptionList)
        hl = ol.highlighted
        ol.clear_options()
        width = self._width()
        for e in self.entries:
            ol.add_option(Option(self._row(e, now, width), id=e.id))
        if self.entries:
            ol.highlighted = min(hl or 0, len(self.entries) - 1)
        self.query_one("#inbox-empty", Static).display = not self.entries

    def _width(self) -> int:
        return max(40, (self.query_one(OptionList).content_region.width or 84) - 1)

    def _row(self, e: ActivityEntry, now: int, width: int) -> Text:
        look = LOOKS[e.kind]
        left = Text()
        left.append(f"{glyphs.g(glyphs.DOT)} " if not e.read else "  ", TOKENS["focus-bar"])
        left.append(f"{glyphs.sym(look.glyph)} ", TOKENS[look.color])
        left.append(e.title, "" if not e.read else DIM)
        return two_sided(left, Text(relative_time(e.at, now), DIM), width)

    def refresh_times(self) -> None:
        """The app's 30 s tick: new time text in place, keeping the highlight and scroll."""
        if not self.is_mounted:
            return
        ol = self.query_one(OptionList)
        now, width = self.ctx.now(), self._width()
        for e in self.entries:
            row = self._row(e, now, width)
            if ol.get_option(e.id).prompt != row:
                ol.replace_option_prompt(e.id, row)

    async def action_filter(self, step: int) -> None:
        i = FILTERS.index(self.kind)
        self.kind = FILTERS[(i + step) % len(FILTERS)]
        await self.load()

    async def action_read_all(self) -> None:
        ids = [e.id for e in self.entries if not e.read]
        if ids:
            await self.ctx.client.call("activity.read", {"ids": ids})
            self.entries = [e.model_copy(update={"read": True}) for e in self.entries]
            self.render_rows()

    async def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        entry = next((e for e in self.entries if e.id == event.option.id), None)
        if entry is None:
            return
        if not entry.read:
            await self.ctx.client.call("activity.read", {"ids": [entry.id]})
        kind, _, ref = entry.subject.partition(":")
        if self.on_open is not None:
            self.on_open()
        if kind == "item":
            title = glyphs.clip(entry.title, 32)
            await self.ctx.open(ext.OpenView("item", ref, title=title))
        elif kind == "agent":
            await self.ctx.open_agent(ref)
        elif kind == "access":  # v2.3: someone asked a bot for access (lane N's access view)
            await self.ctx.open(ext.OpenView("access", ref, title=entry.title[:32]))


class InboxScreen(ModalScreen[None]):
    DEFAULT_CSS = """
    InboxScreen { align: center top; background: $background 60%; }
    InboxScreen > Inbox { margin: 3 0 0 0; }
    """
    BINDINGS = [Binding("escape", "close", show=False)]

    def __init__(self, ctx: ext.ViewContext) -> None:
        super().__init__()
        self.ctx = ctx

    def compose(self) -> ComposeResult:
        yield Inbox(self.ctx, on_open=self.action_close)

    def action_close(self) -> None:
        if self.is_attached and self.app.screen is self:
            self.dismiss(None)
