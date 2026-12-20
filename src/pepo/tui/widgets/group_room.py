"""Group room view (tab kind "group-room", target = group id) and the new-room modal.

docs/02 scene 2 and docs/05: messages with speaker labels (you / bot name / pepo), dim time on the
right, hand-offs as a dim line under the reply; a members column with each member's turn state
(idle / reserved / working) and Stop; an input that posts (@Name wakes that bot). Live through
bot.group.message (room lines + member snapshot) and chat.event (member turns start and end).
"""

from __future__ import annotations

import logging
import time
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Select, Static

from pepo.contracts.mentions import mention_segments
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.tui import glyphs
from pepo.tui.ext import ViewContext
from pepo.tui.i18n import t
from pepo.tui.theme import TOKENS

from .rows import two_sided

log = logging.getLogger("pepo.tui.group_room")

DIM = TOKENS["section-label"]
TURN_LOOKS = {  # docs/05 status table: glyph + color + word
    "working": ("●", "status-working"),
    "reserved": ("~", "status-waiting"),
    "idle": ("○", "status-idle"),
}


def clock(at_ms: int) -> str:
    return time.strftime("%H:%M", time.localtime(at_ms / 1000))


def with_mentions(text: str, names: list[str]) -> Text:
    out = Text()
    for chunk, is_mention in mention_segments(text, names):
        out.append(chunk, f"bold {TOKENS['speaker-bot']}" if is_mention else "")
    return out


async def bot_names(client: Any) -> dict[str, str]:
    """id -> name from bot.list (lane F); empty when the daemon has no bots yet."""
    try:
        res = await client.call("bot.list", {})
    except RpcError as e:
        if e.code == ErrorCode.METHOD_NOT_FOUND:
            return {}
        raise
    return {b["id"]: b["name"] for b in res.get("bots", [])}


class RoomMessage(Static):
    DEFAULT_CSS = """
    RoomMessage { height: auto; max-width: 80; margin-bottom: 1; }
    """

    def __init__(self, msg: dict[str, Any], names: dict[str, str]) -> None:
        super().__init__(classes="room-message")
        self.msg = msg
        self.names = names

    def render(self) -> Text:
        m, names = self.msg, self.names
        width = max(20, self.content_region.width or 72)
        # styles go on spans, not the Text's base style, so they do not run into the body
        label = Text()
        if m["author"] == "owner":
            label.append(t("group.you"), f"bold {TOKENS['speaker-you']}")
        elif m["author"] == "bot":
            name = names.get(m.get("bot_id") or "", m.get("bot_id") or "bot")
            label.append(name, f"bold {TOKENS['speaker-bot']}")
        else:
            label.append(t("group.pepo"), f"bold {DIM}")
        out = two_sided(label, Text(clock(m["at"]), DIM), width)
        body = with_mentions(m["text"], list(names.values()))
        if m["author"] == "pepo":
            body.stylize(DIM)
        for line in body.split("\n", allow_blank=True):
            out.append("\n  ")
            out.append_text(line)
        woke = [names.get(b, b) for b in m.get("mentions") or []]
        if woke and m["author"] == "bot":
            out.append("\n  ")
            out.append(
                f"{glyphs.g(glyphs.NEXT)} " + t("group.handed_off", names=", ".join(woke)), DIM
            )
        elif woke:
            out.append("\n  ")
            out.append(f"{glyphs.g(glyphs.NEXT)} " + t("group.woke", names=", ".join(woke)), DIM)
        return out


class MemberRow(Static):
    DEFAULT_CSS = """
    MemberRow { height: 1; }
    """

    def __init__(self, bot_id: str) -> None:
        super().__init__(classes="member-row")
        self.bot_id = bot_id
        self.name_ = bot_id
        self.turn = "idle"

    def set(self, name: str, turn: str) -> None:
        self.name_, self.turn = name, turn
        self.refresh()

    def render(self) -> Text:
        glyph, color = TURN_LOOKS.get(self.turn, TURN_LOOKS["idle"])
        left = Text()
        left.append(glyphs.sym(glyph) + " ", TOKENS[color])
        left.append(self.name_)
        right = Text(t(f"group.turn.{self.turn}"), TOKENS[color])
        return two_sided(left, right, max(10, self.content_region.width or 26))


