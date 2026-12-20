"""Search everything (Ctrl+K): one list over projects, workspaces, terminals, agents and actions.

Sources are pluggable so P2 lanes add bots, chats, items:

    from pepo.tui.widgets.palette import PaletteItem, register_source
    register_source("bots", lambda app: [PaletteItem(...), ...])

A source is `(app) -> list[PaletteItem]`; an item's `run(app)` does the work (may be async).
Matching is pepo's own case-insensitive subsequence match (word starts and runs rank higher).
orca's counterpart is the worktree jump palette (not ported):
tmp/orca/src/renderer/src/components/worktree-jump/WorktreeJumpPalette.tsx
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from pepo.tui.i18n import t
from pepo.tui.project_names import shown as project_title
from pepo.tui.state import agent_look
from pepo.tui.theme import TOKENS

from .rows import two_sided

Run = Callable[[Any], Awaitable[None] | None]


@dataclass
class PaletteItem:
    key: str
    title: str
    kind: str  # i18n: palette.kind.<kind>
    run: Run
    meta: str = ""
    glyph: str = ""
    glyph_color: str = ""


Source = Callable[[Any], list[PaletteItem]]
_SOURCES: dict[str, Source] = {}


def register_source(name: str, source: Source) -> None:
    _SOURCES[name] = source


def sources() -> dict[str, Source]:
    return dict(_SOURCES)


def collect(app: Any) -> list[PaletteItem]:
    out: list[PaletteItem] = []
    for src in _SOURCES.values():
        try:
            out += src(app)
        except Exception:  # a broken source must not break search
            continue
    return out


def score(query: str, text: str) -> int | None:
    """Subsequence match score, higher is better; None when it does not match."""
    if not query:
        return 0
    q, s = query.lower(), text.lower()
    pos, total, run = 0, 0, 0
    for ch in q:
        i = s.find(ch, pos)
        if i < 0:
            return None
        if i == pos and pos > 0:
            run += 1
            total += 3 + run
        else:
            run = 0
            total += 1
        if i == 0 or s[i - 1] in " /-_.·":
            total += 4
        pos = i + 1
    if q in s:
        total += 10 + (5 if s.startswith(q) else 0)
    return total - len(s) // 20


def search(items: list[PaletteItem], query: str, limit: int = 50) -> list[PaletteItem]:
    scored = []
    for n, it in enumerate(items):
        sc = score(query, f"{it.title} {it.meta}")
        if sc is not None:
            scored.append((-sc, n, it))
    scored.sort(key=lambda x: (x[0], x[1]))
    return [it for _, _, it in scored[:limit]]


# ---------------------------------------------------------------------------------------------
# built-in sources (P1): workspace things and a few actions
# ---------------------------------------------------------------------------------------------


def _projects(app: Any) -> list[PaletteItem]:
    return [
        PaletteItem(
            f"prj:{p.id}",
            project_title(p),
            "project",
            lambda a, p=p: a.open_project(p.id),
            meta=p.path,
        )
        for p in app.state.sorted_projects()
    ]


def _worktrees(app: Any) -> list[PaletteItem]:
    st = app.state
    out = []
    for p in st.sorted_projects():
        for w in st.worktrees_of(p.id):
            out.append(
                PaletteItem(
                    f"wt:{w.id}",
                    w.name,
                    "worktree",
                    lambda a, w=w: a.open_worktree(w.id),
                    meta=project_title(p),
                )
            )
    return out


def _terminals(app: Any) -> list[PaletteItem]:
    st = app.state
    out = []
    for term in sorted(st.terminals.values(), key=lambda x: x.created_at):
        if term.status != "running":
            continue
        wt = st.worktrees.get(term.worktree_id or "")
        out.append(
            PaletteItem(
                f"term:{term.id}",
                st.tab_title(term),
                "terminal",
                lambda a, term=term: a.open_terminal(term.id),
                meta=wt.name if wt else term.cwd,
            )
        )
    return out


def _agents(app: Any) -> list[PaletteItem]:
    st = app.state
    out = []
    for a in sorted(st.agents.values(), key=lambda x: x.created_at):
        if a.ended_at:
            continue
        wt = st.worktrees.get(a.worktree_id or "")
        look = agent_look(a)
        out.append(
            PaletteItem(
                f"ag:{a.id}",
                f"{a.agent} · {wt.name if wt else '?'}",
                "agent",
                lambda app_, a=a: app_.open_agent(a.id),
                meta=t(look.word),
                glyph=look.glyph,
                glyph_color=TOKENS[look.color],
            )
        )
    return out


def _actions(app: Any) -> list[PaletteItem]:
    return [
        PaletteItem(
            "act:new",
            t("palette.action.new_workspace"),
            "action",
            lambda a: a.action_new_workspace(),
            meta=app.keymap.label("workspace.new"),
        ),
        PaletteItem(
            "act:panel",
            t("palette.action.toggle_panel"),
            "action",
            lambda a: a.action_toggle_panel(),
            meta=app.keymap.label("panel.toggle"),
        ),
        PaletteItem(
            "act:sidebar",
            t("palette.action.toggle_sidebar"),
            "action",
            lambda a: a.action_toggle_sidebar(),
            meta=app.keymap.label("sidebar.toggle"),
        ),
        PaletteItem(
            "act:help",
            t("palette.action.help"),
            "action",
            lambda a: a.action_help(),
            meta=app.keymap.label("help.open"),
        ),
    ]


for _name, _src in (
    ("worktrees", _worktrees),
    ("agents", _agents),
    ("terminals", _terminals),
    ("projects", _projects),
    ("actions", _actions),
):
    register_source(_name, _src)


# ---------------------------------------------------------------------------------------------
# screen
# ---------------------------------------------------------------------------------------------


class PaletteScreen(ModalScreen[PaletteItem | None]):
    DEFAULT_CSS = """
    PaletteScreen { align: center top; background: $background 60%; }
    PaletteScreen > Vertical {
        width: 80; max-width: 90%; height: auto; max-height: 70%;
        margin-top: 3; background: $pane-panel; padding: 1 1;
    }
    PaletteScreen .palette-title { color: $section-label; text-style: bold; height: 1; }
    PaletteScreen Input { border: none; background: $pane-bar; height: 1; padding: 0 1;
        margin: 1 0; }
    PaletteScreen Input:focus { border: none; background: $pane-row-focus; }
    PaletteScreen OptionList { border: none; background: $pane-panel; height: auto;
        max-height: 20; }
    /* Textual's focus border would move the rows down between mouse down and mouse up */
    PaletteScreen OptionList:focus { border: none; }
    PaletteScreen OptionList > .option-list--option-highlighted { background: $pane-row-focus; }
    PaletteScreen .palette-empty { color: $text-muted; height: 1; }
    """
    BINDINGS = [
        Binding("escape", "dismiss_none", show=False),
        Binding("down", "cursor(1)", show=False, priority=True),
        Binding("up", "cursor(-1)", show=False, priority=True),
        Binding("enter", "pick", show=False, priority=True),
    ]

    def __init__(self, items: list[PaletteItem], query: str = "") -> None:
        super().__init__()
        self.items = items
        self.query_text = query
        self.shown: list[PaletteItem] = []

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(t("palette.title").upper(), classes="palette-title")
            yield Input(
                value=self.query_text, placeholder=t("palette.placeholder"), id="palette-input"
            )
            yield OptionList(id="palette-list")
            yield Static(t("palette.no_results"), classes="palette-empty", id="palette-empty")

    def on_mount(self) -> None:
        self._fill(self.query_text)
        self.query_one(Input).focus()

    def _fill(self, query: str) -> None:
        ol = self.query_one(OptionList)
        ol.clear_options()
        self.shown = search(self.items, query)
        width = 74
        for it in self.shown:
            left = Text()
            if it.glyph:
                left.append(it.glyph + " ", it.glyph_color)
            left.append(it.title)
            right = Text()
            if it.meta:
                right.append(it.meta + "  ", TOKENS["section-label"])
            right.append(t(f"palette.kind.{it.kind}"), TOKENS["status-idle"])
            ol.add_option(Option(two_sided(left, right, width), id=it.key))
        if self.shown:
            ol.highlighted = 0
        self.query_one("#palette-empty").display = not self.shown

    def on_input_changed(self, event: Input.Changed) -> None:
        self._fill(event.value)

    def action_cursor(self, step: int) -> None:
        ol = self.query_one(OptionList)
        if not self.shown:
            return
        cur = ol.highlighted if ol.highlighted is not None else -1
        ol.highlighted = max(0, min(len(self.shown) - 1, cur + step))

    def action_pick(self) -> None:
        ol = self.query_one(OptionList)
        if self.shown and ol.highlighted is not None:
            self.dismiss(self.shown[ol.highlighted])
        else:
            self.dismiss(None)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.shown[event.option_index])

    def action_dismiss_none(self) -> None:
        self.dismiss(None)
