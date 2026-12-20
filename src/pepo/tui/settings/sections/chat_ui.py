"""Settings > Chat UI (docs/08 section 4, Interface): "Chat UI is on / off" and Turn on / off, the
same key as Agents > "Open agents as". orca: AgentDefaultSurfaceSection.tsx:172-209
(presentation 'switch')."""

from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.widgets import Static

from pepo.contracts.rpc import Settings
from pepo.tui.i18n import t
from pepo.tui.screens.forms import FormButton
from pepo.tui.settings import SearchEntry, SectionSpec, SettingsContext, register_section
from pepo.tui.settings.rows import SectionBody, SettingRow


class SwitchRow(SettingRow):
    """A big title that says the state, a line under it, and the button that flips it."""

    def __init__(self, ctx: SettingsContext, **kw) -> None:
        super().__init__("agent_default_surface", t("chat_ui.off"), "", ctx=ctx, **kw)
        self.chat = False

    def compose(self) -> ComposeResult:
        with Horizontal(classes="r-line"):
            yield Static(Text(self.title, style="bold"), classes="r-title")
            yield FormButton(t("chat_ui.turn_on"), id="cu-flip")
        yield Static("", classes="r-desc", markup=False)
        yield Static("", classes="r-env", markup=False)
        yield Static("", classes="r-error", markup=False)

    def show(self, settings: Settings) -> None:
        super().show(settings)
        self.chat = settings.agent_default_surface == "chat"
        word = "on" if self.chat else "off"
        self.title = t(f"chat_ui.{word}")  # the entry search finds the row by its title
        self.query_one(".r-title", Static).update(Text(self.title, style="bold"))
        self.query_one(".r-desc", Static).update(t(f"chat_ui.{word}_description"))
        self.query_one("#cu-flip", FormButton).set_label(
            t("chat_ui.turn_off" if self.chat else "chat_ui.turn_on")
        )

    def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        self.run_worker(
            self.send("terminal" if self.chat else "chat"), group="set-agent_default_surface"
        )


class ChatUiSection(SectionBody):
    def compose_rows(self) -> ComposeResult:
        yield SwitchRow(self.ctx)

    def focus_entry(self, title: str) -> bool:
        self.query_one("#cu-flip", FormButton).focus()
        return True


def make(ctx: SettingsContext) -> ChatUiSection:
    return ChatUiSection(ctx, t("chat_ui.title"), t("chat_ui.description"))


def register() -> None:
    register_section(
        SectionSpec(
            "chat-ui",
            "interface",
            t("chat_ui.title"),
            t("chat_ui.description"),
            order=20,
            factory=make,
            search=(
                SearchEntry(
                    t("chat_ui.on"),
                    t("chat_ui.on_description"),
                    ("chat", "terminal", "CLI", "Chat UI"),
                ),
            ),
        )
    )
