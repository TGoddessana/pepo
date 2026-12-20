"""Fake ChatService and BotService for the group room tests (runtime.py Protocols), until lanes
E and F merge. They write the contract tables (chat_sessions, chat_events, bots, bot_chats) the way
the real services must, so the same tests can run against lane E's pepo.chat.fake later.

    chat = FakeChat(daemon); bots = FakeBots(daemon, chat)
    daemon.register_service("chat", chat); daemon.register_service("bots", bots)
    scout = bots.add("scout")
    chat.responder = lambda chat_id, text: "@reviewer over to you"   # or drive chat.finish()
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.models import Bot, BotChat, ChatEvent, ChatSession
from pepo.contracts.rpc import ChatEventPush, ErrorCode, RpcError
from pepo.contracts.runtime import DaemonContext

Responder = Callable[[str, str], "str | list[tuple[str, dict[str, Any]]] | None"]


class FakeChat:
    """ChatService: send() starts a turn (user_message + turn_started); finish() ends it with
    assistant text (and optional tool calls) and runs the on_turn_end callbacks. With `responder`
    set, every turn finishes by itself with what it returns (None: stays working)."""

    def __init__(self, daemon: DaemonContext):
        self.daemon = daemon
        self.callbacks: list[Callable[[str, str], Awaitable[None] | None]] = []
        self.sent: list[tuple[str, str, str | None]] = []
        self.displays: list[dict[str, Any] | None] = []
        self.working: set[str] = set()
        self.interrupted: list[str] = []
        self.responder: Responder | None = None
        self.interrupt_ends_turn = True
        self.fail_send: set[str] = set()
        self._tasks: set[asyncio.Task[Any]] = set()

    # ---------------------------------------------------------------- ChatService

    async def start(
        self,
        *,
        cwd: str,
        agent: str = "claude",
        title: str | None = None,
        model: str | None = None,
        permission_mode: str = "default",
        system_prompt: str | None = None,
        prompt: str | None = None,
        owner: str = "user",
        env: dict[str, str] | None = None,
    ) -> ChatSession:
        cid, at = new_id("chat_session"), now_ms()
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT INTO chat_sessions(id, agent, cwd, title, permission_mode, system_prompt,"
                " owner, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (cid, agent, cwd, title, permission_mode, system_prompt, owner, at, at),
            )
        return ChatSession(id=cid, agent=agent, cwd=cwd, title=title, created_at=at, updated_at=at)

    async def send(
        self,
        chat_id: str,
        text: str,
        author: str | None = None,
        *,
        display: dict[str, Any] | None = None,
    ) -> None:
        if chat_id in self.fail_send:
            raise RpcError(ErrorCode.UNAVAILABLE, "fake: send failed")
        self.sent.append((chat_id, text, author))
        self.displays.append(display)
        data: dict[str, Any] = {"text": text, "author": author}
        if display:
            data.update(display)
        self.append_event(chat_id, "user_message", data)
        self.append_event(chat_id, "turn_started", {})
        self.working.add(chat_id)
        if self.responder is not None:
            reply = self.responder(chat_id, text)
            if reply is not None:
                task = asyncio.get_running_loop().create_task(self.finish(chat_id, reply))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)

    async def interrupt(self, chat_id: str) -> None:
        self.interrupted.append(chat_id)
        if self.interrupt_ends_turn and chat_id in self.working:
            await self.finish(chat_id, None, outcome="cancellation")

    def append_event(self, chat_id: str, kind: str, data: dict[str, Any]) -> ChatEvent:
        with self.daemon.store.tx() as c:
            row = c.execute(
                "SELECT coalesce(max(seq), 0) + 1 AS s FROM chat_events WHERE chat_id=?",
                (chat_id,),
            ).fetchone()
            ev = ChatEvent(chat_id=chat_id, seq=row["s"], kind=kind, data=data, at=now_ms())
            c.execute(
                "INSERT INTO chat_events(chat_id, seq, kind, data, at) VALUES(?,?,?,?,?)",
                (chat_id, ev.seq, kind, json.dumps(data), ev.at),
            )
        self.daemon.publish("chat.event", ChatEventPush(event=ev))
        return ev

    def on_turn_end(self, callback: Callable[[str, str], Awaitable[None] | None]) -> None:
        self.callbacks.append(callback)

    # ---------------------------------------------------------------- test helpers

    async def finish(
        self,
        chat_id: str,
        reply: str | list[tuple[str, dict[str, Any]]] | None,
        outcome: str = "success",
    ) -> None:
        """End the chat's turn: `reply` is the final text, or a list of (kind, data) events."""
        if chat_id not in self.working:
            raise AssertionError(f"fake: {chat_id} has no turn running")
        events = [("assistant_text", {"text": reply})] if isinstance(reply, str) else reply or []
        for kind, data in events:
            self.append_event(chat_id, kind, data)
        self.working.discard(chat_id)
        self.append_event(chat_id, "turn_finished", {"outcome": outcome, "duration_ms": 1})
        for cb in list(self.callbacks):
            r = cb(chat_id, outcome)
            if asyncio.iscoroutine(r):
                await r

    async def idle(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def texts_to(self, chat_id: str) -> list[str]:
        return [t for c, t, _ in self.sent if c == chat_id]


class FakeBots:
    """BotService: rows in `bots` / `bot_chats`; ensure_chat starts a FakeChat session."""

    def __init__(self, daemon: DaemonContext, chat: FakeChat):
        self.daemon = daemon
        self.chat = chat
        self.ensured: list[tuple[str, str, str | None]] = []

    def add(self, name: str, *, paused: bool = False) -> Bot:
        at = now_ms()
        bid = new_id("bot")
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT INTO bots(id, name, folder, paused, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (bid, name, f"{name}-{bid[-4:]}", int(paused), at, at),
            )
        return self.get_bot(bid)

    def set_paused(self, ref: str, paused: bool) -> None:
        bid = self.get_bot(ref).id
        with self.daemon.store.tx() as c:
            c.execute("UPDATE bots SET paused=? WHERE id=?", (int(paused), bid))

    def _bot(self, row: Any) -> Bot:
        return Bot(
            id=row["id"],
            name=row["name"],
            folder=row["folder"],
            paused=bool(row["paused"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # ---------------------------------------------------------------- BotService

    def get_bot(self, ref: str) -> Bot:
        row = self.daemon.store.conn.execute(
            "SELECT * FROM bots WHERE id=? OR name=? COLLATE NOCASE", (ref, ref)
        ).fetchone()
        if row is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"no bot {ref!r}")
        return self._bot(row)

    def list_bots(self) -> list[Bot]:
        rows = self.daemon.store.conn.execute("SELECT * FROM bots ORDER BY created_at").fetchall()
        return [self._bot(r) for r in rows]

    async def ensure_chat(
        self, bot_id: str, *, kind: str = "home", title: str | None = None
    ) -> BotChat:
        bot = self.get_bot(bot_id)
        self.ensured.append((bot_id, kind, title))
        session = await self.chat.start(cwd=f"/bots/{bot.folder}", title=title, owner="bot")
        bc = BotChat(
            id=new_id("bot_chat"),
            bot_id=bot_id,
            chat_session_id=session.id,
            kind=kind,  # type: ignore[arg-type]
            title=title,
            created_at=now_ms(),
        )
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT INTO bot_chats(id, bot_id, chat_session_id, kind, title, created_at) "
                "VALUES(?,?,?,?,?,?)",
                (bc.id, bc.bot_id, bc.chat_session_id, bc.kind, bc.title, bc.created_at),
            )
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
        raise NotImplementedError

    def bot_of_caller(self, caller: str) -> Any | None:
        return None

    def can_ask(self, bot_id: str, asker: str) -> bool:
        return asker == "owner"
