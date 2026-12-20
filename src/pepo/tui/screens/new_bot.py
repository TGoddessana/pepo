"""New bot (contracts v2.7; canvas 2026-12-12): a small window over the app, like orca's
(tmp/orca/src/renderer/src/components/bots/NewBotDialog.tsx). Name, what it is for, agent, model,
permission mode; Create is all it takes.

Template opens the Bot templates window; a picked one fills the name and the purpose, which can
still be changed. Create calls bot.create, then bot.kickoff: the window closes with the new bot's
Home Chat, where the bot greets its owner and asks the first question. Services are connected
from that chat, when the bot needs one (pepo.connectors.offers).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, Static, TextArea

from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.tui import glyphs
from pepo.tui.i18n import t
from pepo.tui.theme import TOKENS
from pepo.tui.widgets.bot_face import BotFace

from .bot_templates import BLANK, BotTemplatesScreen
from .forms import FORM_CSS, Choice, FormButton

AGENTS = ["claude", "codex"]
PERMISSION_MODES = ["default", "acceptEdits", "plan", "bypassPermissions"]


@dataclass
class NewBotResult:
    bot: dict[str, Any]  # what bot.create returned
    opened: dict[str, Any] | None = None  # the Home Chat (bot.kickoff), None when it failed


class NewBotScreen(ModalScreen[NewBotResult | None]):
    DEFAULT_CSS = (
        FORM_CSS
        + """
    NewBotScreen { align: center middle; }
    NewBotScreen #nb-who { height: 3; margin-top: 1; }
    NewBotScreen #nb-who > Vertical { margin-left: 2; height: 3; }
    NewBotScreen #nb-who .f-label { margin-top: 0; }
    NewBotScreen #nb-scroll { height: auto; scrollbar-size: 0 0; }
    NewBotScreen #nb-for { height: 4; border: none; padding: 0 1; background: $pane-bar; }
    NewBotScreen #nb-for:focus { border: none; background: $pane-row-focus; }
    NewBotScreen #nb-runs { height: auto; }
    NewBotScreen #nb-runs > Vertical { height: auto; width: 1fr; }
    NewBotScreen #nb-runs > #nb-agent-box { width: 26; }
    NewBotScreen #nb-comes { height: auto; }
    """
    )
    BINDINGS = [
        Binding("escape", "cancel", show=False),
        Binding("ctrl+t", "template", show=False, priority=True),
        Binding("ctrl+s", "create", show=False, priority=True),
    ]

    def __init__(self, client: Any) -> None:
        super().__init__()
        self.client = client
        self.template: dict[str, Any] | None = None
        self.busy = False

    # ------------------------------------------------------------------ layout

    def compose(self) -> ComposeResult:
        with Vertical(classes="form"):
            with Horizontal(classes="f-head"):
                yield Static(t("new_bot.title"), classes="f-title")
                yield FormButton("x", id="nb-close")
            with VerticalScroll(id="nb-scroll", can_focus=False):
                with Horizontal(id="nb-who"):
                    yield BotFace("", "intro", id="nb-face")
                    with Vertical():
                        yield Static(t("new_bot.blank.name").upper(), classes="f-label")
                        yield Input(placeholder=t("new_bot.blank.name_hint"), id="nb-name")
                        yield Static("", id="nb-error", classes="f-error")
                yield Static(t("new_bot.blank.purpose").upper(), classes="f-label")
                yield TextArea(
                    id="nb-for",
                    placeholder=t("new_bot.purpose_hint"),
                    tab_behavior="focus",
                    soft_wrap=True,
                )
                with Horizontal(id="nb-runs"):
                    with Vertical(id="nb-agent-box"):
                        yield Static(t("new_bot.blank.agent").upper(), classes="f-label")
                        yield Choice([(a, a) for a in AGENTS], id="nb-agent")
                    with Vertical():
                        yield Static(t("new_bot.blank.model").upper(), classes="f-label")
                        yield Input(placeholder=t("new_bot.blank.model_hint"), id="nb-model")
                yield Static(t("new_bot.blank.permission").upper(), classes="f-label")
                yield Choice(
                    [(t(f"bots.permission.{m}"), m) for m in PERMISSION_MODES], id="nb-permission"
                )
                with Vertical(id="nb-comes"):
                    yield Static(t("new_bot.comes_with").upper(), classes="f-label")
                    yield Static("", id="nb-comes-body", classes="f-text")
            with Horizontal(classes="f-row"):
                yield FormButton(t("new_bot.template"), "^T", id="nb-template", classes="-first")
                yield Static("", classes="f-fill")
                yield FormButton(t("modal.cancel"), "Esc", id="nb-cancel")
                yield FormButton(t("modal.create"), "^S", main=True, id="nb-create")

    def on_mount(self) -> None:
        self.query_one("#nb-comes").display = False
        self.query_one("#nb-name", Input).focus()
        self.run_worker(self._load_agents(), group="nb-agents", exclusive=True)

    async def _load_agents(self) -> None:
        """Settings > Agents: the agents found; "Default agent" picked (a bot has no shell: Blank
        Terminal means Auto here)."""
        from pepo.tui import agent_choices

        found = await agent_choices.load(self.client)
        pick = self.query_one("#nb-agent", Choice)
        picked = found.pick(blank_ok=False)
        pick.options = [(a, a) for a, _ in found.agents]
        pick.index = [a for a, _ in found.agents].index(picked) if picked else 0
        pick.refresh()

    def on_resize(self, event: events.Resize) -> None:
        # in a short window the fields scroll; the title and the buttons stay in reach
        around = 5  # padding, title, the button row and its margin
        self.query_one("#nb-scroll").styles.max_height = max(3, event.size.height - 2 - around)

    def _error(self, text: str = "") -> None:
        # Text, not str: daemon messages can hold "[...]", which Static would parse as markup
        self.query_one("#nb-error", Static).update(Text(text))

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "nb-name":
            self._error()
            face = self.query_one("#nb-face", BotFace)
            face.set_name(event.value.strip())
            face.set_state("working" if event.value.strip() else "intro")

    # ------------------------------------------------------------------ template

    async def action_template(self) -> None:
        if self.busy:
            return
        try:
            templates = (await self.client.call("bot.template.list", {})).get("templates", [])
        except Exception as e:
            self._error(t("new_bot.templates.failed", error=_msg(e)))
            return
        self.app.push_screen(BotTemplatesScreen(list(templates)), self._picked)

    def _picked(self, tp: dict[str, Any] | str | None) -> None:
        if tp is None:
            return
        self.template = tp if isinstance(tp, dict) else None
        name = purpose = ""
        body = Text()
        if self.template is not None:
            name = glyphs.plain(self.template["name"])
            purpose = self.template.get("description") or ""
            for key in ("watches", "does", "reports"):
                if self.template.get(key):
                    if body:
                        body.append("\n")
                    body.append(f"{t(f'new_bot.{key}')}: ", TOKENS["section-label"])
                    body.append(glyphs.plain(self.template[key]))
        assert tp == BLANK or self.template is not None
        self.query_one("#nb-name", Input).value = name
        self.query_one("#nb-for", TextArea).text = glyphs.plain(purpose)
        self.query_one("#nb-comes-body", Static).update(body)
        self.query_one("#nb-comes").display = bool(body)
        self.query_one("#nb-name", Input).focus()

    # ------------------------------------------------------------------ create

    def params(self) -> dict[str, Any] | None:
        """The form as bot.create params; None (and the error shown) when the name is missing."""
        name = self.query_one("#nb-name", Input).value.strip()
        if not name:
            self._error(t("new_bot.blank.name_required"))
            self.query_one("#nb-name", Input).focus()
            return None
        p: dict[str, Any] = {
            "name": name,
            "agent": self.query_one("#nb-agent", Choice).value,
            "permission_mode": self.query_one("#nb-permission", Choice).value,
        }
        if model := self.query_one("#nb-model", Input).value.strip():
            p["model"] = model
        purpose = self.query_one("#nb-for", TextArea).text.strip()
        if self.template is None:
            if purpose:
                p["soul"] = purpose
        else:
            p["template"] = self.template["id"]
            if purpose and purpose != glyphs.plain(self.template.get("description") or "").strip():
                p["purpose"] = purpose
        return p

    async def action_create(self) -> None:
        if self.busy or (params := self.params()) is None:
            return
        self.busy = True
        self.run_worker(self._create(params), exclusive=True)

    async def _create(self, params: dict[str, Any]) -> None:
        try:
            # orca: tmp/orca/src/cli/specs/bot.ts:13-41 (--name, --purpose, --agent, --model)
            bot = await self.client.call("bot.create", params)
        except Exception as e:
            self.busy = False
            self._error(t("new_bot.failed", error=_msg(e)))
            return
        opened = None
        try:
            opened = await self._open_home(bot["id"])
        except Exception as e:  # the bot is there: its row in the sidebar opens the chat
            self.app.notify(Text(_msg(e)).plain, severity="error", markup=False)
        self.dismiss(NewBotResult(bot, opened))

    async def _open_home(self, bot_id: str) -> dict[str, Any]:
        try:
            return await self.client.call("bot.kickoff", {"bot": bot_id})
        except RpcError as e:
            if e.code != ErrorCode.METHOD_NOT_FOUND:
                raise
            return await self.client.call("bot.chat.open", {"bot": bot_id})  # daemon before v2.7

    # ------------------------------------------------------------------ events

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        await self.action_create()

    async def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        if event.button.id == "nb-create":
            await self.action_create()
        elif event.button.id == "nb-template":
            await self.action_template()
        else:
            self.action_cancel()

    def action_cancel(self) -> None:
        if not self.busy:
            self.dismiss(None)


def _msg(e: Exception) -> str:
    return str(getattr(e, "message", None) or e)
