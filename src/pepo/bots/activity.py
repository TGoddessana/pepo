"""service('bot_activity'): what bots did (table bot_activity, contracts v2.6 / sql 005).

One row per thing worth a line on the Bots home: someone asked, an answer went out (or could not),
Look around suggested, Tidy up tidied, an automation ended, the bot needs the owner, someone asked
for access. The TUI phrases each kind; the rows hold data only. Newest first; at most KEEP rows
per bot (older ones are deleted on insert); each new row is published on "bot.activity.entry".
record() never raises: a line the screen misses must not break the work that produced it.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.models import BotActivityEntry
from pepo.contracts.rpc import BotActivityEntryEvent
from pepo.contracts.runtime import DaemonContext

log = logging.getLogger("pepo.bots.activity")

KEEP = 500
SERVICE = "bot_activity"

# contracts.models.BotActivityEntry, minus what the row keeps in its own columns
_FIELDS = (
    "connector_kind",
    "place_label",
    "url",
    "who",
    "is_owner",
    "quote",
    "title",
    "count",
    "ok",
    "bot_chat_id",
    "ref",
)


def _entry(row: Any) -> BotActivityEntry:
    data = json.loads(row["data"] or "{}")
    return BotActivityEntry(
        id=row["id"], bot_id=row["bot_id"], kind=row["kind"], at=row["at"], **data
    )


class BotActivity:
    """Implements contracts.runtime.BotActivityService."""

    def __init__(self, daemon: DaemonContext):
        self.daemon = daemon
        self._seen_needs: set[str] = set()  # Needs you keys already recorded
        self._listening = False

    def start(self) -> None:
        """Watch the Needs you list: an entry of a bot that was not there before is a "needs_you"
        line (a permission card, a question, an item). Entries already open at start are not."""
        if self._listening:
            return
        try:
            if self.daemon.has_service("attention"):
                self._seen_needs = {e.key for e in needs_entries(self.daemon)}
            self.daemon.add_listener(["needs_you.changed"], self._on_needs_you)
            self._listening = True
        except Exception:
            log.exception("bot activity could not watch Needs you")

    def _on_needs_you(self, topic: str, payload: Any) -> None:
        try:
            entries = payload.get("entries") if isinstance(payload, dict) else None
            if entries is None:
                return
            keys = {str(e.get("key")) for e in entries}
            for e in entries:
                key = str(e.get("key"))
                if key in self._seen_needs or not e.get("bot_id"):
                    continue
                if e.get("kind") not in ("permission", "question", "item", "connector"):
                    continue  # an access request has its own kind: "access_requested"
                if self._recorded(e["bot_id"], e.get("ref"), e.get("at")):
                    continue  # seen before a restart (the seen keys live in memory)
                self.record(
                    e["bot_id"],
                    "needs_you",
                    title=e.get("title"),
                    bot_chat_id=self._bot_chat_of(e.get("chat_id")),
                    ref=e.get("ref"),
                    at=e.get("at"),
                )
            self._seen_needs = keys
        except Exception:
            log.exception("recording a Needs you line")

    def _recorded(self, bot_id: str, ref: Any, at: Any) -> bool:
        """A "needs_you" line for this entry (same ref, same at) is already stored. The service
        starts before the other bot parts add their Needs you sources, so after a daemon restart
        every entry still open arrives as new; an item asking again later has a new `at`."""
        if at is None:
            return False
        rows = self.conn.execute(
            "SELECT data FROM bot_activity WHERE bot_id=? AND kind='needs_you' AND at=?",
            (bot_id, int(at)),
        ).fetchall()
        return any(json.loads(r["data"] or "{}").get("ref") == ref for r in rows)

    def _bot_chat_of(self, chat_id: str | None) -> str | None:
        """Chat entries name the chat session; item entries already name the bot chat."""
        if not chat_id:
            return None
        r = self.conn.execute(
            "SELECT id FROM bot_chats WHERE id=? OR chat_session_id=? LIMIT 1", (chat_id, chat_id)
        ).fetchone()
        return r["id"] if r else None

    @property
    def conn(self) -> Any:
        return self.daemon.store.conn

    def record(self, bot_id: str, kind: str, **fields: Any) -> BotActivityEntry | None:
        try:
            data = {k: v for k, v in fields.items() if k in _FIELDS and v is not None}
            if not data.get("is_owner"):
                data.pop("is_owner", None)
            at = int(fields.get("at") or now_ms())
            entry = BotActivityEntry(
                id=new_id("bot_activity"),
                bot_id=bot_id,
                kind=kind,
                at=at,
                **data,  # type: ignore[arg-type]
            )
            with self.daemon.store.tx() as c:
                c.execute(
                    "INSERT INTO bot_activity(id, bot_id, kind, at, data) VALUES (?,?,?,?,?)",
                    (
                        entry.id,
                        bot_id,
                        kind,
                        at,
                        json.dumps(
                            entry.model_dump(
                                mode="json",
                                exclude={"id", "bot_id", "kind", "at"},
                                exclude_none=True,
                            ),
                            ensure_ascii=False,
                        ),
                    ),
                )
                c.execute(
                    "DELETE FROM bot_activity WHERE bot_id=? AND id NOT IN ("
                    "SELECT id FROM bot_activity WHERE bot_id=? ORDER BY at DESC, rowid DESC"
                    " LIMIT ?)",
                    (bot_id, bot_id, KEEP),
                )
            self.daemon.publish("bot.activity.entry", BotActivityEntryEvent(entry=entry))
            return entry
        except Exception:
            log.exception("recording %s activity for %s", kind, bot_id)
            return None

    def list(
        self, bot_id: str | None = None, limit: int = 20, before: int | None = None
    ) -> list[BotActivityEntry]:
        sql, args = "SELECT * FROM bot_activity WHERE 1=1", []
        if bot_id is not None:
            sql += " AND bot_id=?"
            args.append(bot_id)
        if before is not None:
            sql += " AND at < ?"
            args.append(before)
        sql += " ORDER BY at DESC, rowid DESC LIMIT ?"
        args.append(limit)
        return [_entry(r) for r in self.conn.execute(sql, args).fetchall()]

    def last_by_bot(self) -> dict[str, BotActivityEntry]:
        """The newest entry of every bot, in one query (bot.overview)."""
        rows = self.conn.execute(
            "SELECT a.* FROM bot_activity a WHERE a.rowid = ("
            "SELECT b.rowid FROM bot_activity b WHERE b.bot_id=a.bot_id"
            " ORDER BY b.at DESC, b.rowid DESC LIMIT 1)"
        ).fetchall()
        return {r["bot_id"]: _entry(r) for r in rows}


def needs_entries(daemon: Any) -> list[Any]:
    """The Needs you list from service "attention" (a property of the real one, a method of some
    test doubles); [] without the service."""
    if not daemon.has_service("attention"):
        return []
    got = daemon.service("attention").entries
    return list(got() if callable(got) else got)


def record(daemon: Any, bot_id: str | None, kind: str, **fields: Any) -> Any:
    """Record through service 'bot_activity' when it runs; never raises."""
    if not bot_id:
        return None
    try:
        if not daemon.has_service(SERVICE):
            return None
        return daemon.service(SERVICE).record(bot_id, kind, **fields)
    except Exception:
        log.exception("recording %s activity", kind)
        return None
