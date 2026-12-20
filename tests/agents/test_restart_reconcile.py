"""Terminal agents across a daemon restart with the pty host (pepo.pty.host): a live agent stays
live and keeps working; an agent that died while no daemon ran ends with its exit code."""

from __future__ import annotations

import contextlib
import os
import shutil
import signal

import pytest

from pepo.contracts.ids import now_ms
from pepo.contracts.models import Worktree
from pepo.contracts.testing import FakeDaemon
from pepo.pty import hostwire
from tests.pty._server import MiniServer, short_socket_dir
from tests.pty.conftest import wait_for

from .conftest import FakeAttention, FakeWorkspace

FAST = {"FAKE_AGENT_STEP_MS": "30", "FAKE_AGENT_SCENARIO": "basic"}


@pytest.fixture
def sock_dir(monkeypatch):
    d = short_socket_dir()
    monkeypatch.setenv("PEPO_SOCKET", str(d / "s.sock"))
    monkeypatch.setenv("PEPO_PTY_HOST", "1")
    yield d
    with contextlib.suppress(OSError):
        hostwire.sync_call(d / "s-ptyhost.sock", "shutdown", kill=True)
    shutil.rmtree(d, ignore_errors=True)


async def start(tmp_path, first: bool):
    d = FakeDaemon.open(tmp_path)
    d.keep_terminals = True  # type: ignore[attr-defined]  # like run_foreground
    ws = FakeWorkspace(d, tmp_path / "wt")
    if first:
        ws.add("wt_main", "wk-main")
    else:
        ws.worktrees["wt_main"] = Worktree(
            id="wt_main",
            project_id="prj_test",
            name="wk-main",
            path=str(tmp_path / "wt" / "wk-main"),
            branch="wk-main",
            created_at=now_ms(),
        )
    att = FakeAttention()
    d.register_service("workspace", ws)
    d.register_service("attention", att)
    await d.setup_modules("pty", "agents")
    d.service("agents").done_quiet_ms = 0
    srv = await MiniServer(d, d.paths.socket).start()
    return d, att, srv


async def stop(d, srv):
    d.service("agents").shutdown()
    await d.service("pty").shutdown()
    await srv.close()


async def test_live_agent_stays_live_and_answers_after_restart(tmp_path, sock_dir):
    d, _, srv = await start(tmp_path, first=True)
    mgr = d.service("agents")
    a = await mgr.launch(worktree_id="wt_main", agent="fake", prompt="go", extra_env=FAST)
    await wait_for(lambda: mgr.get(a.id).list_status == "permission", timeout=10)
    await stop(d, srv)

    d2, att2, srv2 = await start(tmp_path, first=False)
    mgr2 = d2.service("agents")
    r = mgr2.get(a.id)
    assert r.ended_at is None and r.list_status == "permission"
    assert [e.kind for e in att2.entries()] == ["agent"]
    await d2.service("pty").send(a.terminal_id, b"y\n")
    await wait_for(lambda: mgr2.get(a.id).list_status == "done", timeout=10)
    await d2.service("pty").shutdown(kill=True)
    await stop(d2, srv2)


async def test_agent_that_died_while_down_ends_failed(tmp_path, sock_dir):
    d, _, srv = await start(tmp_path, first=True)
    mgr = d.service("agents")
    a = await mgr.launch(worktree_id="wt_main", agent="fake", prompt="go", extra_env=FAST)
    await wait_for(lambda: mgr.get(a.id).list_status == "permission", timeout=10)
    pid = d.service("pty").get(a.terminal_id).pid
    await stop(d, srv)
    os.kill(pid, signal.SIGKILL)

    def gone() -> bool:
        st = hostwire.sync_call(sock_dir / "s-ptyhost.sock", "list")
        return not any(s["alive"] for s in st["sessions"])

    await wait_for(gone)

    d2, att2, srv2 = await start(tmp_path, first=False)
    t = d2.service("pty").get(a.terminal_id)
    assert t.status == "exited" and t.exit_code == 128 + signal.SIGKILL
    r = d2.service("agents").get(a.id)
    assert r.ended_at is not None and r.list_status == "failed"
    assert [x["kind"] for x in att2.records] == ["failed"]
    assert att2.entries() == []
    await stop(d2, srv2)
