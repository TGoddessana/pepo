"""Sidebar: Search and Bots home, then BOTS (bots, their chats, rooms) and PROJECTS (worktrees and
their agent rows). Made to be used with the mouse as well as the keys, like orca's sidebar.

Spacing says what belongs together, with no lines: two blank rows above a section, none under its
label, one between bots and between projects (canvas 46cc5531, 2026-12-12). Search is a filled
field. A window under COMPACT_BELOW rows keeps one blank row above a section and nothing else.
Section labels are an icon and bold white uppercase (a terminal has one font size) with a grey
count.
Every row has the same columns, so nothing moves when a row is selected:
  1  the focus bar (theme.tcss keeps the column on every row)
  2  the fold mark "v" / "›" on rows that fold, else blank (a section shows only "›", when folded)
     the row's own text, with meta right-aligned
  3  "+" at the right end of rows that can add something (section headers, projects): plain grey,
     a button on the row under the mouse or the cursor
A click on the fold mark folds, a click on "+" adds, a click anywhere else opens the row.
Keys: Enter opens, Space folds, + adds (for the section or project the cursor is in).

Agent rows have glyph + color + word from contracts.status.AGENT_LOOKS; workers indent under their
coordinator. Only rows whose content changed are redrawn (see `sync`).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.message import Message
from textual.widgets import ListItem, ListView

from pepo.contracts.status import AGENT_LOOKS, AgentListStatus
from pepo.tui import ext, glyphs
from pepo.tui.i18n import t
from pepo.tui.project_names import shown as project_title
from pepo.tui.state import TuiState, agent_look, agent_status, relative_time
from pepo.tui.theme import TOKENS

from .rows import two_sided

log = logging.getLogger("pepo.tui.sidebar")

NARROW = 30  # below this width the sidebar drops right-aligned meta


FOLD_W = 2  # the fold mark and a space
COMPACT_BELOW = 28  # sidebar rows (a window of 30: the title and status bars take two)
ADD = " + "
BOARD = "board"  # `selected` while the Bots home board is shown
BOTS_KEY, PROJECTS_KEY = "sec:bots", "sec:projects"
OWN_FOLDS = {"section", "bots-header", "project"}  # rows the sidebar folds itself
ENTRY_KINDS = {"bot", "group"}  # rows under BOTS that start a group of their own
AGENT_KINDS = {"agent", "bot-worker"}
# rows that are not where a fresh sidebar's cursor starts (the first bot or project is)
NOT_FIRST = {"nav-search", "nav-home", "section", "bots-header", "bot-new", "project-new"}

# Rich styles need concrete colors; $text-muted is an alpha blend, so meta uses the grey token.
DIM = TOKENS["section-label"]
MARK = TOKENS["fold-mark"]
SECTION_KINDS = {"section", "bots-header"}


@dataclass
class RowSpec:
    key: str
    kind: str  # nav-* | section | note | blank | project | worktree | agent | a section's kinds
    ref: str = ""
    wt_id: str = ""
    lines: list[tuple[Text, Text]] = field(default_factory=list)
    selectable: bool = True
    fold: bool | None = None  # None: does not fold; True: folded; False: open
    add: bool = False  # draws " + "; a click on it (or the + key) posts Sidebar.Add
    indent: int = 0  # extra cells before the text
    gap_before: bool = False  # a blank row above (not in a compact sidebar)
    opens: tuple[str, ...] = ()  # layout group ids this row stands for: marked while one is shown

    @property
    def sig(self) -> tuple:
        text = tuple((a.markup, b.markup) for a, b in self.lines)
        return (self.kind, self.wt_id, text, self.fold, self.add, self.indent, self.gap_before)


def add_row(key: str, kind: str, label: str, *, ref: str = "", indent: int = 0) -> RowSpec:
    """A row that makes something new: "+ New chat"."""
    text = Text(f"+ {label}", TOKENS["status-waiting"])
    return RowSpec(key, kind, ref=ref, lines=[(text, Text(""))], indent=indent)


def space(name: str) -> RowSpec:
    """The blank rows above a section (theme.tcss: two, one in a compact sidebar)."""
    return RowSpec(f"space:{name}", "space", selectable=False)


def section_label(icon: str, label: str, count: int) -> Text:
    """An icon, a label that stands out and a count that does not: "+_+ BOTS 3"."""
    title = f"{glyphs.icon(icon)} {label}"
    return Text.assemble((title, f"bold {TOKENS['section-title']}"), (f" {count}", DIM))


class SidebarItem(ListItem):
    DEFAULT_CSS = """
    SidebarItem { height: auto; background: $pane-sidebar; padding: 0 1 0 0; }
    SidebarItem:disabled { text-opacity: 100%; color: $foreground; }
    SidebarItem.-hovered { background: $pane-row-hover; }
    SidebarItem.selected-wt { background: $pane-row-select; }
    SidebarItem.-gap-before { margin-top: 1; }
    """

    def __init__(self, spec: RowSpec):
        super().__init__(classes=f"kind-{spec.kind}", disabled=not spec.selectable)
        self.spec = spec
        self._gaps()
        self.is_open = False  # its view is the one in the center
        self.over_add = False

    def set_spec(self, spec: RowSpec) -> None:
        self.spec = spec
        self._gaps()
        self.refresh(layout=True)

    def _gaps(self) -> None:
        self.set_class(self.spec.gap_before, "-gap-before")

    def watch_highlighted(self, value: bool) -> None:
        super().watch_highlighted(value)
        if self.spec.add:
            self.refresh()  # its "+" turns into a button

    def mark(self, selected: str | None) -> None:
        """Show whether this row belongs to what the center shows."""
        spec = self.spec
        is_open = bool(selected) and (
            selected in spec.opens or (spec.kind == "worktree" and spec.wt_id == selected)
        )
        self.set_class(is_open or bool(spec.wt_id and spec.wt_id == selected), "selected-wt")
        if is_open != self.is_open:
            self.is_open = is_open
            self.refresh()

    def render(self) -> Text:
        spec = self.spec
        width = max(1, self.content_region.width or self.size.width)
        fold_w = 0 if spec.kind == "nav-search" else FOLD_W  # the box has no columns
        lead = fold_w + spec.indent
        out = Text()
        for i, (left, right) in enumerate(spec.lines):
            if i:
                out.append("\n")
            elif self.is_open:
                left = left.copy()
                left.stylize("bold")
            mark = " " * fold_w
            if spec.fold is not None and not i:
                still = " " if spec.kind in SECTION_KINDS else "v"
                mark = (glyphs.g(glyphs.NEXT) if spec.fold else still).ljust(FOLD_W)
            out.append(mark + " " * spec.indent, MARK)
            adds = spec.add and not i
            end = len(ADD) + 1 if adds else 0 if spec.kind == "nav-search" else 1
            room = max(1, width - lead - end)
            # what an agent does or needs says more than how long ago it said so
            cut = spec.kind in AGENT_KINDS and left.cell_len + 1 + right.cell_len > room
            if (width < NARROW and spec.kind != "nav-search") or cut:
                right = Text("")
            out.append_text(two_sided(left, right, room))
            if adds:
                out.append(" ")
                if self.over_add:
                    look = f"{TOKENS['pane-main']} on {TOKENS['focus-bar']}"
                elif self.highlighted or self.has_class("-hovered"):
                    look = f"{TOKENS['speaker-you']} on {TOKENS['button']}"
                else:
                    look = DIM
                out.append(ADD, look)
            elif spec.kind != "nav-search":
                out.append(" ")  # meta ends where the "+" is drawn, not at the button's edge
        return out

    # ------------------------------------------------------------------ mouse

    def zone(self, x: int, y: int) -> str:
        """What is under a cell of this row: "fold", "add" or "row"."""
        x -= self.content_region.x - self.region.x
        if y == 0 and self.spec.fold is not None and x < FOLD_W:
            return "fold"
        if y == 0 and self.spec.add and x >= self.content_region.width - len(ADD):
            return "add"
        return "row"

    def on_enter(self, event: events.Enter) -> None:
        if self.spec.add:
            self.refresh()

    def on_mouse_move(self, event: events.MouseMove) -> None:
        self._set_over_add(self.zone(event.x, event.y) == "add")

    def on_leave(self, event: events.Leave) -> None:
        self._set_over_add(False)
        if self.spec.add:
            self.refresh()

    def _set_over_add(self, over: bool) -> None:
        if over != self.over_add:
            self.over_add = over
            self.refresh()

    def on_click(self, event: events.Click) -> None:
        zone = self.zone(event.x, event.y)
        if zone == "row":
            return  # ListItem's own handler selects the row
        event.prevent_default()
        event.stop()
        self.post_message(self.ZoneClicked(self, zone))

    class ZoneClicked(Message):
        def __init__(self, item: SidebarItem, zone: str) -> None:
            self.item = item
            self.zone = zone
            super().__init__()


class Sidebar(Vertical):
    DEFAULT_CSS = """
    Sidebar { background: $pane-sidebar; width: 34; height: 1fr; }
    Sidebar > ListView { background: $pane-sidebar; height: 1fr; }
    Sidebar > ListView:focus { background-tint: $foreground 0%; }
    Sidebar ListView > ListItem.-highlight { background: $pane-row-focus; }
    """
    BINDINGS = [
        Binding("space", "fold", show=False),
        Binding("plus", "add", show=False),
    ]

    class Folded(Message):
        """A row was folded or unfolded. The sidebar keeps OWN_FOLDS itself; the app tells an ext
        section about its own rows (SidebarSection.toggle)."""

        def __init__(self, kind: str, ref: str) -> None:
            self.kind = kind
            self.ref = ref
            super().__init__()

    class Add(Message):
        """The + of a section header or a project. (x, y): the screen cell under its right end."""

        def __init__(self, kind: str, ref: str, x: int, y: int) -> None:
            self.kind = kind
            self.ref = ref
            self.x = x
            self.y = y
            super().__init__()

    class Selected(Message):
        def __init__(self, kind: str, ref: str, wt_id: str) -> None:
            self.kind = kind
            self.ref = ref
            self.wt_id = wt_id
            super().__init__()

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.selected_wt: str | None = None
        self.collapsed: set[str] = set()  # project ids, BOTS_KEY, PROJECTS_KEY
        self._specs: list[RowSpec] = []
        # sync() awaits clear() and extend(); two overlapping calls (an event and a click) would
        # clear, clear, extend, extend and show every row twice (found in the hands-on check)
        self._sync_lock = asyncio.Lock()

    def compose(self) -> ComposeResult:
        yield ListView(id="sidebar-list")

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.height < COMPACT_BELOW, "-compact")

    @property
    def list(self) -> ListView:
        return self.query_one("#sidebar-list", ListView)

    # ------------------------------------------------------------------ building rows

    def build(self, state: TuiState, now_ms: int) -> list[RowSpec]:
        rows = self._build(state, now_ms)
        for sec in sorted(state.sections, key=lambda s: s.order):
            if getattr(sec, "bottom", False):  # v2.9: the checklist row, after PROJECTS
                try:
                    rows.extend(sec.rows(now_ms))
                except Exception:
                    log.exception("sidebar section %s failed", getattr(sec, "key", sec))
        return rows

    def _build(self, state: TuiState, now_ms: int) -> list[RowSpec]:
        dim = DIM
        rows = self._nav_rows(state)
        bots: list[RowSpec] = []  # P2 lanes (ext.SidebarSection): BOTS and the rooms under it
        for sec in sorted(state.sections, key=lambda s: s.order):
            if getattr(sec, "bottom", False):
                continue
            try:
                bots.extend(sec.rows(now_ms))
            except Exception:  # a broken section must not blank the sidebar
                log.exception("sidebar section %s failed", getattr(sec, "key", sec))
        header = next((r for r in bots if r.kind == "bots-header"), None)
        if header is not None:
            header.fold = BOTS_KEY in self.collapsed
            if header.fold:
                bots = [header]
            for r in [r for r in bots if r.kind in ENTRY_KINDS][1:]:
                r.gap_before = True
            rows.append(space("bots"))
        rows += bots
        projects = state.sorted_projects()
        folded_all = PROJECTS_KEY in self.collapsed
        rows.append(space("projects"))
        rows.append(
            RowSpec(
                PROJECTS_KEY,
                "section",
                lines=[
                    (
                        section_label(glyphs.ICON_PROJECTS, t("sidebar.projects"), len(projects)),
                        Text(""),
                    )
                ],
                fold=folded_all,
                add=True,
            )
        )
        if folded_all:
            return rows
        if not projects:
            rows.append(add_row("new:project", "project-new", t("sidebar.add_project")))
        for i, p in enumerate(projects):
            wts = state.worktrees_of(p.id)
            folded = p.id in self.collapsed
            rows.append(
                RowSpec(
                    f"prj:{p.id}",
                    "project",
                    ref=p.id,
                    lines=[(Text(project_title(p), "bold"), Text(""))],
                    fold=folded,
                    add=True,
                    gap_before=i > 0,
                )
            )
            if folded:
                continue
            for w in wts:
                rows.append(self._worktree_row(state, w, now_ms, dim))
                for depth, a in state.agents_of(w.id):
                    look = agent_look(a)
                    st = agent_status(a)
                    word = t(look.word)
                    if st in (AgentListStatus.WORKING, AgentListStatus.MONITORING) and a.last_text:
                        word = a.last_text
                    left = Text("  " + "  " * depth)
                    if depth:
                        left.append("↳ ", dim)
                    left.append(look.glyph, TOKENS[look.color])
                    left.append(f" {a.agent}")
                    own = state.worktrees.get(a.worktree_id or "")
                    if own is not None and own.id != w.id:
                        left.append(f" · {own.name}")  # a worker in its own worktree
                    left.append(f" · {word}", dim)
                    if a.permission in ("full-access", "accept-edits", "auto", "ask"):
                        # v2.9: how it started (docs/08 section 5)
                        left.append(f" · {t('agents.permission.short.' + a.permission)}", dim)
                    right = Text(relative_time(a.state_at or a.created_at, now_ms), dim)
                    rows.append(
                        RowSpec(
                            f"ag:{a.id}",
                            "agent",
                            ref=a.id,
                            wt_id=a.worktree_id or w.id,
                            lines=[(left, right)],
                        )
                    )
        return rows

    def _nav_rows(self, state: TuiState) -> list[RowSpec]:
        hint = TOKENS["field-text"]
        rows = [
            RowSpec(
                "nav:search",
                "nav-search",
                lines=[(Text(t("sidebar.nav_search"), hint), Text("^K", hint))],
            )
        ]
        if "bots" in ext.REGISTRY.views:
            n = state.needs_you_count
            words = t("sidebar.needs_you_one" if n == 1 else "statusbar.needs_you", count=n)
            meta = Text(words, TOKENS["status-needs"]) if n else Text("")
            rows.append(
                RowSpec(
                    "nav:home",
                    "nav-home",
                    lines=[(Text(t("sidebar.nav_home")), meta)],
                    opens=(BOARD,),
                )
            )
        return rows

    def _worktree_row(self, state: TuiState, w, now_ms: int, dim: str) -> RowSpec:
        st = state.worktree_status(w.id)
        look = AGENT_LOOKS[st]
        top = Text()
        top.append(look.glyph, TOKENS[look.color])
        top.append(" ")
        top.append(("* " if w.pinned else "") + w.name)
        n = state.needs_you_for_worktree(w.id)
        meta = (
            Text(f"{n} ?", TOKENS["status-needs"])
            if n
            else Text(relative_time(w.created_at, now_ms), dim)
        )
        parts = [w.branch] if w.branch != w.name else []
        if w.lane != "in-progress":
            parts.append(t("p4." + w.lane))
        if w.comment:
            parts.append(w.comment)
        lines = [(top, meta)]
        if parts:  # nothing new to say: one line
            lines.append((Text("  " + " · ".join(parts), dim), Text("")))
        return RowSpec(f"wt:{w.id}", "worktree", ref=w.id, wt_id=w.id, lines=lines)

    # ------------------------------------------------------------------ syncing

    async def sync(self, state: TuiState, now_ms: int, selected_wt: str | None = None) -> None:
        """Rebuild rows; when the row keys are unchanged, update only rows that differ.
        Calls are serialized, and each builds from the state as it is when its turn comes."""
        async with self._sync_lock:
            await self._sync(state, now_ms, selected_wt)

    async def _sync(self, state: TuiState, now_ms: int, selected_wt: str | None) -> None:
        if selected_wt is not None:
            self.selected_wt = selected_wt
        specs = self.build(state, now_ms)
        lv = self.list
        items = [c for c in lv.children if isinstance(c, SidebarItem)]
        if [s.key for s in specs] == [i.spec.key for i in items]:
            for item, spec in zip(items, specs, strict=True):
                if item.spec.sig != spec.sig:
                    item.set_spec(spec)
                else:
                    item.spec = spec  # `opens` and `ref` are not part of what is drawn
                item.mark(self.selected_wt)
            self._specs = specs
            return
        keep = None
        if lv.index is not None and 0 <= lv.index < len(items):
            keep = items[lv.index].spec.key
            if items[lv.index].spec.kind in NOT_FIRST and not any(
                sp.selectable and sp.kind not in NOT_FIRST for sp in self._specs
            ):
                keep = None  # only the skeleton was drawn so far: start on the first real row
        await lv.clear()
        new_items = [SidebarItem(s) for s in specs]
        for it in new_items:
            it.mark(self.selected_wt)
        await lv.extend(new_items)
        self._specs = specs
        keys = [s.key for s in specs]
        target = keep if keep in keys else (f"wt:{self.selected_wt}" if self.selected_wt else None)
        if target in keys:
            lv.index = keys.index(target)
        else:
            first = next(
                (i for i, s in enumerate(specs) if s.selectable and s.kind not in NOT_FIRST),
                next((i for i, s in enumerate(specs) if s.selectable), None),
            )
            lv.index = first

    def item_count(self) -> int:
        return len(self._specs)

    # ------------------------------------------------------------------ events

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        event.stop()
        item = event.item
        if not isinstance(item, SidebarItem):
            return
        spec = item.spec
        if spec.kind in OWN_FOLDS:
            self.toggle_fold(spec)
            return
        self.post_message(self.Selected(spec.kind, spec.ref, spec.wt_id))

    def on_sidebar_item_zone_clicked(self, event: SidebarItem.ZoneClicked) -> None:
        event.stop()
        items = list(self.list.children)
        if event.item in items:
            self.list.index = items.index(event.item)
        self.list.focus()
        if event.zone == "fold":
            self.toggle_fold(event.item.spec)
        else:
            self._post_add(event.item)

    def toggle_fold(self, spec: RowSpec) -> None:
        if spec.fold is None:
            return
        if spec.kind in OWN_FOLDS:
            self.collapsed ^= {spec.ref if spec.kind == "project" else spec.key}
        self.post_message(self.Folded(spec.kind, spec.ref))

    def action_fold(self) -> None:
        item = self.list.highlighted_child
        if isinstance(item, SidebarItem):
            self.toggle_fold(item.spec)

    def action_add(self) -> None:
        """The + nearest above the cursor: the project's or the section's (the first one when the
        cursor is on the rows above every section)."""
        items = [c for c in self.list.children if isinstance(c, SidebarItem)]
        at = self.list.index or 0
        item = next((i for i in reversed(items[: at + 1]) if i.spec.add), None)
        item = item or next((i for i in items if i.spec.add), None)
        if item is not None:
            self._post_add(item)

    def _post_add(self, item: SidebarItem) -> None:
        at = item.region
        self.post_message(self.Add(item.spec.kind, item.spec.ref, at.right - 1, at.y + 1))

    def status_hints(self) -> list[tuple[str, str]]:
        return [
            ("Enter", t("keys.open")),
            ("Space", t("keys.fold")),
            ("+", t("keys.new")),
            ("^K", t("keys.search")),
            ("?", t("keys.help")),
        ]
