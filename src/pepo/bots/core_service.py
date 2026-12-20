"""service('bots'): runtime.BotService. Bot records (controller.py), their chats and who may ask.

A bot chat is a structured chat session (ChatService, lane E) that runs in the bot's home folder
with the preamble as its system prompt and PEPO_CALLER=bot-chat:<bot_chat_id> plus a fresh
PEPO_CALLER_TOKEN, so `pepo bot ...` run from that chat acts as the bot (lane A checks the token
through bot_chats -> chat_sessions.caller_token).

Chat semantics follow orca's bot-chat-session.ts:
- one Home Chat per bot, created on first use under a per-bot lock, so two first messages cannot
  each create one (orca: tmp/orca/src/main/bots/bot-chat-session.ts:101-104,134-137);
- a message for a chat whose turn is running waits and goes as the next turn
  (orca: tmp/orca/src/main/bots/bot-chat-session.ts:190-205 "Queues behind a running turn");
- paused bots take no turns (orca: tmp/orca/src/main/bots/bot-request-policy.ts:122-127).

ChatService.send (lane E) returns once the message is stored and its turn scheduled, before the
turn starts, so _send marks the chat running first and only on_turn_end clears it; the bot's own
queue, not the chat's, holds the next message (tests/bots/test_real_chat.py).
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections import deque
from typing import Any

from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.models import Bot, BotChat
from pepo.contracts.paths import ENV_CALLER, ENV_CALLER_TOKEN
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, DaemonContext
from pepo.contracts.status import ChatTurnStatus, TurnOutcome

from . import home, policy
from .controller import BotController
from .preamble import first_run_message, read_bot_preamble

log = logging.getLogger("pepo.bots")

BUSY = frozenset(
    {ChatTurnStatus.WORKING.value, ChatTurnStatus.WAITING.value, ChatTurnStatus.BLOCKED.value}
)
HOME_TITLE = "Home Chat"

_OUTCOME_STATUS = {
    TurnOutcome.SUCCESS.value: ChatTurnStatus.DONE.value,
    TurnOutcome.FAILURE.value: ChatTurnStatus.FAILED.value,
    TurnOutcome.CANCELLATION.value: ChatTurnStatus.INTERRUPTED.value,
    TurnOutcome.INTERRUPTION.value: ChatTurnStatus.INTERRUPTED.value,
}


def _attr(obj: Any, name: str) -> Any:
    return obj[name] if isinstance(obj, dict) else getattr(obj, name)


def paused_refusal(bot: Bot) -> RpcError:
    """# orca: tmp/orca/src/main/bots/bot-request-policy.ts:122-127"""
    return RpcError(
        ErrorCode.REFUSED,
        f"{bot.name} is paused, so do the work yourself or tell the asker to try again once its "
        "owner unpauses it.",
        {"code": "bot_paused", "bot": bot.id},
    )


