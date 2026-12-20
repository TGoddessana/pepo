"""A bounded in-memory ring of recent group messages: Telegram has no history API, so a new
thread gets the chatter just before the mention as context.

Ported nearly as-is from tmp/orca/src/main/telegram/telegram-recent-context.ts (MIT, see
THIRD_PARTY_NOTICES.md). One ring set per connector, so there is no per-bot map.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, replace

# tmp/orca/src/main/telegram/telegram-recent-context.ts:3-5
RECENT_CONTEXT_MAX_MESSAGES = 20
RECENT_CONTEXT_MAX_RINGS = 256
RECENT_CONTEXT_MAX_CHARS = 1000


@dataclass(frozen=True)
class RecentMessage:
    message_id: int
    sender_name: str
    text: str
    timestamp_s: int
    sender_username: str | None = None


def _ring_key(chat_id: int, topic_id: int | None) -> str:
    return f"{chat_id}:{topic_id or 0}"


class RecentContext:
    def __init__(
        self,
        *,
        max_messages: int = RECENT_CONTEXT_MAX_MESSAGES,
        max_rings: int = RECENT_CONTEXT_MAX_RINGS,
    ):
        self._rings: OrderedDict[str, list[RecentMessage]] = OrderedDict()
        self._max_messages = max_messages
        self._max_rings = max_rings

    def push(self, chat_id: int, topic_id: int | None, entry: RecentMessage) -> None:
        """tmp/orca/src/main/telegram/telegram-recent-context.ts:29-66"""
        text = entry.text.strip()
        if not text:
            return
        key = _ring_key(chat_id, topic_id)
        existing = self._rings.pop(key, [])  # re-insert refreshes LRU order
        if len(text) > RECENT_CONTEXT_MAX_CHARS:
            text = text[: RECENT_CONTEXT_MAX_CHARS - 1] + "…"
        clipped = replace(entry, text=text)
        kept = [m for m in existing if m.message_id != clipped.message_id] + [clipped]
        self._rings[key] = kept[-self._max_messages :]
        while len(self._rings) > self._max_rings:
            self._rings.popitem(last=False)

    def read_excluding(
        self, chat_id: int, topic_id: int | None, exclude_message_id: int | None = None
    ) -> list[RecentMessage]:
        ring = self._rings.get(_ring_key(chat_id, topic_id), [])
        return [m for m in ring if m.message_id != exclude_message_id]

    def format_context_block(
        self, chat_id: int, topic_id: int | None, exclude_message_id: int | None = None
    ) -> str | None:
        """tmp/orca/src/main/telegram/telegram-recent-context.ts:80-95"""
        items = self.read_excluding(chat_id, topic_id, exclude_message_id)
        if not items:
            return None
        lines = []
        for item in items:
            handle = f" (@{item.sender_username})" if item.sender_username else ""
            lines.append(f"- {item.sender_name}{handle}: {item.text}")
        return "<recent_context>\n" + "\n".join(lines) + "\n</recent_context>"

    def migrate_chat(self, old_chat_id: int, new_chat_id: int) -> None:
        """tmp/orca/src/main/telegram/telegram-recent-context.ts:97-113"""
        prefix = f"{old_chat_id}:"
        moved = [(k, v) for k, v in self._rings.items() if k.startswith(prefix)]
        for k, v in moved:
            del self._rings[k]
            self._rings[f"{new_chat_id}:{k[len(prefix) :]}"] = v

    def ring_count(self) -> int:
        return len(self._rings)