class GroupRoomView(Vertical):
    """One room, as a PepoApp tab."""

    DEFAULT_CSS = """
    GroupRoomView { height: 1fr; background: $pane-main; }
    GroupRoomView #room-head { height: 1; padding: 0 1; background: $pane-bar; }
    GroupRoomView #room-body { height: 1fr; }
    GroupRoomView #room-main { width: 1fr; height: 1fr; }
    GroupRoomView #room-log { height: 1fr; padding: 1 2 0 2; background: $pane-main; }
    GroupRoomView #room-empty { color: $text-muted; }
    GroupRoomView #room-input { border: none; background: $pane-bar; height: 1; padding: 0 1;
        margin: 0 1; }
    GroupRoomView #room-input:focus { border: none; background: $pane-row-focus; }
    GroupRoomView #room-hint { height: 1; color: $text-muted; padding: 0 2; }
    GroupRoomView #room-hint.-error { color: $status-failed; }
    GroupRoomView #room-side { width: 30; height: 1fr; background: $pane-panel; padding: 0 1; }
    GroupRoomView .section-label { color: $section-label; text-style: bold; margin-top: 1;
        height: 1; }
    GroupRoomView #room-stop { margin-top: 1; width: 100%; height: 1; min-width: 0;
        border: none; background: $pane-bar; color: $status-failed; }
    GroupRoomView #room-stop:hover { background: $pane-row-focus; }
    """
    BINDINGS = [Binding("ctrl+s", "stop", show=False, priority=True)]

    def __init__(self, ctx: ViewContext) -> None:
        super().__init__(id="group-room")
        self.ctx = ctx
        self.group_id = ctx.target
        self.group: dict[str, Any] | None = None
        self.names: dict[str, str] = {}
        self.seqs: set[int] = set()
        self._off: Any = None

    def compose(self) -> ComposeResult:
        yield Static(t("group.loading"), id="room-head")
        with Horizontal(id="room-body"):
            with Vertical(id="room-main"):
                with VerticalScroll(id="room-log"):
                    yield Static(t("group.empty"), id="room-empty")
                yield Input(placeholder=glyphs.sym(t("group.input_hint")), id="room-input")
                yield Static(t("group.keys"), id="room-hint")
            with Vertical(id="room-side"):
                yield Static(t("group.members"), classes="section-label")
                yield Vertical(id="room-members")
                yield Button(f"{t('group.stop')}  ^S", id="room-stop")

    async def on_mount(self) -> None:
        self._off = self.ctx.on_event(["bot.group.message", "chat.event"], self._on_event)
        await self.reload()

    def on_unmount(self) -> None:
        if self._off:
            self._off()

    # ---------------------------------------------------------------- data

    async def reload(self) -> None:
        client = self.ctx.client
        try:
            self.names = await bot_names(client)
            res = await client.call("bot.group.members", {"group_id": self.group_id})
        except RpcError as e:
            self.query_one("#room-head", Static).update(
                t("group.gone") if e.code == ErrorCode.NOT_FOUND else e.message
            )
            return
        self.group = res["group"]
        self.group_id = self.group["id"]
        log_ = self.query_one("#room-log", VerticalScroll)
        await log_.query(RoomMessage).remove()
        self.seqs.clear()
        await self._add_messages(res.get("messages", []))
        await self._render_members()
        self._render_head()

    async def _add_messages(self, msgs: list[dict[str, Any]]) -> None:
        new = [m for m in msgs if m["seq"] not in self.seqs]
        if not new:
            return
        log_ = self.query_one("#room-log", VerticalScroll)
        self.query_one("#room-empty", Static).display = False
        for m in sorted(new, key=lambda m: m["seq"]):
            self.seqs.add(m["seq"])
            await log_.mount(RoomMessage(m, self.names))
        log_.scroll_end(animate=False)

    def _render_head(self) -> None:
        g = self.group
        if g is None:
            return
        members = ", ".join(self.names.get(m["bot_id"], m["bot_id"]) for m in g["members"])
        left = Text()
        left.append(f"# {g['name']}", "bold")
        left.append(f"  {members}", DIM)
        mode = t(f"group.reply_mode.{g['reply_mode']}")
        right = Text(t("group.reply", mode=mode), DIM)
        head = self.query_one("#room-head", Static)
        head.update(two_sided(left, right, max(20, (head.content_region.width or 100))))

    async def _render_members(self) -> None:
        g = self.group
        if g is None:
            return
        box = self.query_one("#room-members", Vertical)
        rows = {r.bot_id: r for r in box.query(MemberRow)}
        ids = [m["bot_id"] for m in g["members"]]
        for bid, row in rows.items():
            if bid not in ids:
                await row.remove()
        for m in g["members"]:
            row = rows.get(m["bot_id"])
            if row is None:
                row = MemberRow(m["bot_id"])
                await box.mount(row)
            row.set(self.names.get(m["bot_id"], m["bot_id"]), m.get("turn") or "idle")

    async def _on_event(self, topic: str, data: dict[str, Any]) -> None:
        if topic == "bot.group.message":
            if data.get("group", {}).get("id") != self.group_id:
                return
            self.group = data["group"]
            await self._add_messages([data["message"]])
            await self._render_members()
            self._render_head()
        elif topic == "chat.event" and self.group is not None:
            ev = data.get("event") or {}
            member = next(
                (m for m in self.group["members"] if m.get("chat_session_id") == ev.get("chat_id")),
                None,
            )
            if member is None:
                return
            if ev.get("kind") == "turn_started":
                member["turn"] = "working"
            elif ev.get("kind") == "turn_finished" and member.get("turn") == "working":
                member["turn"] = "idle"
            else:
                return
            await self._render_members()

    # ---------------------------------------------------------------- actions

    def _hint(self, text: str, error: bool = False) -> None:
        hint = self.query_one("#room-hint", Static)
        hint.update(text)
        hint.set_class(error, "-error")

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "room-input":
            return
        text = event.value.strip()
        if not text:
            return
        try:
            res = await self.ctx.client.call(
                "bot.group.post", {"group_id": self.group_id, "text": text}
            )
        except RpcError as e:
            self._hint(e.message, error=True)
            return
        event.input.value = ""
        self._hint(t("group.keys"))
        await self._add_messages([res["message"]])

    async def action_stop(self) -> None:
        try:
            await self.ctx.client.call("bot.group.stop", {"group_id": self.group_id})
        except RpcError as e:
            self._hint(e.message, error=True)

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "room-stop":
            event.stop()
            await self.action_stop()


