"""Shared helpers for the lane G item tests (no tests here): bot rows, a fake BotService
(runtime.BotService) and a fake MailService, until lanes F and I merge."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pepo.contracts.ids import now_ms
from pepo.contracts.models import Bot, BotChat, Message
from pepo.contracts.rpc import ErrorCode, RpcError


def add_bot(conn: Any, name: str, *, token: str | None = None, stale_days: int | None = 5) -> Bot:
    """A bots row with a Home Chat (chat_sessions + bot_chats rows). Returns the Bot."""
    now = now_ms()
    bot_id, chat_id, session = f"bot-{name}", f"bc-{name}-home", f"cs-{name}-home"
    conn.execute(
        "INSERT INTO bots(id, name, folder, stale_days, home_chat_id, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (bot_id, name, name, stale_days, chat_id, now, now),
    )
    add_chat(conn, bot_id, chat_id, session, kind="home", token=token)
    return Bot(
        id=bot_id,
        name=name,
        folder=name,
        stale_days=stale_days,
        home_chat_id=chat_id,
        created_at=now,
        updated_at=now,
    )


def add_chat(
    conn: Any, bot_id: str, chat_id: str, session: str, kind: str = "chat", token: str | None = None
) -> BotChat:
    now = now_ms()
    conn.execute(
        "INSERT INTO chat_sessions(id, cwd, owner, caller_token, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?)",
        (session, "/tmp", "bot", token, now, now),
    )
    conn.execute(
        "INSERT INTO bot_chats(id, bot_id, chat_session_id, kind, created_at) VALUES(?,?,?,?,?)",
        (chat_id, bot_id, session, kind, now),
    )
    return BotChat(id=chat_id, bot_id=bot_id, chat_session_id=session, kind=kind, created_at=now)  # type: ignore[arg-type]


@dataclass
class FakeBots:
    """runtime.BotService over the rows add_bot wrote."""

    bots: dict[str, Bot] = field(default_factory=dict)
    chats: dict[str, BotChat] = field(default_factory=dict)
    woke: list[dict[str, Any]] = field(default_factory=list)
    fail_wake: bool = False

    def add(self, bot: Bot, *chats: BotChat) -> None:
        self.bots[bot.id] = bot
        for c in chats:
            self.chats[c.id] = c

    def get_bot(self, ref: str) -> Bot:
        for b in self.bots.values():
            if ref in (b.id, b.name):
                return b
        raise RpcError(ErrorCode.NOT_FOUND, f"no bot {ref}")

    def list_bots(self) -> list[Bot]:
        return list(self.bots.values())

    async def ensure_chat(self, bot_id: str, *, kind: str = "home", title: str | None = None):
        return self.chats[self.bots[bot_id].home_chat_id or ""]

    async def wake(
        self,
        bot_id: str,
        text: str,
        *,
        bot_chat_id: str | None = None,
        author: str = "pepo",
        display: dict[str, Any] | None = None,
    ) -> None:
        if self.fail_wake:
            raise RpcError(ErrorCode.REFUSED, "paused")
        self.woke.append({"bot_id": bot_id, "text": text, "bot_chat_id": bot_chat_id})

    def bot_of_caller(self, caller: str):
        kind, _, ref = caller.partition(":")
        chat = self.chats.get(ref) if kind == "bot-chat" else None
        return (self.bots[chat.bot_id], chat) if chat else None

    def can_ask(self, bot_id: str, asker: str) -> bool:
        return asker == "owner"


@dataclass
class FakeMail:
    """runtime.MailService: records what lane I would deliver."""

    sent: list[dict[str, Any]] = field(default_factory=list)

    async def send(self, **kw: Any) -> Message:
        self.sent.append(kw)
        return Message(
            id=f"m{len(self.sent)}",
            seq=len(self.sent),
            from_handle=kw["frm"],
            to_handle=kw["to"],
            subject=kw["subject"],
            body=kw.get("body", ""),
            created_at=now_ms(),
        )
