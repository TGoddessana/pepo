"""Help screen: the keys, grouped by where they work. Section labels, no boxes (docs/05).

Every Ctrl+] key works from anywhere, including in a tmux pane whose prefix eats ^B (lane K)."""

from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

from pepo.tui.i18n import t
from pepo.tui.keybindings import Keymap
from pepo.tui.keymap import BY_ID
from pepo.tui.theme import TOKENS

# What each section lists, by action id (keymap.ACTIONS); the keys come from the keymap in force.
EVERYWHERE = (
    "palette.open",
    "workspace.new",
    "sidebar.toggle",
    "panel.toggle",
    "focus.next",
    "item.open",
    "help.open",
    "app.quit",
)
TERMINAL = (
    "prefix.attach",
    "prefix.tab_next",
    "prefix.tab_select",
    "prefix.palette",
    "prefix.workspace_new",
    "prefix.focus_sidebar",
    "prefix.sidebar",
    "prefix.panel",
    "prefix.keep_open",
    "prefix.send",
    "prefix.quit",
)
SIDEBAR = [("Space", "help.key.fold"), ("+", "help.key.add")]  # list keys, not bindable


def _rows(km: Keymap, ids: tuple[str, ...]) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for aid in ids:
        action = BY_ID[aid]
        label = km.label(aid)
        if not label or not action.help:
            continue
        if aid == "prefix.tab_next":  # "^] n / p"
            nxt, prev = label, km.label("prefix.tab_previous")
            label = f"{nxt} / {prev.split(' ')[-1]}" if prev else nxt
        rows.append((label, action.help))
    return rows


def _with_onboarding(km: Keymap, rows: list[tuple[str, str]]) -> list[tuple[str, str]]:
    label = km.label("palette.open")
    if not label:
        return rows
    at = next((i + 1 for i, (_, w) in enumerate(rows) if w == BY_ID["palette.open"].help), 0)
    return [*rows[:at], (label, "help.key.onboarding"), *rows[at:]]


def help_sections(km: Keymap | None = None) -> list[tuple[str, list[tuple[str, str]]]]:
    km = km or Keymap.defaults()
    return [
        # lane 3: the palette row that shows onboarding again, under the palette key in force
        ("help.section.everywhere", _with_onboarding(km, _rows(km, EVERYWHERE))),
        ("help.section.sidebar", SIDEBAR),
        ("help.section.terminal", _rows(km, TERMINAL)),
    ]


def help_text(km: Keymap | None = None) -> Text:
    out = Text()
    for i, (section, keys) in enumerate(help_sections(km)):
        if i:
            out.append("\n\n")
        out.append(t(section), f"bold {TOKENS['section-label']}")
        for key, word in keys:
            out.append("\n")
            out.append(f" {key:<9}", "bold")
            out.append(f" {t(word)}", TOKENS["section-label"])
    return out


class HelpScreen(ModalScreen[None]):
    DEFAULT_CSS = """
    HelpScreen { align: center middle; background: $background 60%; }
    HelpScreen > VerticalScroll {
        width: 60; max-width: 95%; height: auto; max-height: 90%;
        background: $pane-panel; padding: 1 2;
    }
    HelpScreen .help-title { text-style: bold; height: 1; margin-bottom: 1; }
    HelpScreen .help-hint { color: $text-muted; height: 1; margin-top: 1; }
    """
    BINDINGS = [
        Binding("escape", "close", show=False),
        Binding("question_mark", "close", show=False),
        Binding("q", "close", show=False),
    ]

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(t("help.title"), classes="help-title")
            yield Static(help_text(getattr(self.app, "keymap", None)), id="help-keys")
            yield Static(f"Esc  {t('keys.close')}", classes="help-hint")

    def action_close(self) -> None:
        self.dismiss(None)
