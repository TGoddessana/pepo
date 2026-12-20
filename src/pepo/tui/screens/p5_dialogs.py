"""Small windows the P5 data pages share (docs/11): a yes / no question, one line of text, the
account sign-in, and the MCP server form. Their frame is forms.FORM_CSS, like every pepo window.
"""

from __future__ import annotations

import shlex
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Static, TextArea

from pepo.contracts.p5_data import MCP_AGENTS
from pepo.tui.i18n import t

from .forms import FORM_CSS, Choice, FormButton

DIALOG_CSS = (
    FORM_CSS
    + """
AskScreen, TextScreen, SignInScreen, McpServerScreen { align: center middle;
    background: $background 60%; }
.form .f-pre { height: auto; color: $text-muted; }
.form TextArea { height: 4; border: none; background: $pane-bar; padding: 0 1; }
.form TextArea:focus { border: none; background: $pane-row-focus; }
"""
)


def error_words(error: BaseException) -> str:
    return str(getattr(error, "message", None) or error or type(error).__name__)


class AskScreen(ModalScreen[bool]):
    """A question with one confirming button. Escape and Cancel answer no."""

    DEFAULT_CSS = DIALOG_CSS
    BINDINGS = [Binding("escape", "no", show=False)]

    def __init__(self, title: str, body: str, confirm: str) -> None:
        super().__init__()
        self.caption, self.body, self.confirm = title, body, confirm

    def compose(self) -> ComposeResult:
        with Vertical(classes="form"):
            yield Static(Text(self.caption), classes="f-title")
            yield Static(Text(self.body), classes="f-dim")
            with Horizontal(classes="f-row"):
                yield Static("", classes="f-fill")
                yield FormButton(t("p5.cancel"), "Esc", id="ask-no")
                yield FormButton(self.confirm, main=True, id="ask-yes")

    def on_mount(self) -> None:
        self.query_one("#ask-no", FormButton).focus()  # the safe answer has the cursor

    def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        self.dismiss(event.button.id == "ask-yes")

    def action_no(self) -> None:
        self.dismiss(False)


class TextScreen(ModalScreen[str | None]):
    """One line of text. Enter gives it (may be empty), Escape gives None."""

    DEFAULT_CSS = DIALOG_CSS
    BINDINGS = [Binding("escape", "cancel", show=False)]

    def __init__(self, title: str, hint: str = "", value: str = "") -> None:
        super().__init__()
        self.caption, self.hint, self.initial = title, hint, value

    def compose(self) -> ComposeResult:
        with Vertical(classes="form"):
            yield Static(Text(self.caption), classes="f-title")
            yield Input(self.initial, placeholder=self.hint, id="text-value")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.dismiss(event.value.strip())

    def action_cancel(self) -> None:
        self.dismiss(None)


class SignInScreen(ModalScreen[dict[str, Any] | None]):
    """The sign-in when pepo has no workspace to open a terminal in: it shows the agent's own
    login command (with the account's folder) for the person to run in a shell, and Finish adds
    the account. The usual way is a terminal tab, pepo.tui.plugins.p5_data.SignIns.
    Gives {"state", "account_id"}, or None when cancelled (an unfinished folder is removed)."""

    DEFAULT_CSS = DIALOG_CSS
    BINDINGS = [
        Binding("escape", "cancel", show=False),
        Binding("ctrl+s", "finish", show=False, priority=True),
    ]

    def __init__(self, client: Any, provider: str, name: str, sign_in: dict[str, Any]) -> None:
        super().__init__()
        self.client = client
        self.provider, self.provider_name, self.sign_in = provider, name, sign_in
        self.busy = False

    def compose(self) -> ComposeResult:
        with Vertical(classes="form"):
            yield Static(t("accounts.signin.title", provider=self.provider_name), classes="f-title")
            yield Static(t("accounts.signin.manual"), id="si-body", classes="f-text")
            command = t("accounts.signin.command", command=sign_in_command(self.sign_in))
            yield Static(Text(command), id="si-command", classes="f-pre")
            yield Static("", id="si-status", classes="f-error", markup=False)
            with Horizontal(classes="f-row"):
                yield Static("", classes="f-fill")
                yield FormButton(t("p5.cancel"), "Esc", id="si-cancel")
                yield FormButton(t("accounts.signin.finish"), "^S", main=True, id="si-finish")

    def _say(self, text: str) -> None:
        self.query_one("#si-status", Static).update(Text(text))

    def _ref(self) -> dict[str, Any]:
        return {"provider": self.provider, "account_id": self.sign_in["account_id"]}

    async def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        if event.button.id == "si-finish":
            await self.action_finish()
        else:
            await self.action_cancel()

    async def action_finish(self) -> None:
        if self.busy:
            return
        self.busy = True
        try:
            state = await self.client.call("accounts.finish", self._ref())
        except Exception as e:
            self._say(error_words(e))
            return
        finally:
            self.busy = False
        self.dismiss({"state": state, "account_id": self.sign_in["account_id"]})

    async def action_cancel(self) -> None:
        try:
            await self.client.call("accounts.cancel", self._ref())
        except Exception:
            pass
        self.dismiss(None)