# ---------------------------------------------------------------- new room modal


class NewGroupScreen(ModalScreen[dict[str, Any] | None]):
    """Name, member bots, reply mode -> bot.group.create; dismisses with the new group."""

    DEFAULT_CSS = """
    NewGroupScreen { align: center middle; background: $background 60%; }
    NewGroupScreen > Vertical {
        width: 72; max-width: 95%; height: auto; background: $pane-panel; padding: 1 2;
    }
    NewGroupScreen .ng-title { text-style: bold; height: 1; margin-bottom: 1; }
    NewGroupScreen .ng-label { color: $section-label; text-style: bold; height: 1;
        margin-top: 1; }
    NewGroupScreen Input { border: none; background: $pane-bar; height: 1; padding: 0 1; }
    NewGroupScreen Input:focus { border: none; background: $pane-row-focus; }
    NewGroupScreen Select { height: 1; }
    NewGroupScreen SelectCurrent { border: none; background: $pane-bar; height: 1;
        padding: 0 1; }
    NewGroupScreen Select:focus > SelectCurrent { border: none; background: $pane-row-focus; }
    NewGroupScreen .ng-hint { color: $text-muted; height: auto; }
    NewGroupScreen .ng-error { color: $status-failed; height: auto; margin-top: 1; }
    """
    BINDINGS = [Binding("escape", "cancel", show=False)]

    def __init__(self, client: Any, bot_names: list[str]) -> None:
        super().__init__()
        self.client = client
        self.bot_names = bot_names

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(t("group.new"), classes="ng-title")
            yield Static(t("group.new_name"), classes="ng-label")
            yield Input(placeholder=t("group.new_name_placeholder"), id="ng-name")
            yield Static(t("group.new_bots"), classes="ng-label")
            yield Input(placeholder=", ".join(self.bot_names[:3]), id="ng-bots")
            yield Static(
                t("group.new_bots_hint", names=", ".join(self.bot_names) or "-"), classes="ng-hint"
            )
            yield Static(t("group.new_reply_mode"), classes="ng-label")
            yield Select(
                [(t(f"group.reply_mode.{m}"), m) for m in ("mentions", "bot", "all")],
                value="mentions",
                allow_blank=False,
                id="ng-mode",
            )
            yield Static("", classes="ng-error", id="ng-error")
            yield Static(t("group.new_keys"), classes="ng-hint")

    def on_mount(self) -> None:
        self.query_one("#ng-name", Input).focus()

    def collect(self) -> dict[str, Any] | str:
        name = self.query_one("#ng-name", Input).value.strip()
        if not name:
            return t("group.name_required")
        raw = self.query_one("#ng-bots", Input).value
        bots = [b.strip().lstrip("@") for b in raw.replace(" ", ",").split(",") if b.strip()]
        if not bots:
            return t("group.bots_required")
        mode = self.query_one("#ng-mode", Select).value
        return {"name": name, "bots": bots, "reply_mode": mode if isinstance(mode, str) else None}

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        req = self.collect()
        err = self.query_one("#ng-error", Static)
        if isinstance(req, str):
            err.update(req)
            return
        try:
            group = await self.client.call(
                "bot.group.create", {k: v for k, v in req.items() if v is not None}
            )
        except RpcError as e:
            err.update(e.message)
            return
        self.dismiss(group)

    def action_cancel(self) -> None:
        self.dismiss(None)
