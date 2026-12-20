"""Tab strip and the tab area.

TabStrip is a one-line strip (docs/05: only the current tab is bright and underlined, the rest
muted). It is shared by the tab area and the right panel. TabArea is the center: the active
worktree's tab group (from LayoutValue) with one TerminalView per terminal tab.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from rich.cells import cell_len
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.message import Message
from textual.widget import Widget
from textual.widgets import ContentSwitcher, Static

from pepo.contracts.models import LayoutGroup
from pepo.tui.i18n import t
from pepo.tui.theme import TOKENS

from .terminal import AttachFactory, TerminalView


@dataclass(frozen=True)
class TabInfo:
    id: str
    title: str


class TabStrip(Widget):
    DEFAULT_CSS = """
    TabStrip { height: 1; background: $pane-bar; padding: 0 1; }
    """

    class Selected(Message):
        def __init__(self, strip: TabStrip, tab_id: str) -> None:
            self.strip = strip
            self.tab_id = tab_id
            super().__init__()

    def __init__(
        self,
        tabs: list[TabInfo] | None = None,
        active: str | None = None,
        *,
        numbered: bool = False,
        **kw,
    ) -> None:
        super().__init__(**kw)
        self.tabs: list[TabInfo] = list(tabs or [])
        self.active = active
        self.numbered = numbered
        self.empty_text = ""
        self._spans: list[tuple[int, int, int, str]] = []

    def set_tabs(self, tabs: list[TabInfo], active: str | None) -> None:
        if tabs == self.tabs and active == self.active:
            return
        self.tabs = list(tabs)
        self.active = active
        self.refresh()

    def render(self) -> Text:
        """Tabs left to right on one row. When they do not fit, the strip shows a window of whole
        tabs that holds the active one, with ‹ / › at the edges for the tabs out of view
        (clicking a marker selects the next hidden tab). One row keeps the strip from pushing the
        content down (the panel's 5 tabs need 51 cells in a 36-cell panel), and whole labels
        stay readable, where cutting every label short would not."""
        self._spans = []
        if not self.tabs:
            return Text(self.empty_text, TOKENS["section-label"], no_wrap=True, overflow="ellipsis")
        width = max(8, self.content_region.width or self.size.width or 80)
        labels = [
            f" {i} {tab.title} " if self.numbered else f" {tab.title} "
            for i, tab in enumerate(self.tabs, 1)
        ]
        widths = [cell_len(label) for label in labels]
        n = len(self.tabs)
        ids = [tab.id for tab in self.tabs]
        ai = ids.index(self.active) if self.active in ids else 0

        def need(lo: int, hi: int) -> int:
            markers = (2 if lo > 0 else 0) + (2 if hi < n - 1 else 0)
            return sum(widths[lo : hi + 1]) + (hi - lo) + markers

        lo = 0
        while lo < ai and need(lo, ai) > width:
            lo += 1
        hi = ai
        while hi + 1 < n and need(lo, hi + 1) <= width:
            hi += 1
        out = Text(no_wrap=True, overflow="ellipsis")
        x = 0
        if lo > 0:
            out.append("‹ ", TOKENS["section-label"])
            self._spans.append((0, 0, 1, ids[lo - 1]))
            x = 2
        end = width - (2 if hi < n - 1 else 0)  # the tabs end here; the › marker follows
        for i in range(lo, hi + 1):
            label = Text(labels[i])
            label.truncate(max(1, end - x), overflow="ellipsis")  # one tab wider than the strip
            w = cell_len(label.plain)
            style = "bold underline #ffffff" if ids[i] == self.active else TOKENS["section-label"]
            label.stylize(style)
            out.append_text(label)
            self._spans.append((0, x, x + w, ids[i]))
            x += w
            if i < hi:
                out.append(" ")
                x += 1
        if hi < n - 1:
            out.append(" ›", TOKENS["section-label"])
            self._spans.append((0, x + 1, x + 2, ids[hi + 1]))
        return out

    def get_content_height(self, container, viewport, width: int) -> int:
        return 1

    def on_click(self, event: events.Click) -> None:
        x = event.x - 1  # padding
        for y, a, b, tab_id in self._spans:
            if y == event.y and a <= x < b:
                self.post_message(self.Selected(self, tab_id))
                return


class TabArea(Vertical):
    """Inline mode center: tab strip + one TerminalView per terminal tab of the active group."""

    DEFAULT_CSS = """
    TabArea { width: 1fr; height: 1fr; background: $pane-main; }
    TabArea > ContentSwitcher { height: 1fr; }
    TabArea .tabs-empty { padding: 2 4; color: $text-muted; height: auto; }
    """

    def __init__(self, attach: AttachFactory | None = None, **kw) -> None:
        super().__init__(**kw)
        self.attach = attach
        self.group: LayoutGroup | None = None
        self.views: dict[str, Widget] = {}  # tab id -> TerminalView or an ext view slot
        # v2.6 Bots home: shown instead of "No terminal open" when the group has no tab, and on
        # request (palette, BOTS header) over the tabs until another tab is picked
        self.board: Widget | None = None
        self.showing_board = False
        self.board_open = False  # asked for: stays over the tabs until dismiss_board()
        self._board_key: tuple[str, str | None] | None = None

    def compose(self) -> ComposeResult:
        # no empty text on the strip: the center says "No terminal open" once, with its hint
        yield TabStrip(id="tab-strip", numbered=True)
        with ContentSwitcher(id="tab-switcher", initial="tabs-empty"):
            yield Static(
                f"{t('tabs.empty')}\n\n{t('tabs.empty_hint')}",
                id="tabs-empty",
                classes="tabs-empty",
            )

    @property
    def strip(self) -> TabStrip:
        return self.query_one("#tab-strip", TabStrip)

    @property
    def switcher(self) -> ContentSwitcher:
        return self.query_one("#tab-switcher", ContentSwitcher)

    def active_view(self) -> Widget | None:
        if self.showing_board and self.board is not None:
            return self.board
        if self.group is None or self.group.active is None:
            return None
        return self.views.get(self.group.active)

    async def _ensure_board(self) -> Widget | None:
        """The Bots home slot, mounted on first use; None when no plugin registered "bots"."""
        if self.board is None:
            from pepo.tui.ext import view_factory

            if view_factory("bots") is None:
                return None
            view = _ext_view(self.app, "bots", "home", "tabs-board")
            view.display = False
            await self.switcher.mount(view)
            self.board = view
        return self.board

    async def show_board(self) -> None:
        """Show the Bots home over the current tabs (palette, BOTS header)."""
        board = await self._ensure_board()
        if board is None:
            return
        self.board_open = True
        self._board_key = (self.group.id, self.group.active) if self.group else None
        self.showing_board = True
        self.switcher.current = "tabs-board"
        self.focus_active()

    def dismiss_board(self) -> None:
        self.board_open = False

    async def show_group(self, group: LayoutGroup | None) -> None:
        """Show `group`'s tabs. Views of other groups stay mounted (and attached) in the switcher,
        so switching back is instant."""
        self.group = group
        tabs = [TabInfo(tb.id, tb.title or tb.target) for tb in (group.tabs if group else [])]
        self.strip.set_tabs(tabs, group.active if group else None)
        key = (group.id, group.active) if group else None
        if self.board_open and key != self._board_key:
            self.board_open = False
        if group is None:  # nothing open: the Bots home is the start screen
            board = await self._ensure_board()
            self.showing_board = board is not None
            self.switcher.current = "tabs-board" if board is not None else "tabs-empty"
            return
        if not group.tabs:  # a workspace with no terminal keeps its own hint (or the asked board)
            board = self.board if self.board_open else None
            self.showing_board = board is not None
            self.switcher.current = "tabs-board" if board is not None else "tabs-empty"
            return
        for tb in group.tabs:
            if tb.id in self.views:
                continue
            if tb.kind == "terminal":
                view: Widget = TerminalView(tb.target, attach=self.attach, id=_dom_id(tb.id))
            else:
                view = _ext_view(self.app, tb.kind, tb.target, _dom_id(tb.id))
            view.display = False  # ContentSwitcher only hides children it started with
            self.views[tb.id] = view
            await self.switcher.mount(view)
        if self.board_open and self.board is not None:
            self.showing_board = True
            self.switcher.current = "tabs-board"
            return
        self.showing_board = False
        active = group.active or group.tabs[0].id
        if active in self.views:
            self.switcher.current = _dom_id(active)
        else:
            self.switcher.current = "tabs-empty"

    async def drop_missing(self, live_tab_ids: set[str]) -> None:
        for tab_id in [k for k in self.views if k not in live_tab_ids]:
            view = self.views.pop(tab_id)
            if isinstance(view, TerminalView):
                await view.close()
            await view.remove()

    def focus_active(self, tries: int = 10) -> None:
        """Focus the shown tab. A view tab that was just mounted may not have its widgets yet (a
        real daemon answers slower than the fake): then try again after the next refreshes, as
        long as nobody moved the focus meanwhile. Without this, opening an item from Home left
        the focus in the Home list and `A` did nothing (hands-on check)."""
        v = self.active_view()
        if isinstance(v, TerminalView):
            v.term.focus()
            return
        if v is None:
            return
        target = next((w for w in v.query("*") if w.can_focus), None)
        if target is not None:
            target.focus()
            return
        if tries <= 0:
            return
        before = self.app.focused

        def again() -> None:
            if self.is_attached and self.app.focused is before and self.active_view() is v:
                self.focus_active(tries - 1)

        self.call_after_refresh(again)

    def owns(self, widget: Widget | None) -> bool:
        """Is `widget` inside the tab area?"""
        return widget is not None and self in widget.ancestors_with_self

    def in_active_view(self, widget: Widget | None) -> bool:
        """Is `widget` inside the tab that is shown (not a hidden one of this or another group)?"""
        v = self.active_view()
        return widget is not None and v is not None and v in widget.ancestors_with_self

    def in_hidden_view(self, widget: Widget | None) -> bool:
        """Is `widget` inside a tab view that is not shown? Textual lets a widget under a
        `display: none` parent take focus; keys then go nowhere you can see."""
        if widget is None or not self.owns(widget) or self.in_active_view(widget):
            return False
        # the Bots home is a view too: hidden behind a tab, its cards must not keep the keys
        views = [*self.views.values(), *([self.board] if self.board is not None else [])]
        return any(v in widget.ancestors_with_self for v in views)


class _ViewSlot(Vertical):
    """Hosts a P2 view (ext.register_view) as a tab."""

    DEFAULT_CSS = "_ViewSlot { height: 1fr; width: 1fr; }"


def _ext_view(app: Any, kind: str, target: str, dom_id: str) -> Widget:
    from pepo.tui.ext import ViewContext, view_factory

    factory = view_factory(kind)
    slot = _ViewSlot(id=dom_id)
    if factory is None:
        inner: Widget = Static(t("view.later", kind=kind), classes="tabs-empty")
    else:
        try:
            inner = factory(ViewContext(app, target))
        except Exception as e:  # show the error in the tab instead of crashing the app
            inner = Static(f"{kind} {target}: {e}", classes="tabs-empty")
    slot.compose_add_child(inner)
    return slot


def _dom_id(tab_id: str) -> str:
    return "tv-" + "".join(c if c.isalnum() or c in "-_" else "_" for c in tab_id)
