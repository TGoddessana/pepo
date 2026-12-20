from __future__ import annotations

import asyncio
import shutil
import sys

import pytest

from pepo.contracts.testing import FakeDaemon

from ._server import MiniServer, short_socket_dir

PY = sys.executable


@pytest.fixture
async def daemon(tmp_path, monkeypatch):
    d = short_socket_dir()
    monkeypatch.setenv("PEPO_SOCKET", str(d / "s.sock"))
    fd = FakeDaemon.open(tmp_path)
    await fd.setup_modules("pty")
    yield fd
    await fd.service("pty").shutdown()
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
async def server(daemon):
    s = await MiniServer(daemon, daemon.paths.socket).start()
    yield s
    await s.close()


async def wait_for(pred, timeout: float = 5.0, step: float = 0.02):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        v = pred()
        if v:
            return v
        await asyncio.sleep(step)
    raise AssertionError("condition not met in time")
