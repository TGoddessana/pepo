"""Lane K fixtures: a FakeDaemon with the real chat service (agent "fake", no tokens), the real
bots service, and helpers for a hub whose connector kinds are test doubles."""

from __future__ import annotations

import itertools
import json
import shutil
import types
from dataclasses import dataclass, field
from typing import Any

import pytest

import pepo.connectors.rpc  # noqa: F401  (registers the connectors.* handlers)
from pepo.contracts.connectors import (
    SECRET_KEYS,
    AccessRequest,
    ConnectorEvent,
    ConnectorPostError,
    ConnectorStatus,
    IncomingMessage,
    Person,
    Place,
)
from pepo.contracts.ids import now_ms
from pepo.contracts.testing import FakeDaemon
from tests.chat.conftest import FakeAttention, wait_until
from tests.pty._server import short_socket_dir

__all__ = ["wait_until"]

_MSG_IDS = itertools.count(1)

pytestmark = pytest.mark.filterwarnings("ignore::claude_agent_sdk.CanUseToolShadowedWarning")


@dataclass
class FakeConnector:
    """A connector kind double: records posts and notices, can be told to fail."""

    ctx: Any
    posts: list[tuple[Place, str, str | None]] = field(default_factory=list)
    notices: list[tuple[Place, Person, str]] = field(default_factory=list)
    fail_with: list[BaseException] = field(default_factory=list)
    connect: bool = True
    started: int = 0
    stopped: int = 0

    async def start(self) -> None:
        self.started += 1
        if self.connect:
            self.ctx.set_status("connected")

    async def stop(self) -> None:
        self.stopped += 1

    async def post(self, place: Place, text: str, *, reply_to: str | None = None) -> str:
        if self.fail_with:
            raise self.fail_with.pop(0)
        self.posts.append((place, text, reply_to))
        return f"m{len(self.posts)}"

    async def notice(self, place: Place, person: Person, text: str) -> None:
        if self.fail_with:
            raise self.fail_with.pop(0)
        self.notices.append((place, person, text))

    async def check(self) -> ConnectorStatus:
        cfg = self.ctx.config
        return ConnectorStatus(
            connector_id=cfg.id,
            bot_id=cfg.bot_id,
            kind=cfg.kind,
            state="connected",
            detail="fake ok",
            since=now_ms(),
            has_tokens=True,
        )


class FakeKinds:
    """loader for ConnectorHub: every kind is a FakeConnector; `connect` decides whether new
    instances report connected."""

    def __init__(self) -> None:
        self.instances: list[FakeConnector] = []
        self.connect = True
        self.missing: set[str] = set()

    def __call__(self, kind: str) -> Any:
        if kind in self.missing:
            return None

        def make(ctx: Any) -> FakeConnector:
            c = FakeConnector(ctx, connect=self.connect)
            self.instances.append(c)
            return c

        return types.SimpleNamespace(make=make)

    def of(self, connector_id: str) -> FakeConnector:
        return [c for c in self.instances if c.ctx.connector_id == connector_id][-1]


@dataclass
class FakeAccess:
    """service('access') double (lane N): check by asker; requests bump a count."""

    allowed: set[str] = field(default_factory=set)
    requests: list[dict[str, Any]] = field(default_factory=list)
    counts: dict[tuple[str, str], int] = field(default_factory=dict)

    def check(self, bot_id: str, person: Person) -> bool:
        return person.asker in self.allowed

    async def request(
        self, *, bot_id: str, connector_id: str, person: Person, place: Place, text: str
    ) -> AccessRequest:
        key = (bot_id, person.asker)
        self.counts[key] = self.counts.get(key, 0) + 1
        self.requests.append({"bot_id": bot_id, "person": person.asker, "text": text})
        at = now_ms()
        return AccessRequest(
            id="acc_000000000001",
            bot_id=bot_id,
            connector_id=connector_id,
            person=person,
            place=place,
            text=text,
            count=self.counts[key],
            created_at=at,
            updated_at=at,
        )


@dataclass
class FakeAutomations:
    events: list[ConnectorEvent] = field(default_factory=list)

    def on_event(self, ev: ConnectorEvent) -> None:
        self.events.append(ev)


@pytest.fixture
async def d(tmp_path, monkeypatch):
    sock = short_socket_dir()
    monkeypatch.setenv("PEPO_SOCKET", str(sock / "s.sock"))
    monkeypatch.setenv("PEPO_NO_NOTIFY", "1")
    monkeypatch.delenv("PEPO_CHAT_FAKE", raising=False)
    daemon = FakeDaemon.open(tmp_path)
    daemon.register_service("attention", FakeAttention())
    await daemon.setup_modules("chat", "bots")
    yield daemon
    import pepo.bots.rpc as bots_rpc
    import pepo.chat.rpc as chat_rpc

    if daemon.has_service("connectors"):
        await daemon.service("connectors").stop()
    await bots_rpc.shutdown(daemon)
    await chat_rpc.shutdown(daemon)
    daemon.store.conn.close()
    shutil.rmtree(sock, ignore_errors=True)


async def make_bot(d: FakeDaemon, name: str = "scout", members: list[str] | None = None) -> str:
    bot = await d.invoke(
        "bot.create", {"name": name, "agent": "fake", "permission_mode": "bypassPermissions"}
    )
    if members:
        await d.invoke(
            "bot.update",
            {
                "bot": bot.id,
                "members": [
                    {"kind": m.split(":", 1)[0], "id": m.split(":", 1)[1]} for m in members
                ],
            },
        )
    return bot.id


async def add_connector(
    hub: Any, bot_id: str, kind: str = "slack", settings: dict[str, Any] | None = None
) -> str:
    cfg = await hub.add(
        bot_id=bot_id, kind=kind, label=None, settings=settings or {"owner_id": "UOWN"}
    )
    for k in SECRET_KEYS[kind]:
        hub.tokens.set(cfg.id, k, f"test-{k}")
    await hub.restart(cfg.id)
    return cfg.id


def message(
    connector_id: str,
    bot_id: str,
    *,
    text: str = "!say hi",
    user: str = "U123",
    name: str | None = "Maya",
    channel: str = "C1",
    thread: str | None = "1700000000.000001",
    is_dm: bool = False,
    mentioned: bool = True,
    message_id: str | None = None,
    label: str | None = "#eng",
) -> IncomingMessage:
    mid = message_id or f"1700000100.{next(_MSG_IDS):06d}"
    return IncomingMessage(
        connector_id=connector_id,
        bot_id=bot_id,
        place=Place(
            connector_id=connector_id,
            kind="slack",
            workspace="T1",
            channel=channel,
            thread=None if is_dm else thread,
            is_dm=is_dm,
            label="DM" if is_dm else label,
        ),
        person=Person(kind="slack", id=user, name=name),
        text=text,
        message_id=mid,
        at=now_ms(),
        mentioned=mentioned,
    )


def chat_events(d: FakeDaemon, chat_id: str, kind: str | None = None) -> list[dict[str, Any]]:
    rows = d.store.conn.execute(
        "SELECT kind, data FROM chat_events WHERE chat_id=? ORDER BY seq", (chat_id,)
    ).fetchall()
    return [
        {"kind": r["kind"], "data": json.loads(r["data"])}
        for r in rows
        if kind is None or r["kind"] == kind
    ]


def retryable(msg: str = "boom") -> ConnectorPostError:
    return ConnectorPostError(msg, retryable=True)
