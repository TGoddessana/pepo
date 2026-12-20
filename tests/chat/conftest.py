"""Lane E fixtures: the chat service on a FakeDaemon with the fake Claude transport."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pytest

from pepo.contracts.testing import FakeDaemon
from tests.pty._server import short_socket_dir


@dataclass
class FakeAttention:
    sources: dict[str, Any] = field(default_factory=dict)
    changes: int = 0
    records: list[dict[str, Any]] = field(default_factory=list)

    def add_source(self, name, fn):
        self.sources[name] = fn

    def changed(self):
        self.changes += 1

    def record(self, *, kind, subject, title, body=None, notify=True):
        self.records.append({"kind": kind, "subject": subject, "title": title, "body": body})

    def entries(self):
        return [e for fn in self.sources.values() for e in fn()]


async def wait_until(pred: Callable[[], Any], timeout: float = 5.0) -> Any:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while True:
        v = pred()
        if v:
            return v
        if loop.time() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


@dataclass
class ChatEnv:
    daemon: FakeDaemon
    att: FakeAttention
    cwd: str

    @property
    def chat(self) -> Any:
        return self.daemon.service("chat")

    def events(self, chat_id: str, kind: str | None = None) -> list[dict[str, Any]]:
        out = [
            d["event"]
            for d in self.daemon.events_of("chat.event")
            if d["event"]["chat_id"] == chat_id
        ]
        return [e for e in out if kind is None or e["kind"] == kind]

    def kinds(self, chat_id: str) -> list[str]:
        return [e["kind"] for e in self.events(chat_id) if e["kind"] != "status"]

    async def wait_event(self, chat_id: str, kind: str, n: int = 1) -> dict[str, Any]:
        evs = await wait_until(
            lambda: len(self.events(chat_id, kind)) >= n and self.events(chat_id, kind)
        )
        return evs[n - 1]


@pytest.fixture
async def env(tmp_path, monkeypatch):
    sock = short_socket_dir()
    monkeypatch.setenv("PEPO_SOCKET", str(sock / "s.sock"))
    monkeypatch.delenv("PEPO_CHAT_FAKE", raising=False)
    d = FakeDaemon.open(tmp_path)
    att = FakeAttention()
    d.register_service("attention", att)
    await d.setup_modules("chat")
    cwd = tmp_path / "work"
    cwd.mkdir()
    e = ChatEnv(d, att, str(cwd))
    yield e
    import pepo.chat.rpc as chat_rpc

    await chat_rpc.shutdown(d)
    d.store.conn.close()
    shutil.rmtree(sock, ignore_errors=True)
