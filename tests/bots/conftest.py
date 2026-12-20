"""v2.6 daemon fixtures: the real bots + chat services (agent "fake") and the real Attention."""

from __future__ import annotations

import shutil

import pytest

from pepo.attention import Attention
from pepo.contracts.testing import FakeDaemon
from tests.pty._server import short_socket_dir


@pytest.fixture
async def v26(tmp_path, monkeypatch):
    sock = short_socket_dir()
    monkeypatch.setenv("PEPO_SOCKET", str(sock / "s.sock"))
    monkeypatch.setenv("PEPO_NO_NOTIFY", "1")
    monkeypatch.delenv("PEPO_CHAT_FAKE", raising=False)
    daemon = FakeDaemon.open(tmp_path)
    daemon.register_service("attention", Attention(daemon))
    await daemon.setup_modules("chat", "bots")
    yield daemon
    import pepo.bots.rpc as bots_rpc
    import pepo.chat.rpc as chat_rpc

    await bots_rpc.shutdown(daemon)
    await chat_rpc.shutdown(daemon)
    daemon.service("attention").close()
    daemon.store.conn.close()
    shutil.rmtree(sock, ignore_errors=True)