class BotCoreService:
    """Implements pepo.contracts.runtime.BotService (plus a few extras the bot.* handlers use)."""

    def __init__(self, daemon: DaemonContext):
        self.daemon = daemon
        self.ctl = BotController(daemon)
        self._bot_locks: dict[str, asyncio.Lock] = {}
        self._queues: dict[
            str, deque[tuple[str, str | None, dict[str, Any] | None]]
        ] = {}  # chat session -> waiting
        self._kicked: set[str] = set()  # bots greeted since the daemon started
        self._running: set[str] = set()  # chat sessions with a turn pepo started and not ended
        self._hooked: Any = None  # the ChatService our on_turn_end callback is registered with

    # ------------------------------------------------------------------ chat service

    def chat_service(self) -> Any:
        if not self.daemon.has_service("chat"):
            raise RpcError(ErrorCode.UNAVAILABLE, "chat service not running")
        svc = self.daemon.service("chat")
        if self._hooked is not svc:
            svc.on_turn_end(self._on_turn_end)
            self._hooked = svc
        return svc

    def _lock(self, bot_id: str) -> asyncio.Lock:
        return self._bot_locks.setdefault(bot_id, asyncio.Lock())

    # ------------------------------------------------------------------ BotService

    def get_bot(self, ref: str) -> Bot:
        return self.ctl.get(ref)

    def list_bots(self) -> list[Bot]:
        return self.ctl.list()

    async def ensure_chat(
        self, bot_id: str, *, kind: str = "home", title: str | None = None
    ) -> BotChat:
        """The Home Chat (created on first use), or a new chat of another kind."""
        bot = self.ctl.get(bot_id)
        async with self._lock(bot.id):
            bot = self.ctl.get(bot.id)
            if kind == "home" and bot.home_chat_id:
                bc = self.ctl.bot_chat(bot.home_chat_id)
                if bc is not None and bc.closed_at is None:
                    return bc
            return await self._start_chat(bot, kind, title)

    async def kickoff(self, ref: str) -> BotChat:
        """The Home Chat of a bot the owner just made. While it has no message, the bot gets its
        first-run rules and greets the owner with one question (orca: bots-kickoff.ts,
        bot-preamble.ts FIRST_RUN_RULES). The chat shows the greeting only."""
        bot = self.ctl.get(ref)
        bc = await self.ensure_chat(bot.id)
        async with self._lock(bot.id):
            if bot.paused or bot.id in self._kicked or self.ctl.has_messages(bc.chat_session_id):
                return bc
            self._kicked.add(bot.id)
        display = {"display_text": "", "source": {"kind": "setup"}}
        await self._deliver(bot, bc, first_run_message(), "pepo", display)
        return bc

    async def start_run_chat(
        self, bot_id: str, *, kind: str, title: str | None, tool_policy: str
    ) -> BotChat:
        """v2.3 (lane N): a new bot chat for a background run (kind "look" or "tidy") whose chat
        session runs under `tool_policy` (models.ToolPolicy). The caller closes it after its turn."""
        bot = self.ctl.get(bot_id)
        async with self._lock(bot.id):
            return await self._start_chat(bot, kind, title, tool_policy=tool_policy)

    async def _start_chat(
        self, bot: Bot, kind: str, title: str | None, *, tool_policy: str = "default"
    ) -> BotChat:
        svc = self.chat_service()
        folder = self.ctl.folder_path(bot)
        folder.mkdir(parents=True, exist_ok=True)
        try:
            home.write_bot_home(folder, bot)  # repairs generated files a user removed
        except home.BotFolderNotOwned:
            raise RpcError(
                ErrorCode.REFUSED, "bot_folder_not_owned", {"folder": str(folder)}
            ) from None
        preamble = read_bot_preamble(folder, name=bot.name, agent=bot.agent)
        bc_id = new_id("bot_chat")
        title = title or (HOME_TITLE if kind == "home" else None)
        chat = await svc.start(
            cwd=str(folder),
            agent=bot.agent,
            title=title,
            model=bot.model,
            permission_mode=bot.permission_mode,
            system_prompt=preamble,
            owner="bot",
            env={ENV_CALLER: f"bot-chat:{bc_id}", ENV_CALLER_TOKEN: secrets.token_urlsafe(24)},
            **({"tool_policy": tool_policy} if tool_policy != "default" else {}),
        )
        bc = BotChat(
            id=bc_id,
            bot_id=bot.id,
            chat_session_id=_attr(chat, "id"),
            kind=kind,  # type: ignore[arg-type]
            title=title,
            created_at=now_ms(),
        )
        self.ctl.insert_bot_chat(bc)
        if kind == "home":
            self.ctl.set_home_chat(bot.id, bc.id)  # publishes bot.changed with the chat
        else:
            self.ctl.publish_changed(self.ctl.get(bot.id))
        return bc

    async def wake(
        self,
        bot_id: str,
        text: str,
        *,
        bot_chat_id: str | None = None,
        author: str = "pepo",
        display: dict[str, Any] | None = None,
    ) -> None:
        bot = self.ctl.get(bot_id)
        if bot.paused:
            raise paused_refusal(bot)
        if bot_chat_id:
            bc = self.ctl.bot_chat(bot_chat_id)
            if bc is None or bc.bot_id != bot.id:
                raise RpcError(ErrorCode.NOT_FOUND, f"no chat {bot_chat_id} for {bot.name}")
            if bc.closed_at is not None:
                raise RpcError(ErrorCode.REFUSED, "that chat is closed", {"code": "chat_closed"})
        else:
            bc = await self.ensure_chat(bot.id)
        await self._deliver(bot, bc, text, author, display)

    def bot_of_caller(self, caller: str) -> tuple[Bot, BotChat] | None:
        """For "bot-chat:<bot_chat_id>" (and "chat:<chat_session_id>" of a bot chat)."""
        kind, _, ref = caller.partition(":")
        if not ref:
            return None
        if kind == "bot-chat":
            bc = self.ctl.bot_chat(ref)
        elif kind == "chat":
            bc = self.ctl.bot_chat_of_session(ref)
        else:
            return None
        if bc is None:
            return None
        bot = self.ctl.find(bc.bot_id)
        return (bot, bc) if bot else None

    def can_ask(self, bot_id: str, asker: str) -> bool:
        bot = self.ctl.find(bot_id)
        return bot is not None and policy.can_ask(bot, asker)

    # ------------------------------------------------------------------ extras

    def request_refusal(
        self,
        target_ref: str,
        *,
        sender: str,
        type: str | None,
        to_other_chat: bool = False,
        from_worker: bool = False,
    ) -> policy.Refusal | None:
        """Whether `sender` (a caller string) may mail bot `target_ref` (for lane I's
        `orchestration send --to bot:<name>`); runtime.BotService.request_refusal."""
        target = self.ctl.find(target_ref)
        if target is None:
            return policy.bot_not_found(policy.strip_bot_address(target_ref), self.ctl.list())
        found = self.bot_of_caller(sender)
        sender_bot_id = found[0].id if found else None
        return policy.request_refusal(
            target,
            sender_bot_id=sender_bot_id,
            type=type,
            to_other_chat=to_other_chat,
            from_worker=from_worker,
        )

    def acting_bot(self, cc: CallContext) -> Bot | None:
        """None for the owner; the bot for a bot chat; REFUSED for anyone else (workers, plain
        chats, terminals): bot writes come from the owner or the bot itself."""
        if cc.is_owner:
            return None
        found = self.bot_of_caller(cc.caller)
        if found is None:
            raise RpcError(
                ErrorCode.REFUSED,
                "only the owner or a bot's own chat can do that",
                {"code": "not_owner", "caller": cc.caller},
            )
        return found[0]

    async def send_to_chat(self, bot_chat_id: str, text: str, author: str | None) -> None:
        bc = self.ctl.bot_chat(bot_chat_id)
        if bc is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"no bot chat {bot_chat_id}")
        await self.wake(bc.bot_id, text, bot_chat_id=bc.id, author=author or "owner")

    async def reply(self, caller: str, text: str, files: list[str]) -> tuple[BotChat, str | None]:
        """`pepo bot reply` from a bot chat: a note in that chat, as the bot, and (v2.3) a post to
        the thread or DM the chat's current turn came from (service "connectors", lane K).
        Returns the chat and the place label it was posted to, if any."""
        found = self.bot_of_caller(caller)
        if found is None:
            raise RpcError(
                ErrorCode.REFUSED,
                "pepo bot reply runs from a bot's chat; there is nowhere to reply from here",
                {"code": "not_a_bot_chat", "caller": caller},
            )
        bot, bc = found
        if bc.closed_at is not None:
            raise RpcError(ErrorCode.REFUSED, "that chat is closed", {"code": "chat_closed"})
        if not text.strip() and not files:
            raise RpcError(ErrorCode.INVALID_PARAMS, "Missing --text")
        data: dict[str, Any] = {"text": text, "via": "bot.reply"}
        if files:
            data["files"] = list(files)
        self.chat_service().append_event(bc.chat_session_id, "assistant_text", data)
        self._activity(bot, bc, self.status_of(bc.chat_session_id), text)
        posted_to: str | None = None
        if self.daemon.has_service("connectors"):
            hub = self.daemon.service("connectors")
            place = await hub.reply_from_chat(bc.id, text, list(files))
            if place is not None:
                from pepo.connectors.prompt import place_label

                posted_to = place_label(place)
        return bc, posted_to

    async def set_paused(self, ref: str, paused: bool) -> Bot:
        bot = await self.ctl.set_paused(ref, paused)
        if paused:
            self._activity(bot, None, "paused")
        else:
            for bc in self.ctl.chats(bot.id, include_closed=False):
                self._activity(bot, bc, self.status_of(bc.chat_session_id))
                await self._drain(bot, bc)
        return bot

    async def delete(self, ref: str, *, delete_folder: bool = False) -> Bot:
        bot = self.ctl.get(ref)
        chats = self.ctl.chats(bot.id)
        for bc in chats:
            self._queues.pop(bc.chat_session_id, None)
            if bc.chat_session_id in self._running and self.daemon.has_service("chat"):
                try:
                    await self.daemon.service("chat").interrupt(bc.chat_session_id)
                except Exception:
                    log.exception("interrupting %s on delete", bc.chat_session_id)
            self._running.discard(bc.chat_session_id)
        return await self.ctl.delete(bot.id, delete_folder=delete_folder)

    def queued(self, chat_session_id: str) -> list[str]:
        return [q[0] for q in self._queues.get(chat_session_id, ())]

    # ------------------------------------------------------------------ turns

    def status_of(self, chat_session_id: str) -> str:
        if chat_session_id in self._running:
            return ChatTurnStatus.WORKING.value
        return self.ctl.chat_status(chat_session_id) or ChatTurnStatus.IDLE.value

    def _busy(self, chat_session_id: str) -> bool:
        if chat_session_id in self._running:
            return True
        return self.ctl.chat_status(chat_session_id) in BUSY

    def _activity(self, bot: Bot, bc: BotChat | None, status: str, text: str | None = None) -> None:
        self.daemon.publish(
            "bot.activity",
            {
                "bot_id": bot.id,
                "bot_chat_id": bc.id if bc else None,
                "status": status,
                "text": text,
            },
        )

    async def _deliver(
        self,
        bot: Bot,
        bc: BotChat,
        text: str,
        author: str | None,
        display: dict[str, Any] | None = None,
    ) -> None:
        """Queue, then send the oldest waiting message unless a turn is running. The display
        (v2.6) stays with its message while it waits."""
        self._queues.setdefault(bc.chat_session_id, deque()).append((text, author, display))
        await self._drain(bot, bc)

    async def _send(
        self,
        bot: Bot,
        bc: BotChat,
        text: str,
        author: str | None,
        display: dict[str, Any] | None = None,
    ) -> None:
        svc = self.chat_service()
        cs = bc.chat_session_id
        self._running.add(cs)
        self._activity(bot, bc, ChatTurnStatus.WORKING.value)
        try:
            if display:
                await svc.send(cs, text, author, display=display)
            else:
                await svc.send(cs, text, author)
        except BaseException:
            self._running.discard(cs)
            raise

    async def _drain(self, bot: Bot, bc: BotChat) -> None:
        cs = bc.chat_session_id
        q = self._queues.get(cs)
        if not q or bot.paused or self._busy(cs):
            return
        text, author, display = q.popleft()
        if not q:
            self._queues.pop(cs, None)
        await self._send(bot, bc, text, author, display)

    async def _on_turn_end(self, chat_id: str, outcome: str) -> None:
        bc = self.ctl.bot_chat_of_session(chat_id)
        if bc is None:
            return
        self._running.discard(chat_id)
        bot = self.ctl.find(bc.bot_id)
        if bot is None:
            self._queues.pop(chat_id, None)
            return
        if self.ctl.name_chat_after_first_message(bc) is not None:
            self.ctl.publish_changed(bot)
        status = _OUTCOME_STATUS.get(str(outcome), ChatTurnStatus.IDLE.value)
        self._activity(bot, bc, "paused" if bot.paused else status)
        q = self._queues.get(chat_id)
        if q and not bot.paused:
            text, author, display = q.popleft()
            if not q:
                self._queues.pop(chat_id, None)
            try:
                await self._send(bot, bc, text, author, display)
            except Exception:
                log.exception("sending a queued message to %s", chat_id)
