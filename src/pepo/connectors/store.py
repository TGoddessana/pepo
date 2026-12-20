"""Rows of the connector tables (sql/004_p3.sql): connectors, external_threads, connector_cursors.
Single asyncio thread, plain sqlite3 through the daemon's Store."""

from __future__ import annotations

import json
import secrets
from typing import Any

from pepo.contracts.connectors import ConnectorConfig, ExternalThread, Place
from pepo.contracts.ids import now_ms
from pepo.contracts.runtime import Store

SEEN_PREFIX = "seen:"
SEEN_KEEP_MS = 30 * 24 * 60 * 60_000  # seen keys older than this are pruned at start


def _config(r: Any) -> ConnectorConfig:
    return ConnectorConfig(
        id=r["id"],
        bot_id=r["bot_id"],
        kind=r["kind"],
        label=r["label"],
        settings=json.loads(r["settings"] or "{}"),
        enabled=bool(r["enabled"]),
        created_at=r["created_at"],
        updated_at=r["updated_at"],
    )


def _thread(r: Any) -> ExternalThread:
    return ExternalThread(
        key=r["key"],
        connector_id=r["connector_id"],
        bot_id=r["bot_id"],
        bot_chat_id=r["bot_chat_id"],
        place=Place.model_validate_json(r["place"]),
        created_at=r["created_at"],
        last_inbound_at=r["last_inbound_at"],
    )


