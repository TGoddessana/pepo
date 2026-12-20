"""Connect a service to a bot: a small window with the few fields that service needs (v2.7).

Opened by the Connect card in a bot's chat (chat_cards.ConnectorCard) and by "+ Connect a service"
in the Connectors panel. Calls connectors.add (or update), connectors.set-token per token, then
connectors.test. A token is typed in a hidden field, goes to connectors.set-token only, and the
field is emptied as soon as it is sent. It closes with the connector's id once it is connected.
"""

from __future__ import annotations

import asyncio
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Input, Static

from pepo.contracts.connectors import KIND_LABEL, SECRET_KEYS
from pepo.tui import glyphs
from pepo.tui.i18n import t

from .forms import FORM_CSS, Choice, FormButton

# (key, where it goes, required). "secret" goes only to connectors.set-token. owner_id is the
# owner's account on that service (CLI: --owner-id).
FIELDS: dict[str, list[tuple[str, str, bool]]] = {
    "slack": [
        ("bot_token", "secret", True),
        ("app_token", "secret", True),
        ("owner_id", "setting", False),
    ],
    "telegram": [("bot_token", "secret", True), ("owner_id", "setting", False)],
    "github": [("repos", "setting", False), ("owner_id", "setting", False)],
    "linear": [("api_key", "secret", True), ("owner_id", "setting", False)],
}
TRIES, WAIT_S = 10, 0.5  # a service that is "connecting" gets 5 s to finish


