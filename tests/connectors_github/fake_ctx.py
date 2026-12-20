"""A ConnectorContext for lane M tests (lane K writes the real hub in parallel).

FakeContext keeps cursors in a dict; SqlContext keeps them in the connector_cursors table of a
FakeDaemon store, the way the hub will, so a "restart" (a new connector on the same store) can be
tested against the real schema. Both record what the connector delivered, emitted and set.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pepo.contracts.connectors import (
    ConnectorConfig,
    ConnectorEvent,
    ConnectorState,
    IncomingMessage,
    Place,
)
from pepo.contracts.ids import now_ms


class MemoryTokens:
    backend = "memory"

    def __init__(self, values: dict[tuple[str, str], str] | None = None):
        self.values = dict(values or {})

    def get(self, connector_id: str, key: str) -> str | None:
        return self.values.get((connector_id, key))

    def set(self, connector_id: str, key: str, value: str) -> None:
        self.values[(connector_id, key)] = value

    def delete(self, connector_id: str, key: str | None = None) -> None:
        for k in list(self.values):
            if k[0] == connector_id and (key is None or k[1] == key):
                del self.values[k]

    def has(self, connector_id: str, key: str) -> bool:
        return (connector_id, key) in self.values


def make_config(kind: str, settings: dict[str, Any] | None = None, **kw: Any) -> ConnectorConfig:
    t = now_ms()
    return ConnectorConfig(
        id=kw.pop("id", f"conn_{kind}000001"),
        bot_id=kw.pop("bot_id", "bot_000000000001"),
        kind=kind,  # type: ignore[arg-type]
        settings=dict(settings or {}),
        created_at=t,
        updated_at=t,
        **kw,
    )


@dataclass
class FakeContext:
    config: ConnectorConfig
    tokens: Any = field(default_factory=MemoryTokens)
    bot_name: str | None = "Scout"
    base: str = "http://127.0.0.1:9"
    owned: set[str] = field(default_factory=set)  # Place.key values that have a bot chat
    deliver_result: str = "started"
    deliver_error: Exception | None = None
    delivered: list[IncomingMessage] = field(default_factory=list)
    events: list[ConnectorEvent] = field(default_factory=list)
    statuses: list[tuple[str, str | None]] = field(default_factory=list)
    learned: dict[str, Any] = field(default_factory=dict)
    cursors: dict[str, str] = field(default_factory=dict)

    def api_base(self) -> str:
        return self.base

    async def deliver(self, msg: IncomingMessage) -> str:
        if self.deliver_error:
            raise self.deliver_error
        self.delivered.append(msg)
        return self.deliver_result

    def emit(self, ev: ConnectorEvent) -> None:
        self.events.append(ev)

    def owns_thread(self, place: Place) -> bool:
        return place.key in self.owned

    def set_status(self, state: ConnectorState, detail: str | None = None) -> None:
        self.statuses.append((state, detail))

    def update_settings(self, **learned: Any) -> None:
        self.learned.update(learned)

    def seen(self, key: str) -> bool:
        return self.cursor("seen:" + key) is not None

    def mark_seen(self, key: str) -> None:
        self.set_cursor("seen:" + key, "1")

    def cursor(self, name: str) -> str | None:
        return self.cursors.get(name)

    def set_cursor(self, name: str, value: str) -> None:
        self.cursors[name] = value

    # test helpers
    def event_kinds(self) -> list[str]:
        return [e.event for e in self.events]

    @property
    def state(self) -> str | None:
        return self.statuses[-1][0] if self.statuses else None


@dataclass
class SqlContext(FakeContext):
    """Cursors and seen keys in connector_cursors, like the hub (lane K)."""

    conn: Any = None

    def cursor(self, name: str) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM connector_cursors WHERE connector_id=? AND name=?",
            (self.config.id, name),
        ).fetchone()
        return row[0] if row else None

    def set_cursor(self, name: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO connector_cursors(connector_id,name,value,updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(connector_id,name) DO UPDATE SET value=excluded.value, "
            "updated_at=excluded.updated_at",
            (self.config.id, name, value, now_ms()),
        )