class ConnectorStore:
    def __init__(self, store: Store):
        self.store = store

    @property
    def conn(self) -> Any:
        return self.store.conn

    # ------------------------------------------------------------------ connectors

    def get(self, connector_id: str) -> ConnectorConfig | None:
        r = self.conn.execute("SELECT * FROM connectors WHERE id=?", (connector_id,)).fetchone()
        return _config(r) if r else None

    def list(self, bot_id: str | None = None) -> list[ConnectorConfig]:
        if bot_id:
            rows = self.conn.execute(
                "SELECT * FROM connectors WHERE bot_id=? ORDER BY created_at, id", (bot_id,)
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM connectors ORDER BY created_at, id").fetchall()
        return [_config(r) for r in rows]

    def insert(
        self, *, bot_id: str, kind: str, label: str | None, settings: dict[str, Any]
    ) -> ConnectorConfig:
        at = now_ms()
        cid = f"conn_{secrets.token_hex(6)}"  # contracts: "conn_<12 hex>"
        with self.store.tx() as c:
            c.execute(
                "INSERT INTO connectors(id, bot_id, kind, label, settings, enabled, created_at,"
                " updated_at) VALUES (?,?,?,?,?,1,?,?)",
                (cid, bot_id, kind, label, json.dumps(settings), at, at),
            )
        cfg = self.get(cid)
        assert cfg is not None
        return cfg

    def update(
        self,
        connector_id: str,
        *,
        label: str | None = None,
        settings: dict[str, Any] | None = None,
        enabled: bool | None = None,
    ) -> ConnectorConfig | None:
        cur = self.get(connector_id)
        if cur is None:
            return None
        merged = dict(cur.settings)
        if settings:
            for k, v in settings.items():
                if v is None:
                    merged.pop(k, None)
                else:
                    merged[k] = v
        with self.store.tx() as c:
            c.execute(
                "UPDATE connectors SET label=?, settings=?, enabled=?, updated_at=? WHERE id=?",
                (
                    cur.label if label is None else (label or None),
                    json.dumps(merged),
                    int(cur.enabled if enabled is None else enabled),
                    now_ms(),
                    connector_id,
                ),
            )
        return self.get(connector_id)

    def delete(self, connector_id: str) -> None:
        with self.store.tx() as c:
            c.execute("DELETE FROM connectors WHERE id=?", (connector_id,))

    # ------------------------------------------------------------------ external threads

    def thread(self, key: str) -> ExternalThread | None:
        r = self.conn.execute("SELECT * FROM external_threads WHERE key=?", (key,)).fetchone()
        return _thread(r) if r else None

    def thread_of_chat(self, bot_chat_id: str) -> ExternalThread | None:
        r = self.conn.execute(
            "SELECT * FROM external_threads WHERE bot_chat_id=? ORDER BY last_inbound_at DESC",
            (bot_chat_id,),
        ).fetchone()
        return _thread(r) if r else None

    def threads(self, bot_id: str | None = None, limit: int = 100) -> list[ExternalThread]:
        if bot_id:
            rows = self.conn.execute(
                "SELECT * FROM external_threads WHERE bot_id=? ORDER BY last_inbound_at DESC"
                " LIMIT ?",
                (bot_id, max(0, limit)),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM external_threads ORDER BY last_inbound_at DESC LIMIT ?",
                (max(0, limit),),
            ).fetchall()
        return [_thread(r) for r in rows]

    def put_thread(self, *, place: Place, bot_id: str, bot_chat_id: str) -> ExternalThread:
        at = now_ms()
        with self.store.tx() as c:
            c.execute(
                "INSERT INTO external_threads(key, connector_id, bot_id, bot_chat_id, place,"
                " created_at, last_inbound_at) VALUES (?,?,?,?,?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET bot_chat_id=excluded.bot_chat_id,"
                " place=excluded.place, created_at=excluded.created_at,"
                " last_inbound_at=excluded.last_inbound_at",
                (
                    place.key,
                    place.connector_id,
                    bot_id,
                    bot_chat_id,
                    place.model_dump_json(),
                    at,
                    at,
                ),
            )
        t = self.thread(place.key)
        assert t is not None
        return t

    def touch_thread(self, key: str) -> None:
        with self.store.tx() as c:
            c.execute("UPDATE external_threads SET last_inbound_at=? WHERE key=?", (now_ms(), key))

    def bot_chat(self, bot_chat_id: str) -> Any:
        """(chat_session_id, kind, closed_at, bot_id) of a bot chat, or None."""
        return self.conn.execute(
            "SELECT chat_session_id, kind, closed_at, bot_id FROM bot_chats WHERE id=?",
            (bot_chat_id,),
        ).fetchone()

    def bot_chat_of_session(self, chat_session_id: str) -> Any:
        return self.conn.execute(
            "SELECT id, kind, closed_at, bot_id FROM bot_chats WHERE chat_session_id=?",
            (chat_session_id,),
        ).fetchone()

    # ------------------------------------------------------------------ cursors and seen keys

    def cursor(self, connector_id: str, name: str) -> str | None:
        r = self.conn.execute(
            "SELECT value FROM connector_cursors WHERE connector_id=? AND name=?",
            (connector_id, name),
        ).fetchone()
        return r["value"] if r else None

    def set_cursor(self, connector_id: str, name: str, value: str) -> None:
        with self.store.tx() as c:
            c.execute(
                "INSERT INTO connector_cursors(connector_id, name, value, updated_at)"
                " VALUES (?,?,?,?) ON CONFLICT(connector_id, name) DO UPDATE SET"
                " value=excluded.value, updated_at=excluded.updated_at",
                (connector_id, name, value, now_ms()),
            )

    def seen(self, connector_id: str, key: str) -> bool:
        return self.cursor(connector_id, SEEN_PREFIX + key) is not None

    def mark_seen(self, connector_id: str, key: str) -> None:
        self.set_cursor(connector_id, SEEN_PREFIX + key, "1")

    def prune_seen(self, older_than_ms: int = SEEN_KEEP_MS) -> int:
        cutoff = now_ms() - older_than_ms
        with self.store.tx() as c:
            cur = c.execute(
                "DELETE FROM connector_cursors WHERE name LIKE 'seen:%' AND updated_at < ?",
                (cutoff,),
            )
            return cur.rowcount or 0
