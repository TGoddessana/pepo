"""BOTS in the sidebar (ext.SidebarSection "bots", order 0): one row per bot with a status glyph,
expandable to its Home Chat, its other chats and the workers started from them (indented).

docs/04 section 4 bot screen (left: bot tree) and docs/05 look: bold grey uppercase label with
the count on the right, glyph + color from contracts.status looks, dim meta right-aligned, no
borders. orca's tree: tmp/orca/src/renderer/src/components/sidebar/ bots list (not ported; the
rows follow the docs/04 mockup).

Status per bot, first match wins: needs you (count, from needs_you entries with its bot_id) ·
paused · working (a chat turn running or a worker working) · idle.
Live: bot.changed, bot.activity, chat.event (turn status), agent.status, needs_you.changed.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from rich.text import Text

from pepo.contracts.models import AgentSession, Bot, BotChat, NeedsYouEntry
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import (
    AGENT_LOOKS,
    LOOK_FAILED,
    LOOK_IDLE,
    LOOK_QUESTION,
    LOOK_WORKING,
    AgentListStatus,
    ChatTurnStatus,
    Look,
)
from pepo.tui import ext, glyphs
from pepo.tui.i18n import t
from pepo.tui.plain import plain_text
from pepo.tui.state import agent_look, agent_status, relative_time
from pepo.tui.theme import TOKENS
from pepo.tui.widgets.add_menu import AddItem
from pepo.tui.widgets.bot_face import bot_hue, face_text
from pepo.tui.widgets.sidebar import RowSpec, add_row, section_label

log = logging.getLogger("pepo.tui.bots")
_PENDING: set[asyncio.Task[Any]] = set()  # tasks started by on_select, held until they end

DIM = TOKENS["section-label"]
LOOK_PAUSED = Look("○", "status-idle", "status.paused")
LOOK_BLOCKED = AGENT_LOOKS[AgentListStatus.BLOCKED]

CHAT_LOOKS: dict[str, Look] = {
    ChatTurnStatus.WORKING.value: LOOK_WORKING,
    ChatTurnStatus.WAITING.value: LOOK_QUESTION,
    ChatTurnStatus.BLOCKED.value: LOOK_BLOCKED,
    ChatTurnStatus.FAILED.value: LOOK_FAILED,
}
BUSY = {ChatTurnStatus.WORKING.value, ChatTurnStatus.WAITING.value, ChatTurnStatus.BLOCKED.value}
WORKER_BUSY = {AgentListStatus.WORKING, AgentListStatus.MONITORING}
KINDS = {"bot", "bot-chat", "bot-worker", "bots-header", "bot-new", "bot-new-chat"}
CHAT_INDENT = 4  # chats start under their bot's name

_TURN_STATUS = {"turn_started": ChatTurnStatus.WORKING.value, "turn_finished": "idle"}


async def _call(client: Any, method: str, params: dict[str, Any], default: Any) -> Any:
    """A call that tolerates a daemon without that lane (METHOD_NOT_FOUND)."""
    try:
        return await client.call(method, params)
    except RpcError as e:
        if e.code == ErrorCode.METHOD_NOT_FOUND:
            return default
        raise


def _active_app() -> Any:
    try:
        from textual._context import active_app

        return active_app.get()
    except Exception:
        return None


@dataclass
class BotsSection:
    key: str = "bots"
    order: int = 0
    kinds: set[str] = field(default_factory=lambda: set(KINDS))

    bots: dict[str, Bot] = field(default_factory=dict)
    chats: dict[str, list[BotChat]] = field(default_factory=dict)  # bot id -> open chats
    chat_status: dict[str, str] = field(default_factory=dict)  # chat session id -> status
    activity: dict[str, str] = field(default_factory=dict)  # bot id -> latest activity text
    activity_at: dict[str, int] = field(default_factory=dict)
    agents: dict[str, AgentSession] = field(default_factory=dict)
    needs: list[NeedsYouEntry] = field(default_factory=list)
    needs_fallback: dict[str, int] = field(default_factory=dict)  # bot.get counts
    expanded: set[str] = field(default_factory=set)
    # bot id -> the chat "+ New chat" made last: opened again while it is still empty
    fresh: dict[str, str] = field(default_factory=dict)
    loaded: bool = False
    client: Any = None

    # ------------------------------------------------------------------ loading

    async def load(self, client: Any) -> None:
        self.client = client
        res = await _call(client, "bot.list", {}, {"bots": []})
        bots = [Bot.model_validate(b) for b in res.get("bots", [])]
        self.bots = {b.id: b for b in bots}
        details = await asyncio.gather(
            *(_call(client, "bot.get", {"bot": b.id}, None) for b in bots),
            return_exceptions=True,
        )
        for b, d in zip(bots, details, strict=True):
            if not isinstance(d, dict):
                continue
            self.chats[b.id] = [
                c
                for c in (BotChat.model_validate(x) for x in d.get("chats", []))
                if not c.closed_at
            ]
            self.chat_status.update(d.get("chat_status") or {})
            self.needs_fallback[b.id] = int(d.get("needs_you") or 0)
        agents = await _call(client, "agent.list", {}, {"agents": []})
        self.agents = {
            a.id: a
            for a in (AgentSession.model_validate(plain_text(x)) for x in agents.get("agents", []))
        }
        needs = await _call(client, "needs_you.list", {}, None)
        if needs is not None:
            self.needs = [
                NeedsYouEntry.model_validate(plain_text(e)) for e in needs.get("entries", [])
            ]
            self.needs_fallback.clear()
        self.loaded = True

    # ------------------------------------------------------------------ events

    def _chat_of_session(self, chat_session_id: str) -> BotChat | None:
        for chats in self.chats.values():
            for c in chats:
                if c.chat_session_id == chat_session_id:
                    return c
        return None

    def _bot_chat(self, bot_chat_id: str) -> BotChat | None:
        for chats in self.chats.values():
            for c in chats:
                if c.id == bot_chat_id:
                    return c
        return None

    def apply_event(self, topic: str, data: dict[str, Any]) -> bool:
        if topic == "bot.changed":
            bot = Bot.model_validate(data["bot"])
            if data.get("removed"):
                self.bots.pop(bot.id, None)
                self.chats.pop(bot.id, None)
                self.expanded.discard(bot.id)
                return True
            self.bots[bot.id] = bot
            # BotChangedEvent.chats: the bot's open chats (an older daemon may leave it out)
            if "chats" in data:
                self.chats[bot.id] = [BotChat.model_validate(c) for c in data["chats"]]
            return True
        if topic == "bot.activity":
            bot_id = data.get("bot_id")
            if bot_id not in self.bots:
                return False
            bc = self._bot_chat(data.get("bot_chat_id") or "")
            status = data.get("status")
            if bc is not None and status and status != "paused":
                self.chat_status[bc.chat_session_id] = status
            if data.get("text"):
                self.activity[bot_id] = data["text"]
            return True
        if topic == "chat.event":
            ev = data.get("event") or {}
            cs = ev.get("chat_id", "")
            if self._chat_of_session(cs) is None:
                return False
            status = data.get("chat_status")
            if status is None and ev.get("kind") == "status":
                status = (ev.get("data") or {}).get("status")
            if status is None:
                status = _TURN_STATUS.get(ev.get("kind", ""))
            if status is None or self.chat_status.get(cs) == status:
                return False
            self.chat_status[cs] = status
            return True
        if topic == "agent.status":
            agent = AgentSession.model_validate(plain_text(data["agent"]))
            self.agents[agent.id] = agent
            return self._worker_bot(agent) is not None
        if topic == "needs_you.changed":
            before = self.needs_counts()
            self.needs = [
                NeedsYouEntry.model_validate(plain_text(e)) for e in data.get("entries", [])
            ]
            self.needs_fallback.clear()
            return self.needs_counts() != before
        return False

    # ------------------------------------------------------------------ derived

    def needs_counts(self) -> dict[str, int]:
        out = dict(self.needs_fallback)
        for e in self.needs:
            if e.bot_id:
                out[e.bot_id] = out.get(e.bot_id, 0) + 1
        return out

    def _workers_of(self, chat: BotChat) -> list[AgentSession]:
        """Live agent sessions nested under this chat: parent_session_id is the chat session, or
        an agent session whose chat_session_id is the chat session."""
        parents = {chat.chat_session_id}
        parents |= {a.id for a in self.agents.values() if a.chat_session_id == chat.chat_session_id}
        out = [
            a for a in self.agents.values() if a.parent_session_id in parents and a.ended_at is None
        ]
        return sorted(out, key=lambda a: a.created_at)

    def _worker_bot(self, agent: AgentSession) -> str | None:
        for bot_id, chats in self.chats.items():
            for c in chats:
                if agent in self._workers_of(c) or agent.parent_session_id == c.chat_session_id:
                    return bot_id
        return None

    def bot_look(self, bot: Bot) -> tuple[Look, int]:
        needs = self.needs_counts().get(bot.id, 0)
        if needs:
            return LOOK_QUESTION, needs
        if bot.paused:
            return LOOK_PAUSED, 0
        for c in self.chats.get(bot.id, []):
            if self.chat_status.get(c.chat_session_id) in BUSY:
                return LOOK_WORKING, 0
            if any(agent_status(a) in WORKER_BUSY for a in self._workers_of(c)):
                return LOOK_WORKING, 0
        return LOOK_IDLE, 0

    def sorted_bots(self) -> list[Bot]:
        return sorted(self.bots.values(), key=lambda b: (b.created_at, b.name.lower()))

    def _ordered_chats(self, bot: Bot) -> list[BotChat]:
        chats = self.chats.get(bot.id, [])
        home = [c for c in chats if c.id == bot.home_chat_id or c.kind == "home"][:1]
        rest = sorted((c for c in chats if c not in home), key=lambda c: c.created_at)
        return home + rest

    # ------------------------------------------------------------------ rows

    def rows(self, now_ms: int) -> list[RowSpec]:
        bots = self.sorted_bots()
        rows = [
            RowSpec(
                "sec:bots",
                "bots-header",
                lines=[(section_label(glyphs.ICON_BOTS, t("sidebar.bots"), len(bots)), Text(""))],
                add=True,
            )
        ]
        if not bots:
            rows.append(add_row("new:bot", "bot-new", t("bots.palette.new_bot")))
        for bot in bots:
            rows.append(self._bot_row(bot, now_ms))
            if bot.id not in self.expanded:
                continue
            for c in self._ordered_chats(bot):
                rows.append(self._chat_row(bot, c))
                for a in self._workers_of(c):
                    rows.append(self._worker_row(a, now_ms))
            rows.append(
                add_row(
                    f"new-chat:{bot.id}",
                    "bot-new-chat",
                    t("bots.new_chat"),
                    ref=bot.id,
                    indent=CHAT_INDENT + 2,
                )
            )
        return rows

    def bot_state(self, bot: Bot) -> tuple[str, int]:
        """The face / state word of a bot: needs_you | paused | working | resting, and its count."""
        look, needs = self.bot_look(bot)
        if needs:
            return "needs_you", needs
        if bot.paused:
            return "paused", 0
        return ("working" if look is LOOK_WORKING else "resting"), 0

    def _bot_row(self, bot: Bot, now_ms: int) -> RowSpec:
        look, _ = self.bot_look(bot)
        state, needs = self.bot_state(bot)
        left = Text()
        face = face_text(bot.name, state)  # "(^_^)" in the bot's colors
        if state == "resting":
            face.style = bot_hue(bot.name)  # not dimmed: the word on the right says it rests
        left.append_text(face)
        left.append(f" {bot.name}", TOKENS["speaker-you"])
        word = t(f"bots_ui.state_short.{state}")
        if needs > 1:
            word = f"{needs} {word}"
        color = {
            "needs_you": TOKENS["status-needs"],
            "working": TOKENS["status-working"],
            "paused": TOKENS["status-idle"],
            "resting": DIM,
        }[state]
        right = Text(word, color)
        lines = [(left, right)]
        text = self.activity.get(bot.id)
        if look is LOOK_WORKING and text:
            lines.append((Text(" " * 6 + glyphs.clip(text.splitlines()[0], 60), DIM), Text("")))
        is_open = bot.id in self.expanded
        # folded, the bot's row stands for all its chats; open, the chat's own row is marked
        chats = () if is_open else tuple(_group(c) for c in self.chats.get(bot.id, []))
        return RowSpec(
            f"bot:{bot.id}", "bot", ref=bot.id, lines=lines, fold=not is_open, opens=chats
        )

    def _chat_row(self, bot: Bot, c: BotChat) -> RowSpec:
        status = self.chat_status.get(c.chat_session_id, "idle")
        look = CHAT_LOOKS.get(status, LOOK_IDLE)
        is_home = c.id == bot.home_chat_id or c.kind == "home"
        title = t("bots.home_chat") if is_home else (c.title or t("bots.chat_untitled"))
        if title.startswith("group:"):  # a group room member chat (lane H names it group:<room>)
            title = t("bots.group_chat", room=title.removeprefix("group:"))
        left = Text("  ")
        left.append(look.glyph, TOKENS[look.color])
        left.append(" " + title)
        right = Text(t(look.word), DIM) if status in BUSY else Text("")
        return RowSpec(
            f"bc:{c.id}",
            "bot-chat",
            ref=c.id,
            lines=[(left, right)],
            indent=CHAT_INDENT,
            opens=(_group(c),),
        )

    def _worker_row(self, a: AgentSession, now_ms: int) -> RowSpec:
        look = agent_look(a)
        st = agent_status(a)
        word = t(look.word)
        if st in WORKER_BUSY and a.last_text:
            word = a.last_text
        left = Text("    ")
        left.append(f"{glyphs.g(glyphs.NEXT)} ", DIM)
        left.append(look.glyph, TOKENS[look.color])
        left.append(f" {a.agent}")
        left.append(f" · {word}", DIM)
        right = Text(relative_time(a.state_at or a.created_at, now_ms), DIM)
        return RowSpec(
            f"bw:{a.id}", "bot-worker", ref=a.id, lines=[(left, right)], indent=CHAT_INDENT
        )

    # ------------------------------------------------------------------ selection

    def toggle(self, kind: str, ref: str) -> None:
        if kind == "bot":
            self.expanded ^= {ref}

    def add_items(self, app: Any) -> list[AddItem]:
        return [AddItem("bot", t("bots.palette.new_bot"), "n", _open_new_bot)]

    def open_view_for(self, bot: Bot, chat: BotChat) -> ext.OpenView:
        title = bot.name
        if chat.id != bot.home_chat_id and chat.kind != "home":
            title = f"{bot.name} · {chat.title or t('bots.chat_untitled')}"
        return ext.OpenView("bot-chat", chat.chat_session_id, title=title)

    def on_select(self, kind: str, ref: str) -> ext.OpenView | None:
        if kind == "bot":
            bot = self.bots.get(ref)
            if bot is None:
                return None
            self.expanded.add(ref)  # only the fold mark (or Space) folds it again
            home = next((c for c in self.chats.get(ref, []) if c.id == bot.home_chat_id), None)
            if home is not None:
                return self.open_view_for(bot, home)
            self._later(self._open_home(bot))  # no Home Chat yet: the daemon makes it
            return None
        if kind == "bot-chat":
            for bot_id, chats in self.chats.items():
                for c in chats:
                    if c.id == ref and bot_id in self.bots:
                        return self.open_view_for(self.bots[bot_id], c)
            return None
        if kind == "bot-new":
            app = _active_app()
            if app is not None:
                _open_new_bot(app)
            return None
        if kind == "bot-new-chat" and ref in self.bots:
            self._later(self._new_chat(self.bots[ref]))
            return None
        if kind == "bot-worker":
            app = _active_app()
            if app is not None and hasattr(app, "open_agent"):
                self._later(app.open_agent(ref))
        return None

    def _later(self, coro: Any) -> None:
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            coro.close()
            return
        # The loop keeps only a weak reference to a task: hold it until it ends, or it can be
        # garbage collected mid-flight (asyncio.create_task docs).
        _PENDING.add(task)
        task.add_done_callback(_PENDING.discard)
        task.add_done_callback(_log_failure)

    async def _new_chat(self, bot: Bot) -> None:
        """A new chat with the bot, next to its Home Chat. It has no name until its first turn
        ends (the daemon names it after the first message); until then the same one is opened."""
        if self.client is None:
            return
        chat = self._bot_chat(self.fresh.get(bot.id, ""))
        if chat is None or chat.title:
            params = {"bot": bot.id, "kind": "chat"}
            try:
                res = await self.client.call("bot.chat.open", params)
            except RpcError as e:
                app = _active_app()
                if app is not None:
                    app.notify(e.message, severity="error")
                return
            chat = BotChat.model_validate(res["bot_chat"])
            self.fresh[bot.id] = chat.id
            if self._bot_chat(chat.id) is None:  # bot.changed may have brought it already
                self.chats.setdefault(bot.id, []).append(chat)
        app = _active_app()
        if app is not None and hasattr(app, "open_view"):
            await app.open_view(self.open_view_for(bot, chat))

    async def _open_home(self, bot: Bot) -> None:
        if self.client is None:
            return
        res = await self.client.call("bot.chat.open", {"bot": bot.id})
        bc = BotChat.model_validate(res["bot_chat"])
        chats = self.chats.setdefault(bot.id, [])
        if all(c.id != bc.id for c in chats):
            chats.insert(0, bc)
        self.bots[bot.id] = bot.model_copy(update={"home_chat_id": bc.id})
        app = _active_app()
        if app is not None and hasattr(app, "open_view"):
            await app.open_view(self.open_view_for(self.bots[bot.id], bc))


def _group(chat: BotChat) -> str:
    """The layout group a chat opens in."""
    return ext.OpenView("bot-chat", chat.chat_session_id).group_id


def _open_new_bot(app: Any) -> None:
    from pepo.tui.plugins.bots import open_new_bot

    open_new_bot(app)


def _log_failure(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.error("bots sidebar action failed", exc_info=task.exception())