class ConnectScreen(ModalScreen[str | None]):
    DEFAULT_CSS = (
        FORM_CSS
        + """
    ConnectScreen { align: center middle; }
    ConnectScreen #cn-fields { height: auto; }
    ConnectScreen #cn-status { margin-top: 1; }
    """
    )
    BINDINGS = [
        Binding("escape", "close", show=False),
        Binding("ctrl+s", "connect", show=False, priority=True),
    ]

    def __init__(
        self,
        client: Any,
        bots: list[tuple[str, str]],  # (name, id); the first is picked
        kind: str | None = None,
        connector_id: str | None = None,
    ) -> None:
        super().__init__()
        self.client = client
        self.bots = bots
        self.fixed_kind = kind
        self.kind = kind or next(iter(FIELDS))
        # a connector this window (or the bot's earlier try) made, to finish and not to double
        self.made: dict[tuple[str, str], str] = {}
        if kind and connector_id:
            self.made[(bots[0][1], kind)] = connector_id
        self.sent: set[tuple[str, str]] = set()  # (connector id, key) the daemon has
        self.busy = False

    def compose(self) -> ComposeResult:
        with Vertical(classes="form"):
            title = (
                t("connect.title_kind", service=KIND_LABEL[self.kind])
                if self.fixed_kind
                else t("connect.title")
            )
            yield Static(title, classes="f-title")
            if len(self.bots) > 1:
                yield Static(t("connect.bot").upper(), classes="f-label")
                yield Choice(self.bots, id="cn-bot")
            if not self.fixed_kind:
                yield Static(t("connect.service").upper(), classes="f-label")
                yield Choice([(KIND_LABEL[k], k) for k in FIELDS], self.kind, id="cn-kind")
            yield Static("", id="cn-about", classes="f-dim")
            yield Vertical(id="cn-fields")
            yield Static("", id="cn-status", classes="f-error")
            with Horizontal(classes="f-row"):
                yield Static(t("connect.hidden"), id="cn-note", classes="f-fill")
                yield FormButton(t("modal.cancel"), "Esc", id="cn-cancel")
                yield FormButton(t("connect.connect"), "^S", main=True, id="cn-connect")

    async def on_mount(self) -> None:
        await self._fields()

    async def _fields(self) -> None:
        kind, label = self.kind, KIND_LABEL[self.kind]
        self.query_one("#cn-about", Static).update(t(f"new_bot.connect.{kind}"))
        self.query_one("#cn-note").visible = bool(SECRET_KEYS[kind])
        self._say("")
        widgets: list[Widget] = []
        for key, where, _req in FIELDS[kind]:
            owner = key == "owner_id"
            title = t(f"new_bot.field.{key}", service=label) if owner else t(f"new_bot.field.{key}")
            hint = t(f"new_bot.field.{key}_hint") if where == "setting" else ""
            widgets.append(Static(title.upper(), classes="f-label"))
            widgets.append(Input(placeholder=hint, password=where == "secret", id=f"cn-{key}"))
        box = self.query_one("#cn-fields", Vertical)
        await box.remove_children()
        await box.mount(*widgets)
        if self.fixed_kind or not isinstance(self.focused, Choice):
            self.query_one(f"#cn-{FIELDS[kind][0][0]}", Input).focus()

    async def on_choice_changed(self, event: Choice.Changed) -> None:
        event.stop()
        if event.choice.id == "cn-kind" and not self.busy:
            self.kind = event.choice.value
            await self._fields()

    def _say(self, text: str, *, error: bool = True) -> None:
        # Text, not str: a daemon message can hold "[...]", which Static would parse as markup
        line = self.query_one("#cn-status", Static)
        line.update(Text(text))
        line.set_classes("f-error" if error else "f-dim")

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        await self.action_connect()

    async def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        if event.button.id == "cn-connect":
            await self.action_connect()
        else:
            self.action_close()

    def action_close(self) -> None:
        if not self.busy:
            self.dismiss(None)

    async def action_connect(self) -> None:
        if not self.busy:
            self.busy = True
            # a worker: a message handler that waits on the network would freeze the window
            self.run_worker(self._connect(), exclusive=True)

    def _bot_id(self) -> str:
        return self.query_one("#cn-bot", Choice).value if len(self.bots) > 1 else self.bots[0][1]

    async def _connect(self) -> None:
        kind, bot_id = self.kind, self._bot_id()
        cid = self.made.get((bot_id, kind))
        settings: dict[str, Any] = {}
        secrets: dict[str, str] = {}
        try:
            for key, where, required in FIELDS[kind]:
                value = self.query_one(f"#cn-{key}", Input).value.strip()
                if where == "secret":
                    if value:
                        secrets[key] = value
                    elif required and (cid, key) not in self.sent:
                        self._say(
                            t("new_bot.connect.token_required", field=t(f"new_bot.field.{key}"))
                        )
                        return
                elif value:
                    settings[key] = value.replace(",", " ").split() if key == "repos" else value
            self._say(t("new_bot.connect.working"), error=False)
            if cid is None:
                cfg = await self.client.call(
                    "connectors.add", {"bot": bot_id, "kind": kind, "settings": settings}
                )
                cid = self.made[(bot_id, kind)] = str(cfg["id"])
            elif settings:
                await self.client.call(
                    "connectors.update", {"connector_id": cid, "settings": settings}
                )
            for key in list(secrets):
                await self.client.call(
                    "connectors.set-token", {"connector_id": cid, "key": key, "value": secrets[key]}
                )
                self.sent.add((cid, key))
                self.query_one(f"#cn-{key}", Input).value = ""  # not kept anywhere
            status = await self._status(cid)
        except Exception as e:
            msg = str(getattr(e, "message", None) or e)
            for v in secrets.values():
                msg = msg.replace(v, "***")
            self._say(t("new_bot.connect.failed", error=msg))
            return
        finally:
            secrets.clear()
            self.busy = False
        state = status.get("state") or "off"
        if state == "connected":
            self.dismiss(cid)
            return
        line = t(f"new_bot.connect.state.{state}", service=KIND_LABEL[kind])
        if status.get("detail"):
            line += f" {glyphs.plain(str(status['detail']))}"
        self._say(line)

    async def _status(self, cid: str) -> dict[str, Any]:
        for _ in range(TRIES):
            status = await self.client.call("connectors.test", {"connector_id": cid})
            if status.get("state") != "connecting":
                break
            await asyncio.sleep(WAIT_S)
        return status
