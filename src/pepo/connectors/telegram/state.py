"""Which group threads (forum topics, reply chains) this Telegram connector already answers, and
which message ids belong to each chain, so a reply to any of them continues the same thread.

Ported from tmp/orca/src/main/telegram/telegram-state-store.ts and telegram-state-codec.ts (MIT,
see THIRD_PARTY_NOTICES.md). The poll offset and seen-message keys live in the hub's
connector_cursors table (ConnectorContext.cursor / seen), not here; this file keeps only the
thread map. One JSON file per connector: PEPO_HOME/connectors/telegram/<connector id>.json, 0600
in a 0700 folder, replaced atomically.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("pepo.connectors.telegram")

# tmp/orca/src/main/telegram/telegram-state-store.ts:19-20
MAX_THREADS = 1_000
MAX_MESSAGE_IDS_PER_THREAD = 200
STATE_VERSION = 1


@dataclass
class TrackedThread:
    """tmp/orca/src/main/telegram/telegram-state-codec.ts:12-21"""

    conversation_id: str
    chat_id: int
    kind: str  # "topic" | "chain"
    thread_id: int | None = None
    root_message_id: int | None = None
    message_ids: list[int] = field(default_factory=list)
    updated_at: int = 0


def _parse_thread(raw: Any) -> TrackedThread | None:
    """tmp/orca/src/main/telegram/telegram-state-codec.ts:103-131"""
    if not isinstance(raw, dict):
        return None
    cid, chat, kind = raw.get("conversation_id"), raw.get("chat_id"), raw.get("kind")
    if not isinstance(cid, str) or not isinstance(chat, int) or kind not in ("topic", "chain"):
        return None
    ids = raw.get("message_ids")
    return TrackedThread(
        conversation_id=cid,
        chat_id=chat,
        kind=kind,
        thread_id=raw.get("thread_id") if isinstance(raw.get("thread_id"), int) else None,
        root_message_id=(
            raw.get("root_message_id") if isinstance(raw.get("root_message_id"), int) else None
        ),
        message_ids=[n for n in ids if isinstance(n, int)] if isinstance(ids, list) else [],
        updated_at=raw.get("updated_at") if isinstance(raw.get("updated_at"), int) else 0,
    )


class ThreadStore:
    def __init__(self, path: Path):
        self.path = path
        self._threads: dict[str, TrackedThread] = {}
        self._loaded = False

    # ------------------------------------------------------------------ disk

    def load(self) -> None:
        """Read once. An unreadable or newer file is kept aside as <file>.<reason>.bak and an
        empty state used (tmp/orca/src/main/telegram/telegram-state-store.ts:61-81)."""
        if self._loaded:
            return
        self._loaded = True
        try:
            raw = self.path.read_text()
        except FileNotFoundError:
            return
        reason: str | None = None
        try:
            data = json.loads(raw)
        except ValueError:
            data, reason = None, "corrupt"
        if reason is None and (
            not isinstance(data, dict) or not isinstance(data.get("threads"), dict)
        ):
            reason = "invalid"
        if reason is None and data.get("version") != STATE_VERSION:
            v = data.get("version")
            reason = f"v{v if isinstance(v, int) else 'unknown'}"
        if reason is not None:
            backup = self.path.with_name(f"{self.path.name}.{reason}.bak")
            try:
                self.path.rename(backup)
            except OSError:
                pass
            log.warning("telegram state file unreadable (%s); kept as %s", reason, backup.name)
            return
        for key, val in data["threads"].items():
            t = _parse_thread(val)
            if t is not None:
                self._threads[key] = t

    def _persist(self) -> None:
        """tmp/orca/src/main/telegram/telegram-state-store.ts:293-317"""
        directory = self.path.parent
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
        snapshot = json.dumps(
            {"version": STATE_VERSION, "threads": {k: asdict(v) for k, v in self._threads.items()}}
        )
        tmp = directory / f"{self.path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(snapshot)
            os.replace(tmp, self.path)
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass

    # ------------------------------------------------------------------ threads

    def bind(self, thread: TrackedThread) -> None:
        """Add or refresh a thread; message ids merge, newest kept.
        tmp/orca/src/main/telegram/telegram-state-store.ts:153-169"""
        self.load()
        existing = self._threads.get(thread.conversation_id)
        merged = list(
            dict.fromkeys([*(existing.message_ids if existing else []), *thread.message_ids])
        )
        thread.message_ids = merged[-MAX_MESSAGE_IDS_PER_THREAD:]
        self._threads[thread.conversation_id] = thread
        if len(self._threads) > MAX_THREADS:
            keep = sorted(self._threads.items(), key=lambda kv: kv[1].updated_at, reverse=True)
            self._threads = dict(keep[:MAX_THREADS])
        self._persist()

    def add_message(self, conversation_id: str, message_id: int, now: int) -> None:
        """tmp/orca/src/main/telegram/telegram-state-store.ts:171-187"""
        self.load()
        t = self._threads.get(conversation_id)
        if t is None:
            return
        if message_id not in t.message_ids:
            t.message_ids = [*t.message_ids, message_id][-MAX_MESSAGE_IDS_PER_THREAD:]
        t.updated_at = now
        self._persist()

    def find_by_topic(self, chat_id: int, thread_id: int) -> TrackedThread | None:
        """tmp/orca/src/main/telegram/telegram-state-store.ts:189-203"""
        self.load()
        for t in self._threads.values():
            if t.chat_id == chat_id and t.kind == "topic" and t.thread_id == thread_id:
                return t
        return None

    def find_by_reply(self, chat_id: int, reply_message_id: int) -> TrackedThread | None:
        """tmp/orca/src/main/telegram/telegram-state-store.ts:205-222"""
        self.load()
        for t in self._threads.values():
            if (
                t.chat_id == chat_id
                and t.kind == "chain"
                and (t.root_message_id == reply_message_id or reply_message_id in t.message_ids)
            ):
                return t
        return None

    def migrate_chat(self, old_chat_id: int, new_chat_id: int) -> list[tuple[str, str]]:
        """A group became a supergroup: its threads move to the new chat id.
        tmp/orca/src/main/telegram/telegram-state-store.ts:224-251"""
        self.load()
        moved: list[tuple[str, str]] = []
        nxt: dict[str, TrackedThread] = {}
        old_tok, new_tok = f":{old_chat_id}:", f":{new_chat_id}:"
        for key, t in self._threads.items():
            if t.chat_id == old_chat_id:
                new_key = key.replace(old_tok, new_tok)
                t.conversation_id, t.chat_id = new_key, new_chat_id
                nxt[new_key] = t
                moved.append((key, new_key))
            else:
                nxt[key] = t
        self._threads = nxt
        if moved:
            self._persist()
        return moved

    def threads(self) -> list[TrackedThread]:
        self.load()
        return list(self._threads.values())