def sign_in_command(sign_in: dict[str, Any]) -> str:
    env = " ".join(f"{k}={shlex.quote(v)}" for k, v in sign_in["env"].items())
    return f"{env} {shlex.join(sign_in['argv'])}"


def parse_pairs(text: str) -> dict[str, str]:
    """KEY=VALUE lines. Raises ValueError naming the first line that is not one."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        key, sep, value = line.partition("=")
        if not sep or not key.strip():
            raise ValueError(t("mcp.form.bad_pair", line=line))
        out[key.strip()] = value
    return out


class AgentPicks(Static, can_focus=True):
    """The agents a server is on for: left / right moves, space switches one."""

    BINDINGS = [
        Binding("left", "move(-1)", show=False),
        Binding("right", "move(1)", show=False),
        Binding("space", "flip", show=False),
        Binding("enter", "flip", show=False),
    ]
    DEFAULT_CSS = "AgentPicks { height: auto; } AgentPicks:focus { background: $pane-row-focus; }"

    def __init__(self, agents: list[tuple[str, str]], off: set[str], **kw: Any) -> None:
        super().__init__("", **kw)
        self.agents, self.off, self.at = agents, set(off), 0

    def on_mount(self) -> None:
        self.draw()

    def draw(self) -> None:
        out = Text()
        for i, (agent, name) in enumerate(self.agents):
            mark = "[ ]" if agent in self.off else "[x]"
            style = "bold" if agent not in self.off else "dim"
            if i == self.at and self.has_focus:
                style += " reverse"
            out.append(f"{mark} {name}", style)
            out.append("   ")
        self.update(out)

    def on_focus(self) -> None:
        self.draw()

    def on_blur(self) -> None:
        self.draw()

    def action_move(self, delta: int) -> None:
        self.at = (self.at + delta) % len(self.agents)
        self.draw()

    def action_flip(self) -> None:
        agent = self.agents[self.at][0]
        self.off.symmetric_difference_update({agent})
        self.draw()


class McpServerScreen(ModalScreen[dict[str, Any] | None]):
    """Add or edit a server in pepo's list. Values of env and headers are never shown again: an
    edit leaves them as they are unless something is typed. Gives the new McpState."""

    DEFAULT_CSS = DIALOG_CSS + "McpServerScreen .form { width: 84; }"
    BINDINGS = [
        Binding("escape", "cancel", show=False),
        Binding("ctrl+s", "save", show=False, priority=True),
    ]

    def __init__(
        self,
        client: Any,
        agents: list[dict[str, Any]],
        projects: list[tuple[str, str]],
        server: dict[str, Any] | None = None,
        prefill: dict[str, Any] | None = None,
    ) -> None:
        super().__init__()
        self.client, self.server = client, server
        # a catalog entry that takes a token: its name, address and header to fill in (orca
        # opens "Custom server" prefilled, mcp-server-catalog.ts:13)
        self.prefill = prefill or {}
        self.agents = [(a["id"], a["name"]) for a in agents if a["id"] in MCP_AGENTS]
        self.projects = projects
        self.busy = False

    def compose(self) -> ComposeResult:
        s = self.server or {}
        pre = self.prefill
        http = bool(s.get("url") or pre.get("url"))
        command = shlex.join([s["command"], *s.get("args", [])]) if s.get("command") else ""
        scopes = [(t("mcp.scope.user"), "user")] + [
            (t("mcp.scope.project", project=name), pid) for name, pid in self.projects
        ]
        with Vertical(classes="form"):
            title = t("mcp.form.edit", name=s["name"]) if s else t("mcp.form.new")
            yield Static(Text(title), classes="f-title")
            yield Static(t("mcp.form.name").upper(), classes="f-label")
            yield Input(s.get("name") or pre.get("name", ""), id="mf-name")
            yield Static(t("mcp.form.kind").upper(), classes="f-label")
            yield Choice(
                [(t("mcp.form.kind.command"), "command"), (t("mcp.form.kind.http"), "http")],
                "http" if http else "command",
                id="mf-kind",
            )
            yield Static(t("mcp.form.command").upper(), classes="f-label", id="mf-command-label")
            yield Input(command, placeholder=t("mcp.form.command.hint"), id="mf-command")
            yield Static(t("mcp.form.url").upper(), classes="f-label", id="mf-url-label")
            yield Input(s.get("url") or pre.get("url", ""), placeholder="https://", id="mf-url")
            yield Static("", classes="f-label", id="mf-pairs-label")
            yield Static("", classes="f-dim", id="mf-keep", markup=False)
            yield TextArea(pre.get("pairs", ""), id="mf-pairs")
            # round 2: how the server reaches the agents (orca's bridge, `pepo mcp connect`)
            yield Static(t("mcp.form.delivery").upper(), classes="f-label")
            yield Choice(
                [
                    (t("mcp.form.delivery.file"), "file"),
                    (t("mcp.form.delivery.bridge"), "bridge"),
                ],
                "bridge" if s.get("bridge") else "file",
                id="mf-delivery",
            )
            if not s:
                yield Static(t("mcp.form.scope").upper(), classes="f-label")
                yield Choice(scopes, "user", id="mf-scope")
            yield Static(t("mcp.form.agents").upper(), classes="f-label")
            yield AgentPicks(self.agents, set(s.get("agents_off") or []), id="mf-agents")
            yield Static("", id="mf-status", classes="f-error", markup=False)
            with Horizontal(classes="f-row"):
                yield Static("", classes="f-fill")
                yield FormButton(t("p5.cancel"), "Esc", id="mf-cancel")
                yield FormButton(t("p5.save"), "^S", main=True, id="mf-save")

    def on_mount(self) -> None:
        self._kind()
        self.query_one("#mf-name", Input).focus()

    def _kind(self) -> None:
        http = self.query_one("#mf-kind", Choice).value == "http"
        for wid in ("#mf-command", "#mf-command-label"):
            self.query_one(wid).display = not http
        for wid in ("#mf-url", "#mf-url-label"):
            self.query_one(wid).display = http
        label = t("mcp.form.headers") if http else t("mcp.form.env")
        self.query_one("#mf-pairs-label", Static).update(label.upper())
        s = self.server or {}
        same_kind = bool(s.get("url")) == http
        keys = (s.get("header_keys") if http else s.get("env_keys")) or []
        keep = self.query_one("#mf-keep", Static)
        keep.update(t("mcp.form.keep", keys=", ".join(keys)) if keys and same_kind else "")
        keep.display = bool(keys and same_kind)

    def on_choice_changed(self, event: Choice.Changed) -> None:
        if event.choice.id == "mf-kind":
            event.stop()
            self._kind()

    def _say(self, text: str) -> None:
        self.query_one("#mf-status", Static).update(Text(text))

    async def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        if event.button.id == "mf-save":
            await self.action_save()
        else:
            self.action_cancel()

    def action_cancel(self) -> None:
        if not self.busy:
            self.dismiss(None)

    async def action_save(self) -> None:
        if self.busy:
            return
        http = self.query_one("#mf-kind", Choice).value == "http"
        name = self.query_one("#mf-name", Input).value.strip()
        pairs_text = self.query_one("#mf-pairs", TextArea).text
        off = sorted(self.query_one("#mf-agents", AgentPicks).off)
        try:
            pairs = parse_pairs(pairs_text)
            words = shlex.split(self.query_one("#mf-command", Input).value)
        except ValueError as e:
            self._say(str(e))
            return
        params: dict[str, Any] = {"name": name}
        bridge = self.query_one("#mf-delivery", Choice).value == "bridge"
        if self.server is None:
            if bridge:
                params["bridge"] = True
            if self.prefill.get("catalog"):
                params["catalog"] = self.prefill["catalog"]
        elif bridge != bool(self.server.get("bridge")):
            params["bridge"] = bridge
        if http:
            params["url"] = self.query_one("#mf-url", Input).value.strip()
        else:
            params["command"] = words[0] if words else ""
            params["args"] = words[1:]
        if self.server is None:
            scope = self.query_one("#mf-scope", Choice).value
            params.update(
                {"headers" if http else "env": pairs},
                scope="user" if scope == "user" else "project",
                agents=[a for a, _n in self.agents if a not in off],
            )
            if scope != "user":
                params["project_id"] = scope
            method = "mcp.add"
        else:
            params["id"] = self.server["id"]
            params["agents_off"] = off
            if pairs_text.strip():  # typed: replace; empty: keep what is stored
                params["headers" if http else "env"] = pairs
            if self.server.get("project_id"):
                params["project_id"] = self.server["project_id"]
            method = "mcp.update"
        self.busy = True
        try:
            state = await self.client.call(method, params)
        except Exception as e:
            self._say(error_words(e))
            return
        finally:
            self.busy = False
        self.dismiss(state)
