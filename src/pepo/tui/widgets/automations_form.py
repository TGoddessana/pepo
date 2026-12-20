"""Palette "New automation": a small form (name, bot, when, time, what to do) -> automations.create
for a bot. Anything more (events, results elsewhere, projects) is `pepo automations create`.
Same look as the new-bot form (docs/05: areas by background, no borders)."""

from __future__ import annotations

from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Static

from pepo.contracts.rpc import RpcError
from pepo.tui import ext, glyphs
from pepo.tui.i18n import t
from pepo.tui.theme import TOKENS

FIELDS = [
    ("name", "automations.form.name", ""),
    ("bot", "automations.form.bot", ""),
    ("trigger", "automations.form.trigger", "daily"),
    ("time", "automations.form.time", "09:00"),
    ("prompt", "automations.form.prompt", ""),
]
PRESETS = ("hourly", "daily", "weekdays", "weekly")


def form_params(values: dict[str, str]) -> dict[str, Any]:
    p: dict[str, Any] = {
        "name": values.get("name", "").strip(),
        "bot": values.get("bot", "").strip(),
        "prompt": values.get("prompt", "").strip(),
        "trigger": values.get("trigger", "").strip() or "daily",
    }
    tm = values.get("time", "").strip()
    if tm and p["trigger"].lower() in PRESETS and p["trigger"].lower() != "hourly":
        p["time"] = tm
    return p


class NewAutomationScreen(ModalScreen[str | None]):
    DEFAULT_CSS = """
    NewAutomationScreen { align: center middle; background: $background 60%; }
    NewAutomationScreen > Vertical {
        width: 72; max-width: 95%; height: auto; background: $pane-panel; padding: 1 2;
    }
    NewAutomationScreen .na-title { text-style: bold; height: 1; }
    NewAutomationScreen .na-label { color: $section-label; text-style: bold; height: 1;
        margin-top: 1; }
    NewAutomationScreen Input { border: none; background: $pane-bar; height: 1; padding: 0 1; }
    NewAutomationScreen Input:focus { border: none; background: $pane-row-focus; }
    NewAutomationScreen .na-error { color: $status-failed; height: auto; margin-top: 1; }
    NewAutomationScreen .na-hint { color: $text-muted; height: 1; margin-top: 1; }
    """
    BINDINGS = [Binding("escape", "cancel", show=False)]

    def __init__(self, ctx: ext.ViewContext) -> None:
        super().__init__()
        self.ctx = ctx

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(t("automations.form.title"), classes="na-title")
            for key, label, value in FIELDS:
                yield Static(t(label).upper(), classes="na-label")
                yield Input(value=value, id=f"na-{key}")
            yield Static("", classes="na-error", id="na-error")
            yield Static(glyphs.sym(t("automations.form.hint")), classes="na-hint")

    def on_mount(self) -> None:
        self.query_one("#na-name", Input).focus()

    def values(self) -> dict[str, str]:
        return {key: self.query_one(f"#na-{key}", Input).value for key, _, _ in FIELDS}

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        if event.input.id != f"na-{FIELDS[-1][0]}":
            self.focus_next()
            return
        await self.submit()

    async def submit(self) -> None:
        try:
            a = await self.ctx.client.call("automations.create", form_params(self.values()))
        except RpcError as e:
            self.query_one("#na-error", Static).update(Text(e.message, TOKENS["status-failed"]))
            return
        self.app.notify(t("automations.form.created", name=a["name"]))
        self.dismiss(a["id"])

    def action_cancel(self) -> None:
        self.dismiss(None)
