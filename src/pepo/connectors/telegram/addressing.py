"""Who a Telegram message speaks to, and how a conversation maps to a pepo Place.

Ported from tmp/orca/src/main/telegram/telegram-addressing.ts (MIT, see THIRD_PARTY_NOTICES.md).

Conversation targets (tmp/orca/src/main/telegram/telegram-addressing.ts:18-24):
  dm     a private chat (Home Chat in pepo)
  topic  a forum topic (supergroup with topics, or a private chat topic): message_thread_id
  chain  a reply chain in a group: the root message id
In a Place the target is spelled in `thread`: "topic:<id>" or "chain:<root id>" (None for a plain
DM), so `post` knows whether to send message_thread_id or reply to the chain root.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

from pepo.contracts.connectors import Place

from .api_types import as_dict

TargetKind = Literal["dm", "topic", "chain"]


@dataclass(frozen=True)
class Target:
    chat_id: int
    kind: TargetKind
    thread_id: int | None = None  # topic
    root_message_id: int | None = None  # chain

    @property
    def thread(self) -> str | None:
        if self.kind == "topic" and self.thread_id is not None:
            return f"topic:{self.thread_id}"
        if self.kind == "chain" and self.root_message_id is not None:
            return f"chain:{self.root_message_id}"
        return None

    def external_id(self, telegram_bot_id: str) -> str:
        """tmp/orca/src/main/telegram/telegram-addressing.ts:68-73"""
        base = f"telegram:{telegram_bot_id}:{self.chat_id}:{self.kind}"
        if self.kind == "dm":
            return base
        ref = self.thread_id if self.kind == "topic" else self.root_message_id
        return f"{base}:{ref or 0}"


def target_of_place(place: Place) -> Target:
    """The Telegram target a Place names. Raises ValueError on a place that is not Telegram's."""
    chat_id = int(place.channel)
    thread = place.thread or ""
    kind, _, ref = thread.partition(":")
    if kind == "topic" and ref.lstrip("-").isdigit():
        return Target(chat_id=chat_id, kind="topic", thread_id=int(ref))
    if kind == "chain" and ref.lstrip("-").isdigit():
        return Target(chat_id=chat_id, kind="chain", root_message_id=int(ref))
    if thread.isdigit():  # a bare number: a topic id (contracts.connectors.Place docstring)
        return Target(chat_id=chat_id, kind="topic", thread_id=int(thread))
    return Target(chat_id=chat_id, kind="dm")


def display_name_of(user: dict[str, Any] | None) -> str:
    """tmp/orca/src/main/telegram/telegram-addressing.ts:94-97"""
    u = as_dict(user)
    full = " ".join(p for p in (u.get("first_name"), u.get("last_name")) if p).strip()
    if full:
        return full
    return f"@{u['username']}" if u.get("username") else "Someone"


def get_real_reply(msg: dict[str, Any]) -> dict[str, Any] | None:
    """The message this one replies to, unless it is only the forum topic's root anchor.
    tmp/orca/src/main/telegram/telegram-addressing.ts:99-109"""
    r = msg.get("reply_to_message")
    if not isinstance(r, dict):
        return None
    chat = as_dict(msg.get("chat"))
    forum_root = (
        bool(msg.get("is_topic_message") or chat.get("is_forum"))
        and msg.get("message_thread_id") is not None
        and r.get("message_id") == msg.get("message_thread_id")
    )
    return None if forum_root else r


def _text_of(msg: dict[str, Any]) -> str:
    return str(msg.get("text") or msg.get("caption") or "")


def is_bot_addressed(msg: dict[str, Any], bot_id: str, username: str) -> bool:
    """A reply to the bot, an @mention entity, a /command@bot, or the @username in the text.
    tmp/orca/src/main/telegram/telegram-addressing.ts:111-124"""
    reply = get_real_reply(msg)
    if reply is not None and str(as_dict(reply.get("from")).get("id", "")) == bot_id:
        return True
    if not username:
        return False
    text = _text_of(msg)
    target = f"@{username.lower()}"
    entities = msg.get("entities") or msg.get("caption_entities") or []
    for e in entities if isinstance(entities, list) else []:
        e = as_dict(e)
        off, length = int(e.get("offset") or 0), int(e.get("length") or 0)
        s = _u16_slice(text, off, off + length).lower()
        if (e.get("type") == "mention" and s == target) or (
            e.get("type") == "bot_command" and s.endswith(target)
        ):
            return True
    return re.search(re.escape(target) + r"(?![a-z0-9_])", text.lower()) is not None


def addresses_other(msg: dict[str, Any], bot_id: str, username: str) -> bool:
    """A reply to someone else, or text that starts with another @name.
    tmp/orca/src/main/telegram/telegram-addressing.ts:126-133"""
    reply = get_real_reply(msg)
    frm = as_dict(reply.get("from")) if reply else {}
    if frm and str(frm.get("id")) != bot_id:
        return True
    m = re.match(r"@([a-zA-Z0-9_]+)", _text_of(msg).lstrip())
    return bool(m and m.group(1).lower() != (username or "").lower())


def strip_mention(text: str, username: str) -> str:
    """tmp/orca/src/main/telegram/telegram-addressing.ts:135-138"""
    if not username:
        return text.strip()
    pat = re.compile(r"(^|\s)@" + re.escape(username) + r"(?=\s|$|[.,!?:;])", re.I)
    return pat.sub(r"\1", text).strip()


def _u16_slice(text: str, start: int, end: int) -> str:
    """Slice by UTF-16 offsets (Telegram entity offsets count UTF-16 units)."""
    raw = text.encode("utf-16-le")
    return raw[start * 2 : end * 2].decode("utf-16-le", errors="ignore")
