"""Lane J fixtures: automations on a FakeDaemon with lane E's real chat service (agent "fake",
no tokens) and lane F's bots, plus a fake connector hub that records posts."""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from typing import Any

import pytest

from pepo.contracts.connectors import ConnectorConfig, ConnectorStatus, OutboxEntry, Place
from pepo.contracts.ids import now_ms
from pepo.contracts.testing import FakeDaemon
from tests.chat.conftest import FakeAttention, wait_until
from tests.pty._server import short_socket_dir

__all__ = ["FakeHub", "wait_until"]


@dataclass
class FakeHub:
    """Enough of contracts.connectors.ConnectorHub for results delivery and trigger-options."""

    configs: dict[str, ConnectorConfig] = field(default_factory=dict)
    posts: list[dict[str, Any]] = field(default_factory=list)
    connected: list[str] = field(default_factory=list)
    fail: str | None = None

    def add(self, cid: str, bot_id: str, kind: str) -> ConnectorConfig:
        at = now_ms()
        c = ConnectorConfig(id=cid, bot_id=bot_id, kind=kind, created_at=at, updated_at=at)  # type: ignore[arg-type]
        self.configs[cid] = c
        return c

    async def post(
        self, connector_id, place, text, *, origin, reply_to=None, bot_chat_id=None, person=None
    ):
        if self.fail:
            raise RuntimeError(self.fail)
        self.posts.append(
            {"connector_id": connector_id, "place": place, "text": text, "origin": origin,
             "bot_chat_id": bot_chat_id}
        )  # fmt: skip
        return OutboxEntry(
            id="out_1", connector_id=connector_id, place=place, text=text, origin=origin,
            created_at=now_ms(),
        )  # fmt: skip

    def get(self, connector_id: str) -> ConnectorConfig:
        return self.configs[connector_id]

    def list(self, bot_id: str | None = None) -> list[ConnectorConfig]:
        return [c for c in self.configs.values() if bot_id is None or c.bot_id == bot_id]

    def statuses(self) -> list[ConnectorStatus]:
        return [
            ConnectorStatus(
                connector_id=c.id, bot_id=c.bot_id, kind=c.kind, state="connected", since=0
            )
            for c in self.configs.values()
            if c.kind in self.connected
        ]

    def emit(self, ev) -> None:  # pragma: no cover - not used here
        pass


def slack_place(conn: str = "conn_s", channel: str = "C0123", thread: str | None = "1.0") -> Place:
    return Place(connector_id=conn, kind="slack", workspace="T1", channel=channel, thread=thread,
                 label="#eng")  # fmt: skip


@pytest.fixture
async def d(tmp_path, monkeypatch):
    sock = short_socket_dir()
    monkeypatch.setenv("PEPO_SOCKET", str(sock / "s.sock"))
    monkeypatch.setenv("PEPO_NO_NOTIFY", "1")
    monkeypatch.delenv("PEPO_CHAT_FAKE", raising=False)
    daemon = FakeDaemon.open(tmp_path)
    daemon.register_service("attention", FakeAttention())
    await daemon.setup_modules("chat", "bots", "automations")
    yield daemon
    import pepo.automations.rpc as auto_rpc
    import pepo.bots.rpc as bots_rpc
    import pepo.chat.rpc as chat_rpc

    await auto_rpc.shutdown(daemon)
    await bots_rpc.shutdown(daemon)
    await chat_rpc.shutdown(daemon)
    daemon.store.conn.close()
    shutil.rmtree(sock, ignore_errors=True)


async def make_bot(d: FakeDaemon, name: str = "scout") -> str:
    bot = await d.invoke(
        "bot.create", {"name": name, "agent": "fake", "permission_mode": "bypassPermissions"}
    )
    return bot.id
