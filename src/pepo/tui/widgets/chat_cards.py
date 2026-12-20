"""Permission and question cards under a chat (docs/05 "질문 카드와 권한 카드").

Keys (v2.6 canvas): permission a allow once, s allow in this chat, d deny and say why (y, n, t
stay as aliases).
Connector offer (v2.7): c connect (opens the window with the service's fields), s skip.
Question: 1-9 pick (multi-select toggles), the last number writes your own answer, Enter moves on
or sends. The cards only post messages; ChatView makes the daemon calls.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Input, Static

from pepo.chat.tool_policy import read_only_command
from pepo.contracts.connectors import KIND_LABEL
from pepo.tui import glyphs
from pepo.tui.i18n import t
from pepo.tui.plain import plain_text

EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})

CARD_CSS = """
ChatCard {
    height: auto;
    max-width: 76;
    background: $pane-sidebar;
    padding: 0 1;
    margin: 0 0 0 0;
}
ChatCard:focus-within { background: $pane-row-focus; }
ChatCard .card-head { color: $text-muted; height: 1; }
ChatCard .card-title { text-style: bold; height: auto; }
ChatCard .card-detail { color: $text-muted; height: auto; }
ChatCard .card-cmd { background: $pane-main; padding: 0 1; margin: 1 0 0 0; height: auto; }
ChatCard .card-explain { color: $text-muted; height: auto; margin-top: 1; }
ChatCard .card-keys { height: auto; margin-top: 1; }
ChatCard .card-opt { height: auto; }
ChatCard .card-hint { color: $text-disabled; height: 1; }
ChatCard Input { height: 3; margin: 0; }
ChatCard .st-needs { color: $status-needs; }
"""


def badge(key: str) -> Text:
    return Text(f" {key} ", style="bold reverse")


def head_line(left: str, right: str, width: int = 72) -> Text:
    room = max(1, width - len(right) - 1)
    text = Text(left[:room].ljust(room))
    text.append(" " + right)
    return text


GUARD_S = 0.4  # as in worker_approvals


class ChatCard(Vertical, can_focus=True):
    DEFAULT_CSS = CARD_CSS

    def __init__(self, request_id: str, data: dict[str, Any], source: str = "", **kw: Any):
        super().__init__(**kw)
        self.request_id = request_id
        self.data = data
        self.source = source
        self._last_key = time.monotonic()

    def too_soon(self, event: events.Key) -> bool:
        """A card takes the focus when the input is empty, so the next letters of somebody who is
        typing (or a second press meant for the card before) land here. A key is an answer only
        after a moment without any key; the others are dropped."""
        now = time.monotonic()
        early = now - self._last_key < GUARD_S
        self._last_key = now
        if early and self.app.focused is self:
            event.stop()
            event.prevent_default()
            return True
        return False


def permission_title(source: str, tool_name: str) -> str:
    """ "scout wants to run a command" / "... to edit a file" / "... to use <tool>"."""
    name = source or "claude"
    if tool_name == "Bash":
        return t("card.wants_run", name=name)
    if tool_name in EDIT_TOOLS:
        return t("card.wants_edit", name=name)
    return t("card.wants_use", name=name, tool=tool_name or "?")


def only_reads(cmd: Any) -> bool:
    """True when the shell command only reads (the same rule a Look around run is held to)."""
    return read_only_command(cmd)


def permission_explain(tool_name: str, inp: Any) -> str:
    """One plain line on what the request can do (canvas Chat board)."""
    inp = inp if isinstance(inp, dict) else {}
    if tool_name == "Bash":
        cmd = inp.get("command")
        if only_reads(cmd):
            first = str(cmd).split()[0] if str(cmd).split() else ""
            if first == "gh" or (first == "git" and "github.com" in str(cmd)):
                return t("card.explain_read_service", service="GitHub")
            return t("card.explain_read")
        return t("card.explain_other")
    if tool_name in EDIT_TOOLS:
        path = inp.get("file_path") or inp.get("notebook_path")
        if path:
            return t("card.explain_edit", file=os.path.basename(str(path).rstrip("/")) or path)
    return t("card.explain_other")


class KeyButton(Static):
    """One decision, drawn as a key badge and its words; a click does the same as the key."""

    DEFAULT_CSS = """
    KeyButton { width: auto; height: 1; margin-right: 2; }
    KeyButton:hover { background: $pane-row-focus; }
    """

    def __init__(self, key: str, label: str, action: str) -> None:
        text = badge(key)
        text.append(f" {label}")
        super().__init__(text)
        self._action = action

    def on_click(self) -> None:
        card = self.parent.parent if self.parent else None
        if isinstance(card, PermissionCard | ConnectorCard):
            card.perform(self._action)


class PermissionCard(ChatCard):
    BINDINGS = [
        Binding("a", "decide('allow_once')", t("card.allow_once"), show=False),
        Binding("s", "decide('allow_session')", t("card.allow_session"), show=False),
        Binding("d", "deny_why", t("card.deny_why"), show=False),
        # the keys of the first version stay as aliases (not shown)
        Binding("y", "decide('allow_once')", show=False),
        Binding("n", "decide('deny')", show=False),
        Binding("t", "deny_why", show=False),
    ]

    class Decided(Message):
        def __init__(self, request_id: str, decision: dict[str, Any]) -> None:
            super().__init__()
            self.request_id = request_id
            self.decision = decision

    def compose(self) -> ComposeResult:
        d = plain_text(self.data)  # the agent wrote it: nothing in it may redraw the card
        tool = str(d.get("tool_name") or "?")
        yield Static(
            Text.assemble(
                (glyphs.g(glyphs.DOT) + " ", "bold"), permission_title(self.source, tool)
            ),
            classes="card-title st-needs",
            markup=False,
        )
        summary = d.get("summary") or _input_line(d.get("input"))
        inp = d.get("input") if isinstance(d.get("input"), dict) else {}
        shown = inp.get("command") if tool == "Bash" and inp.get("command") else summary
        if shown:
            yield Static(Text(str(shown)), classes="card-cmd", markup=False)
        yield Static(permission_explain(tool, inp), classes="card-explain", markup=False)
        details = []
        for key, label in (
            ("description", ""),
            ("decision_reason", t("chat.why")),
            ("blocked_path", t("chat.path")),
        ):
            v = d.get(key)
            if v and v != summary and v != shown:
                details.append(f"{label} {v}".strip() if label else str(v))
        if details:
            yield Static("\n".join(details), classes="card-detail", markup=False)
        with Horizontal(classes="card-keys"):
            yield KeyButton("a", t("card.btn_once"), "decide('allow_once')")
            yield KeyButton("s", t("card.btn_session"), "decide('allow_session')")
            yield KeyButton("d", t("card.btn_deny"), "deny_why")
        reason = Input(placeholder=t("chat.deny_reason"), id="card-reason")
        reason.display = False
        yield reason

    def perform(self, action: str) -> None:
        if action.startswith("decide("):
            self.action_decide(action[len("decide('") : -2])
        else:
            self.action_deny_why()

    def action_decide(self, decision: str) -> None:
        self.post_message(self.Decided(self.request_id, {"decision": decision}))

    def action_deny_why(self) -> None:
        box = self.query_one("#card-reason", Input)
        box.display = True
        box.focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        msg = event.value.strip()
        dec: dict[str, Any] = {"decision": "deny"}
        if msg:
            dec["message"] = msg
        self.post_message(self.Decided(self.request_id, dec))

    def on_key(self, event: events.Key) -> None:
        if event.key != "escape" and self.too_soon(event):
            return
        # while typing the reason, a/s/d are letters, not actions
        if isinstance(self.app.focused, Input) and event.key in ("y", "a", "s", "d", "n", "t"):
            event.stop()
        # Esc there closes the reason box only; it must not reach ChatView's interrupt
        box = self.query_one("#card-reason", Input)
        if event.key == "escape" and box.display and self.app.focused is box:
            event.stop()
            event.prevent_default()
            box.value = ""
            box.display = False
            self.focus()


class ConnectorCard(ChatCard):
    """A bot offers to connect a service (pepo.connectors.offers). No token is typed here."""

    BINDINGS = [
        Binding("c,enter", "connect", show=False),
        Binding("s", "skip", show=False),
    ]

    class Answered(Message):
        def __init__(self, card: ConnectorCard, connect: bool) -> None:
            super().__init__()
            self.card = card
            self.connect = connect

    def compose(self) -> ComposeResult:
        kind = str(self.data.get("kind") or "")
        service = KIND_LABEL.get(kind, kind)
        yield Static(
            Text.assemble(
                (glyphs.g(glyphs.DOT) + " ", "bold"), t("connect.title_kind", service=service)
            ),
            classes="card-title st-needs",
            markup=False,
        )
        yield Static(t(f"new_bot.connect.{kind}"), classes="card-explain", markup=False)
        with Horizontal(classes="card-keys"):
            yield KeyButton("c", t("connect.connect"), "connect")
            yield KeyButton("s", t("connect.skip"), "skip")

    def on_key(self, event: events.Key) -> None:
        if event.key != "escape":
            self.too_soon(event)

    def perform(self, action: str) -> None:
        self.action_connect() if action == "connect" else self.action_skip()

    def action_connect(self) -> None:
        self.post_message(self.Answered(self, True))

    def action_skip(self) -> None:
        self.post_message(self.Answered(self, False))


class QuestionCard(ChatCard):
    class Answered(Message):
        def __init__(self, request_id: str, answers: dict[str, str | list[str]]) -> None:
            super().__init__()
            self.request_id = request_id
            self.answers = answers

    def __init__(self, request_id: str, data: dict[str, Any], source: str = "", **kw: Any):
        super().__init__(request_id, data, source, **kw)
        self.questions: list[dict[str, Any]] = list(data.get("questions") or [])
        self.index = 0
        self.picked: list[list[str]] = [[] for _ in self.questions]
        self.answers: dict[str, str | list[str]] = {}

    @property
    def q(self) -> dict[str, Any]:
        return self.questions[self.index] if self.questions else {"text": "?", "options": []}

    def compose(self) -> ComposeResult:
        yield Static(id="q-head", classes="card-head")
        yield Static(id="q-title", classes="card-title")
        yield Static(id="q-opts", classes="card-opt")
        own = Input(placeholder=t("card.write_own"), id="q-own")
        own.display = False
        yield own
        yield Static(id="q-hint", classes="card-hint")

    def on_mount(self) -> None:
        self._redraw()

    def _redraw(self) -> None:
        q = self.q
        n, m = self.index + 1, max(1, len(self.questions))
        src = f"{self.source} " if self.source else ""
        self.query_one("#q-head", Static).update(
            head_line(f"{src}{t('chat.needs_you')}", t("card.question_n_of_m", n=n, m=m))
        )
        q = plain_text(q)  # only what is drawn: the answers are keyed by the words as asked
        title = Text(str(q.get("text", "?")), style="bold")
        if q.get("header") and q.get("header") != q.get("text"):
            title.append(f"\n{q['header']}", style="not bold dim")
        self.query_one("#q-title", Static).update(title)
        opts = Text()
        picked = self.picked[self.index] if self.questions else []
        options = list(q.get("options") or [])
        for i, o in enumerate(options):
            label = str(o.get("label", ""))
            if i:
                opts.append("\n")
            opts.append_text(badge(str(i + 1)))
            mark = ("[x] " if label in picked else "[ ] ") if q.get("multi") else ""
            opts.append(f"  {mark}{label}", style="bold" if label in picked else "")
            if o.get("recommended"):
                opts.append(f"   {t('card.recommended')}", style="dim")
            if o.get("description"):
                opts.append(f"\n       {o['description']}", style="dim")
        if options:
            opts.append("\n")
        opts.append_text(badge(str(len(options) + 1)))
        opts.append(f"  {t('card.write_own')}", style="dim")
        self.query_one("#q-opts", Static).update(opts)
        hint = t("chat.question_keys", last=len(options) + 1)
        self.query_one("#q-hint", Static).update(Text(hint))

    def on_key(self, event: events.Key) -> None:
        if isinstance(self.app.focused, Input) or self.too_soon(event):
            return
        options = list(self.q.get("options") or [])
        if event.character and event.character.isdigit():
            event.stop()
            i = int(event.character) - 1
            if i == len(options):
                own = self.query_one("#q-own", Input)
                own.display = True
                own.focus()
            elif 0 <= i < len(options):
                label = str(options[i].get("label", ""))
                picked = self.picked[self.index]
                if self.q.get("multi"):
                    if label in picked:
                        picked.remove(label)
                    else:
                        picked.append(label)
                    self._redraw()
                else:
                    self.picked[self.index] = [label]
                    self._next()
        elif event.key == "enter":
            event.stop()
            self._next()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        text = event.value.strip()
        if not text:
            return
        if self.q.get("multi"):
            self.picked[self.index].append(text)
        else:
            self.picked[self.index] = [text]
        event.input.value = ""
        event.input.display = False
        self.focus()
        self._next()

    def _next(self) -> None:
        if self.questions:
            q = self.q
            picked = self.picked[self.index]
            if picked:
                self.answers[str(q.get("text", ""))] = list(picked) if q.get("multi") else picked[0]
        if self.index + 1 < len(self.questions):
            self.index += 1
            self._redraw()
            return
        if self.answers:
            self.post_message(self.Answered(self.request_id, dict(self.answers)))


def _input_line(inp: Any) -> str:
    if not inp:
        return ""
    s = json.dumps(inp, ensure_ascii=False)
    return glyphs.clip(s, 100)
