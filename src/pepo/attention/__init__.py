"""The global Needs you list and the Activity inbox (runtime.AttentionService, lane A).

Needs you is the union of named sources. Lanes register a source once in setup():

    att = daemon.service("attention")
    att.add_source("chat", lambda: [NeedsYouEntry(...), ...])   # cheap, sync, reads the store

and call `att.changed()` after every write that may change their part. changed() only schedules
one recompute on the loop, so a burst of calls costs one recompute. The recompute publishes
`needs_you.changed` only when the list differs. pepo never writes tmux options; the user may show
the count with `pepo status --needs-count` in their own status-right.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.models import ActivityEntry, NeedsYouEntry
from pepo.contracts.rpc import NeedsYouChangedEvent
from pepo.contracts.runtime import DaemonContext
from pepo.notify import Notifier

log = logging.getLogger("pepo.attention")

Source = Callable[[], list[Any]]

# rpc.ActivityChangedEvent (contracts 1.3): {"unread", "entry", "read_ids"}
ACTIVITY_TOPIC = "activity.changed"


class Attention:
    def __init__(self, daemon: DaemonContext):
        self.daemon = daemon
        self._sources: dict[str, Source] = {}
        self._last_by_source: dict[str, list[NeedsYouEntry]] = {}
        self._entries: list[NeedsYouEntry] = []
        self._dumped: list[dict[str, Any]] = []
        self._scheduled: asyncio.Handle | None = None
        self.recomputes = 0  # for tests and `system.status` debugging

    # ------------------------------------------------------------ AttentionService

    def add_source(self, name: str, fn: Source) -> None:
        self._sources[name] = fn
        self.changed()

    def remove_source(self, name: str) -> None:
        self._sources.pop(name, None)
        self._last_by_source.pop(name, None)
        self.changed()

    def changed(self) -> None:
        if self._scheduled is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.recompute()
            return
        self._scheduled = loop.call_soon(self._run_scheduled)

    def record(
        self, *, kind: str, subject: str, title: str, body: str | None = None, notify: bool = True
    ) -> ActivityEntry:
        entry = ActivityEntry(
            id=new_id("activity"), kind=kind, subject=subject, title=title, body=body, at=now_ms()
        )  # type: ignore[arg-type]
        with self.daemon.store.tx() as conn:
            conn.execute(
                "INSERT INTO activity(id, kind, subject, title, body, read, at) "
                "VALUES(?,?,?,?,?,0,?)",
                (entry.id, entry.kind, entry.subject, entry.title, entry.body, entry.at),
            )
        self._publish_activity(entry=entry)
        if notify:
            self._desktop(kind, subject, title, body)
        return entry

    # ------------------------------------------------------------ reads

    @property
    def entries(self) -> list[NeedsYouEntry]:
        """Current list; recomputes first when a change is pending, so reads are never stale."""
        if self._scheduled is not None:
            self._scheduled.cancel()
            self._scheduled = None
            self.recompute()
        return list(self._entries)

    @property
    def count(self) -> int:
        return len(self.entries)

    def list_activity(
        self, kind: str | None = None, unread_only: bool = False, limit: int = 100
    ) -> list[ActivityEntry]:
        sql = "SELECT * FROM activity"
        where: list[str] = []
        args: list[Any] = []
        if kind:
            where.append("kind=?")
            args.append(kind)
        if unread_only:
            where.append("read=0")
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY at DESC, rowid DESC LIMIT ?"
        args.append(max(0, limit))
        rows = self.daemon.store.conn.execute(sql, args).fetchall()
        return [
            ActivityEntry(
                id=r["id"],
                kind=r["kind"],
                subject=r["subject"],
                title=r["title"],
                body=r["body"],
                read=bool(r["read"]),
                at=r["at"],
            )
            for r in rows
        ]

    def mark_read(self, ids: list[str]) -> int:
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        with self.daemon.store.tx() as conn:
            n = conn.execute(
                f"UPDATE activity SET read=1 WHERE read=0 AND id IN ({marks})", ids
            ).rowcount
        if n:
            self._publish_activity(read_ids=ids)
        return n

    def unread_count(self) -> int:
        row = self.daemon.store.conn.execute(
            "SELECT COUNT(*) FROM activity WHERE read=0"
        ).fetchone()
        return int(row[0])

    # ------------------------------------------------------------ recompute and push

    def _run_scheduled(self) -> None:
        self._scheduled = None
        self.recompute()

    def recompute(self) -> bool:
        """Rebuild the union now. True when the list changed (and was published)."""
        self.recomputes += 1
        merged: dict[str, NeedsYouEntry] = {}
        for name, fn in list(self._sources.items()):
            try:
                got = [
                    e if isinstance(e, NeedsYouEntry) else NeedsYouEntry.model_validate(e)
                    for e in fn()
                ]
                self._last_by_source[name] = got
            except Exception:
                # A broken source keeps its last good entries rather than flapping the list.
                log.exception("needs-you source %r failed", name)
                got = self._last_by_source.get(name, [])
            for e in got:
                merged.setdefault(e.key, e)
        entries = sorted(merged.values(), key=lambda e: (e.at, e.key))
        dumped = [e.model_dump(mode="json") for e in entries]
        if dumped == self._dumped:
            return False
        self._entries = entries
        self._dumped = dumped
        self.daemon.publish(
            "needs_you.changed", NeedsYouChangedEvent(count=len(entries), entries=entries)
        )
        return True

    # ------------------------------------------------------------ helpers

    def _desktop(self, kind: str, subject: str, title: str, body: str | None) -> None:
        """v2.9: settings.notifications decide whether it shows and with what sound."""
        from pepo.notify import policy

        settings = policy.allow(self.daemon, kind, subject)
        if settings is not None:
            self._notifier().desktop(title, body, settings.sound)

    def _notifier(self) -> Notifier:
        if self.daemon.has_service("notify"):
            return self.daemon.service("notify")
        if not hasattr(self, "_own_notifier"):
            self._own_notifier = Notifier()
        return self._own_notifier

    def _publish_activity(
        self, entry: ActivityEntry | None = None, read_ids: list[str] | None = None
    ) -> None:
        self.daemon.publish(
            ACTIVITY_TOPIC,
            {
                "unread": self.unread_count(),
                "entry": entry.model_dump(mode="json") if entry else None,
                "read_ids": read_ids or [],
            },
        )

    def close(self) -> None:
        if self._scheduled is not None:
            self._scheduled.cancel()
            self._scheduled = None
