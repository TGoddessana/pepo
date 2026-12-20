"""Round 2 dialogs of Settings > MCP servers: the catalog of well-known servers, the projects a
server is on in, and the address of pepo's own sign-in.

orca: McpServersCatalog.tsx (categories, a line per server, Add), McpServerWorkspacesGroup.tsx
("All workspaces" or a choice per workspace), McpServerSignInDialog.tsx (the sign-in link).
"""

from __future__ import annotations

from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from pepo.tui import clipboard
from pepo.tui.i18n import t
from pepo.tui.screens.forms import FormButton
from pepo.tui.screens.p5_dialogs import DIALOG_CSS

LIST_CSS = (
    DIALOG_CSS
    + """
CatalogScreen, WorkspacesScreen, SignInLinkScreen { align: center middle;
    background: $background 60%; }
.form OptionList { height: auto; max-height: 20; border: none !important; background: $pane-bar; }
.form .f-url { height: auto; color: $section-title; }
"""
)


class CatalogScreen(ModalScreen[dict[str, Any] | None]):
    """Pick a well-known server. Gives the catalog entry, or None."""

    DEFAULT_CSS = LIST_CSS
    BINDINGS = [Binding("escape", "cancel", show=False)]

    def __init__(self, catalog: dict[str, Any]) -> None:
        super().__init__()
        self.entries: list[dict[str, Any]] = []
        for category in catalog["categories"]:
            self.entries += [e for e in catalog["entries"] if e["category"] == category]

    def compose(self) -> ComposeResult:
        with Vertical(classes="form"):
            yield Static(Text(t("mcp.catalog.title")), classes="f-title")
            yield Static(Text(t("mcp.catalog.description")), classes="f-dim")
            options = []
            for e in self.entries:
                line = Text(no_wrap=True)
                line.append(f"{e['name']:<12}", "bold")
                line.append(f" {e['line']}")
                if e["added"]:
                    how = t("mcp.catalog.added")
                elif e["sign_in"] == "browser":
                    how = t("mcp.catalog.sign_in")
                elif e["header_keys"]:
                    how = t("mcp.catalog.token")
                else:
                    how = t("mcp.catalog.no_sign_in")
                line.append(f"  {how}", "dim")
                options.append(Option(line, id=e["id"], disabled=e["added"]))
            yield OptionList(*options, id="cat-list")
            yield Static(Text(t("mcp.catalog.keys")), classes="f-dim")

    def on_mount(self) -> None:
        self.query_one(OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(next(e for e in self.entries if e["id"] == event.option.id))

    def action_cancel(self) -> None:
        self.dismiss(None)


class WorkspacesScreen(ModalScreen[dict[str, Any] | None]):
    """Where a server is on. Gives {later, on, off} (orca McpServerWorkspaces), or None."""

    DEFAULT_CSS = LIST_CSS
    BINDINGS = [
        Binding("escape", "cancel", show=False),
        Binding("ctrl+s", "save", show=False, priority=True),
    ]

    def __init__(self, name: str, workspaces: dict[str, Any], projects: list[tuple[str, str]]):
        super().__init__()
        self.server_name = name
        self.later = bool(workspaces.get("later", True))
        self.projects = projects  # (label, id)
        on, off = set(workspaces.get("on") or []), set(workspaces.get("off") or [])
        self.on = {pid for _label, pid in projects if pid in on or (self.later and pid not in off)}

    def compose(self) -> ComposeResult:
        with Vertical(classes="form"):
            yield Static(Text(t("mcp.workspaces.title", name=self.server_name)), classes="f-title")
            yield Static(Text(t("mcp.workspaces.description")), classes="f-dim")
            yield OptionList(id="ws-list")
            yield Static(Text(t("mcp.workspaces.keys")), classes="f-dim")
            yield FormButton(t("p5.save"), "^S", main=True, id="ws-save")

    def on_mount(self) -> None:
        self.draw()
        self.query_one(OptionList).focus()

    def draw(self) -> None:
        lst = self.query_one(OptionList)
        at = lst.highlighted or 0
        lst.clear_options()
        mark = "[x]" if self.later else "[ ]"
        lst.add_option(Option(Text(f"{mark} {t('mcp.workspaces.later')}"), id="__later"))
        for label, pid in self.projects:
            mark = "[x]" if pid in self.on else "[ ]"
            lst.add_option(Option(Text(f"{mark} {label}"), id=pid))
        lst.highlighted = min(at, lst.option_count - 1)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        key = event.option.id
        if key == "__later":
            self.later = not self.later
        elif key in self.on:
            self.on.discard(key)
        elif key:
            self.on.add(key)
        self.draw()

    def result(self) -> dict[str, Any]:
        ids = [pid for _label, pid in self.projects]
        if self.later:
            return {"later": True, "on": [], "off": [p for p in ids if p not in self.on]}
        return {"later": False, "on": [p for p in ids if p in self.on], "off": []}

    def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        self.dismiss(self.result())

    def action_save(self) -> None:
        self.dismiss(self.result())

    def action_cancel(self) -> None:
        self.dismiss(None)


class SignInLinkScreen(ModalScreen[bool]):
    """The address of pepo's sign-in to a server. True: the person asked to open it."""

    DEFAULT_CSS = LIST_CSS
    BINDINGS = [
        Binding("escape", "close", show=False),
        Binding("ctrl+y", "copy", show=False, priority=True),
    ]

    def __init__(self, name: str, url: str) -> None:
        super().__init__()
        self.server_name, self.url = name, url

    def compose(self) -> ComposeResult:
        with Vertical(classes="form"):
            yield Static(Text(t("mcp.signin.title", name=self.server_name)), classes="f-title")
            yield Static(Text(t("mcp.signin.description")), classes="f-dim")
            yield Static(Text(self.url), classes="f-url")
            yield FormButton(t("mcp.signin.open"), main=True, id="si-open")
            yield FormButton(t("mcp.signin.copy"), "^Y", id="si-copy")
            yield FormButton(t("p5.close"), "Esc", id="si-close")

    def on_mount(self) -> None:
        self.query_one("#si-open", FormButton).focus()

    def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        if event.button.id == "si-copy":
            self.action_copy()
        else:
            self.dismiss(event.button.id == "si-open")

    def action_copy(self) -> None:
        if not clipboard.copy_local(self.url):
            self.app.copy_to_clipboard(self.url)
        self.app.notify(t("mcp.signin.copied"))

    def action_close(self) -> None:
        self.dismiss(False)
