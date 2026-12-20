"""A stand-in for lane K's ConnectorContext (contracts.connectors.ConnectorContext), in memory.

`deliver` records each IncomingMessage and answers with `policy(msg)` (default "started"), so a
test can play the hub's who-can-ask by returning "refused" for some people.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pepo.contracts.connectors import (
    API_BASE_DEFAULT,
    API_BASE_ENV,
    ConnectorConfig,
    ConnectorEvent,
    ConnectorState,
    IncomingMessage,
    Place,
)

# Shaped like a real BotFather token so redaction patterns are exercised.
TOKEN = "100001001:TEST_ONLY_scout_" + "a" * 20
BOT_ID = 100001001
USERNAME = "scout_a8f29c10fe_bot"


@dataclass
class MemTokens:
    backend: str = "memory"
    values: dict[tuple[str, str], str] = field(default_factory=dict)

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


@dataclass
class FakeCtx:
    config: ConnectorConfig
    tokens: MemTokens = field(default_factory=MemTokens)
    policy: Callable[[IncomingMessage], str] = lambda _m: "started"
    delivered: list[IncomingMessage] = field(default_factory=list)
    results: list[str] = field(default_factory=list)
    events: list[ConnectorEvent] = field(default_factory=list)
    statuses: list[tuple[str, str | None]] = field(default_factory=list)
    seen_keys: set[str] = field(default_factory=set)
    cursors: dict[str, str] = field(default_factory=dict)
    owned: set[str] = field(default_factory=set)
    deliver_error: Exception | None = None

    @classmethod
    def make(cls, *, token: str | None = TOKEN, **settings: Any) -> FakeCtx:
        cfg = ConnectorConfig(
            id="conn_tg0000000001",
            bot_id="bot_scout",
            kind="telegram",
            settings=settings,
            created_at=1,
            updated_at=1,
        )
        ctx = cls(config=cfg)
        if token:
            ctx.tokens.set(cfg.id, "bot_token", token)
        return ctx

    def api_base(self) -> str:
        return os.environ.get(API_BASE_ENV["telegram"]) or API_BASE_DEFAULT["telegram"]

    async def deliver(self, msg: IncomingMessage) -> str:
        if self.deliver_error is not None:
            raise self.deliver_error
        res = self.policy(msg)  # may raise, like a failing hub
        self.delivered.append(msg)
        self.results.append(res)
        if res in ("started", "queued") and not msg.place.is_dm:
            self.owned.add(msg.place.key)
        return res

    def emit(self, ev: ConnectorEvent) -> None:
        self.events.append(ev)

    def owns_thread(self, place: Place) -> bool:
        return place.key in self.owned

    def set_status(self, state: ConnectorState, detail: str | None = None) -> None:
        self.statuses.append((state, detail))

    def update_settings(self, **learned: Any) -> None:
        self.config = self.config.model_copy(
            update={"settings": {**self.config.settings, **learned}}
        )

    def seen(self, key: str) -> bool:
        return key in self.seen_keys

    def mark_seen(self, key: str) -> None:
        self.seen_keys.add(key)

    def cursor(self, name: str) -> str | None:
        return self.cursors.get(name)

    def set_cursor(self, name: str, value: str) -> None:
        self.cursors[name] = value

    @property
    def state(self) -> str | None:
        return self.statuses[-1][0] if self.statuses else None
