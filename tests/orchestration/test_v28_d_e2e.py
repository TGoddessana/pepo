"""Worker approvals through the real parts: a daemon on a socket, `pepo hook claude` run by a fake
agent on a PTY, the chat service with the fake SDK. No tokens."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import sqlite3
import sys
import threading
import time
from typing import Any

import pytest

from pepo.client import AsyncClient
from pepo.contracts.rpc import RpcError
from pepo.daemon.testing import running_daemon
from pepo.settings import update_settings
from tests.git.helpers import isolate_git

from .test_e2e import rows, screen, setup_project, wait_for

REPORT = (
    "!bash pepo orchestration send --type worker_done --subject 'tests pass'"
    " --body 'Done.' --outcome succeeded"
)


@pytest.fixture
def fast_fake(tmp_path, monkeypatch):
    isolate_git(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_AGENT_SCENARIO", "run")
    monkeypatch.setenv("FAKE_AGENT_STEP_MS", "20")
    monkeypatch.setenv("PEPO_AGENT_BLOCKED_AFTER_S", "-1")
    for k in ("TMUX", "TMUX_PANE"):
        monkeypatch.delenv(k, raising=False)


class As:
    """JSON-RPC calls as one caller, like `pepo` inside its terminal or chat."""

    def __init__(self, sock: Any, caller: str | None, token: str | None, client: str = "cli"):
        self.sock, self.caller, self.token, self.client = sock, caller, token, client

    async def open(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        r, w = await asyncio.open_unix_connection(str(self.sock), limit=1 << 24)
        hello = {"client": self.client, "caller": self.caller, "token": self.token}
        await self.write(w, 1, "system.hello", hello)
        assert "result" in json.loads(await r.readline())
        return r, w

    @staticmethod
    async def write(w: asyncio.StreamWriter, n: int, method: str, params: Any) -> None:
        w.write(
            json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params}).encode()
        )
        w.write(b"\n")
        await w.drain()

    async def call(self, method: str, params: Any) -> Any:
        r, w = await self.open()
        try:
            await self.write(w, 2, method, params)
            msg = json.loads(await r.readline())
        finally:
            w.close()
        if "error" in msg:
            raise RpcError(msg["error"]["code"], msg["error"]["message"], msg["error"].get("data"))
        return msg["result"]


class Rig:
    def __init__(self, daemon: Any, sock: Any, client: AsyncClient):
        self.daemon, self.sock, self.client = daemon, sock, client
        self.orch = daemon.service("orchestration")

    async def coordinator(self, tmp_path) -> As:
        wt = await setup_project(self.client, tmp_path)
        a = await self.client.call("agent.launch", {"worktree_id": wt["id"], "agent": "fake"})
        await wait_for(lambda: "> _" in screen(self.daemon, a["terminal_id"]), what="a coordinator")
        token = rows(self.daemon, "SELECT caller_token FROM agent_sessions WHERE id=?", a["id"])
        return As(self.sock, f"terminal:{a['terminal_id']}", token[0]["caller_token"])

    async def worker(self, coord: As, spec: str, **kw: Any) -> dict[str, Any]:
        params = {"spec": spec, "agent": "fake", "worktree_name": "lobster", **kw}
        res = await coord.call("orchestration.worker-start", params)
        return self.agent(res["agent_session_id"]) | {"dispatch": res["dispatch"]["id"]}

    def agent(self, sid: str) -> dict[str, Any]:
        return rows(self.daemon, "SELECT * FROM agent_sessions WHERE id=?", sid)[0]

    async def prompt(self, did: str, n: int = 1) -> dict[str, Any]:
        sql = "SELECT * FROM worker_approvals WHERE dispatch_id=? ORDER BY created_at, rowid"
        got = await wait_for(
            lambda: len(r := rows(self.daemon, sql, did)) >= n and r, what=f"prompt {n}"
        )
        return got[n - 1]

    def approval(self, aid: str) -> Any:
        return self.orch._get_approval(aid)


@pytest.fixture
async def rig(tmp_path, fast_fake):
    async with running_daemon(tmp_path) as (daemon, sock):
        update_settings(daemon.paths, {"worker_permission": "ask"})
        client = await AsyncClient(socket_path=sock, client="tui").connect()
        try:
            yield Rig(daemon, sock, client)
        finally:
            await client.close()


async def test_terminal_worker_is_denied_and_carries_on(tmp_path, rig):
    coord = await rig.coordinator(tmp_path)
    w = await rig.worker(coord, f"!perm touch made.txt\n{REPORT}")
    a = await rig.prompt(w["dispatch"])
    assert a["tool"] == "Bash" and a["detail"] == "touch made.txt"
    await wait_for(lambda: rig.agent(w["id"])["state"] == "waiting", what="waiting")

    # the hook waits inside an rpc call, and nothing else does
    t0 = time.monotonic()
    await rig.client.call("orchestration.worker-list", {})
    assert time.monotonic() - t0 < 1

    params = {"dispatch_id": w["dispatch"], "approval_id": a["id"], "reason": "Only build."}
    with pytest.raises(RpcError, match="Only a person can allow"):
        await coord.call("orchestration.approve", params)
    with pytest.raises(RpcError, match="Only a person can allow"):
        await As(rig.sock, None, None).call("orchestration.approve", params)
    res = await coord.call("orchestration.deny", params)
    assert res["approval"]["closed_by"] == "coordinator"

    await wait_for(
        lambda: "● Denied: Only build." in screen(rig.daemon, w["terminal_id"]), what="the reason"
    )
    states = [
        e["agent"]["state"]
        for e in rig.daemon.events_of("agent.status")
        if e["agent"]["id"] == w["id"]
    ]
    assert "working" in states[states.index("waiting") :]
    await wait_for(
        lambda: rig.orch.get_dispatch(w["dispatch"]).status == "completed", what="worker_done"
    )
    wt = rig.daemon.service("workspace").get_worktree(w["worktree_id"])
    assert not os.path.exists(os.path.join(wt.path, "made.txt"))


async def test_terminal_worker_is_allowed_by_a_person(tmp_path, rig):
    coord = await rig.coordinator(tmp_path)
    w = await rig.worker(coord, f"!perm touch made.txt\n{REPORT}")
    a = await rig.prompt(w["dispatch"])
    res = await rig.client.call(
        "orchestration.approval-decide", {"approval_id": a["id"], "decision": "allow"}
    )
    assert res["approval"]["closed_by"] == "person"
    await wait_for(
        lambda: rig.orch.get_dispatch(w["dispatch"]).status == "completed", what="worker_done"
    )
    wt = rig.daemon.service("workspace").get_worktree(w["worktree_id"])
    assert os.path.exists(os.path.join(wt.path, "made.txt"))


async def test_the_user_answers_in_the_workers_terminal(tmp_path, rig):
    """Also a command that runs long after its Yes: no hook says so, the screen does."""
    coord = await rig.coordinator(tmp_path)
    w = await rig.worker(coord, "!perm sleep 4")
    a = await rig.prompt(w["dispatch"])
    await wait_for(lambda: "❯ 1. Yes" in screen(rig.daemon, w["terminal_id"]), what="the dialog")
    await asyncio.sleep(0.7)  # one look at the screen
    await rig.client.call("terminal.send", {"terminal_id": w["terminal_id"], "text": "y\r"})
    await wait_for(lambda: rig.approval(a["id"]).state != "open", timeout=3, what="the close")
    assert rig.orch._holds == {}
    with pytest.raises(RpcError, match="already closed"):
        await coord.call(
            "orchestration.deny",
            {"dispatch_id": w["dispatch"], "approval_id": a["id"], "reason": "no"},
        )


async def test_stop_while_the_hook_waits(tmp_path, rig):
    coord = await rig.coordinator(tmp_path)
    w = await rig.worker(coord, "!perm touch x")
    a = await rig.prompt(w["dispatch"])
    await coord.call("orchestration.worker-stop", {"dispatch_id": w["dispatch"]})
    await wait_for(lambda: rig.approval(a["id"]).state != "open", timeout=5, what="the close")
    assert rig.approval(a["id"]).closed_by == "worker-ended"


async def held_hook(rig: Rig, coord: As) -> tuple[dict[str, Any], Any, Any]:
    """A worker that works, and a PermissionRequest hook of it that this test speaks for."""
    w = await rig.worker(coord, "!bash sleep 30")
    await wait_for(lambda: rig.agent(w["id"])["state"] == "working", what="working")
    hook = As(rig.sock, f"terminal:{w['terminal_id']}", rig.agent(w["id"])["caller_token"], "hook")
    r, wr = await hook.open()
    event = {
        "hook_event_name": "PermissionRequest",
        "tool_name": "Bash",
        "tool_input": {"command": "make"},
    }
    params = {"source": "claude", "terminal_id": w["terminal_id"], "event": event}
    await hook.write(wr, 2, "hook.ingest", params)
    return w, r, wr


async def test_a_hook_that_hangs_up_is_let_go(tmp_path, rig):
    coord = await rig.coordinator(tmp_path)
    w, _, wr = await held_hook(rig, coord)
    a = await rig.prompt(w["dispatch"])
    wr.close()
    await wait_for(lambda: rig.approval(a["id"]).state != "open", timeout=5, what="the close")
    assert rig.approval(a["id"]).closed_by == "terminal-only" and rig.orch._holds == {}
    await wait_for(
        lambda: not any(c.inflight for c in rig.daemon.connections.values()), what="no call left"
    )


async def test_a_stopping_daemon_lets_the_hook_go(tmp_path, fast_fake):
    async with running_daemon(tmp_path) as (daemon, sock):
        client = await AsyncClient(socket_path=sock, client="tui").connect()
        rig = Rig(daemon, sock, client)
        coord = await rig.coordinator(tmp_path)
        w, r, _ = await held_hook(rig, coord)
        a = await rig.prompt(w["dispatch"])
        await client.close()
        t0 = time.monotonic()
        await daemon.stop()
        assert time.monotonic() - t0 < 6
        with contextlib.suppress(ConnectionError):
            assert await asyncio.wait_for(r.read(), 2) == b""  # no answer, the line is gone
    db = sqlite3.connect(daemon.paths.db)
    state = db.execute("SELECT state FROM worker_approvals WHERE id=?", (a["id"],)).fetchone()[0]
    db.close()
    assert state in ("open", "answered")  # open: the next start settles it


# ------------------------------------------------------------------ the hook process


def _server(tmp_path, *lines: bytes, then_close: bool) -> tuple[str, threading.Thread]:
    """A daemon that says `lines` and then nothing."""
    d = f"/tmp/pepo-d-{os.getpid()}-{time.time_ns() % 10**8}.sock"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(d)
    srv.listen()

    def run() -> None:
        c, _ = srv.accept()
        for line in lines:
            c.sendall(line + b"\n")
        if then_close:
            time.sleep(0.2)
            c.close()
        else:
            c.recv(1 << 20)
            while c.recv(1 << 20):
                pass
        srv.close()
        os.unlink(d)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return d, t


async def _hook(sock: str, tmp_path, event: str = "PermissionRequest") -> tuple[int, bytes, float]:
    env = dict(os.environ, PEPO_SOCKET=sock, PEPO_HOME=str(tmp_path / "h"))
    t0 = time.monotonic()
    p = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "pepo.cli.hook", "claude",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, env=env,
    )  # fmt: skip
    payload = {"hook_event_name": event, "tool_name": "Bash", "tool_input": {"command": "x"}}
    out, _ = await asyncio.wait_for(p.communicate(json.dumps(payload).encode()), 10)
    return p.returncode or 0, out, time.monotonic() - t0


HELLO = b'{"jsonrpc":"2.0","id":1,"result":{}}'
ANSWER = {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {"x": 1}}}


async def test_the_hook_prints_only_an_answer(tmp_path):
    full = {"jsonrpc": "2.0", "id": 2, "result": {"ok": True, "state": "x", "response": ANSWER}}
    sock, _ = _server(tmp_path, HELLO, json.dumps(full).encode(), then_close=True)
    rc, out, _ = await _hook(sock, tmp_path)
    assert rc == 0 and json.loads(out) == ANSWER
    full["result"]["response"] = None
    sock, _ = _server(tmp_path, HELLO, json.dumps(full).encode(), then_close=True)
    assert (await _hook(sock, tmp_path))[:2] == (0, b"")


@pytest.mark.parametrize(
    ("lines", "then_close"),
    [((), False), ((HELLO,), True), ((HELLO, b"not json"), False)],
    ids=["frozen daemon", "daemon dies while the hook waits", "garbage"],
)
async def test_the_hook_never_hangs_on_a_dead_daemon(tmp_path, lines, then_close):
    sock, _ = _server(tmp_path, *lines, then_close=then_close)
    rc, out, took = await _hook(sock, tmp_path)
    assert (rc, out) == (0, b"") and took < 4


async def test_other_events_never_wait_long(tmp_path):
    sock, _ = _server(tmp_path, HELLO, then_close=False)
    rc, out, took = await _hook(sock, tmp_path, "PostToolUse")
    assert (rc, out) == (0, b"") and took < 4


# ------------------------------------------------------------------ chat workers


async def test_chat_worker_denied_by_its_coordinator(tmp_path, rig):
    coord = await rig.coordinator(tmp_path)
    w = await rig.worker(coord, "!bash touch made.txt\n!say went on", mode="chat")
    assert rows(rig.daemon, "SELECT owner, permission_mode FROM chat_sessions")[0] == {
        "owner": "worker",
        "permission_mode": "default",
    }
    a = await rig.prompt(w["dispatch"])
    assert a["chat_id"] == w["chat_session_id"]
    res = await coord.call(
        "orchestration.deny",
        {"dispatch_id": w["dispatch"], "approval_id": a["id"], "reason": "Only build."},
    )
    assert res["approval"]["reason_delivered"]
    events = await wait_for(
        lambda: (
            (evs := [e["event"] for e in rig.daemon.events_of("chat.event")])
            and any(e["kind"] == "turn_finished" for e in evs)
            and evs
        ),
        what="the turn",
    )
    done = next(e["data"] for e in events if e["kind"] == "permission_resolved")
    assert done["by"] == "coordinator" and done["message"] == "Only build."
    assert any("went on" in str(e["data"]) for e in events if e["kind"] == "assistant_text")


async def test_scene_11_chat_card_and_deny_at_once(tmp_path, rig):
    """The user's Allow in the worker's chat and the coordinator's deny, both orders."""
    coord = await rig.coordinator(tmp_path)
    w = await rig.worker(coord, "!bash true\n!bash true\n!bash true\n!bash true", mode="chat")
    winners = set()
    for n in range(1, 5):
        a = await rig.prompt(w["dispatch"], n)
        user = rig.client.call(
            "chat.permission.respond",
            {
                "chat_id": a["chat_id"],
                "request_id": a["request_id"],
                "decision": {"decision": "allow_once"},
            },
        )
        deny = coord.call(
            "orchestration.deny",
            {"dispatch_id": w["dispatch"], "approval_id": a["id"], "reason": "no"},
        )
        got = await asyncio.gather(
            *([user, deny] if n % 2 else [deny, user]), return_exceptions=True
        )
        assert sum(isinstance(g, RpcError) for g in got) == 1, got
        closed = rig.approval(a["id"])
        assert (closed.closed_by, closed.decision) in (
            ("worker-chat", "allow"),
            ("coordinator", "deny"),
        )
        winners.add(closed.closed_by)
        sql = "SELECT resolution FROM chat_requests WHERE request_id=?"
        said = json.loads(rows(rig.daemon, sql, a["request_id"])[0]["resolution"])
        assert said["decision"] == ("deny" if closed.decision == "deny" else "allow_once")
    assert winners  # which one wins is the network's business
    lines = rows(rig.daemon, "SELECT id FROM messages WHERE id LIKE 'msg_apr_%_closed'")
    assert len(lines) == 4


async def test_bypass_warning_is_told_and_nothing_is_typed(tmp_path, rig, monkeypatch):
    coord = await rig.coordinator(tmp_path)
    rig.daemon.service("agents").blocked_after_s = 0.3
    monkeypatch.setenv("FAKE_AGENT_SCENARIO", "bypass")
    update_settings(rig.daemon.paths, {"worker_permission": "full-access"})
    w = await rig.worker(coord, "do it")
    mail = await wait_for(
        lambda: rows(rig.daemon, "SELECT * FROM messages WHERE type='escalation'"), what="the mail"
    )
    assert len(mail) == 1 and "full-access warning" in mail[0]["body"]
    assert mail[0]["to_handle"] == coord.caller
    needs = (await rig.client.call("needs_you.list", {}))["entries"]
    entry = next(n for n in needs if n["agent_session_id"] == w["id"])
    assert "read it and accept it" in entry["detail"]
    # mail waits: an Enter here would choose "No, exit"
    await coord.call(
        "orchestration.send", {"to": f"dispatch:{w['dispatch']}", "subject": "use email"}
    )
    await asyncio.sleep(0.5)
    assert "❯ 1. No, exit" in screen(rig.daemon, w["terminal_id"])
    assert "orchestration message" not in screen(rig.daemon, w["terminal_id"])
    await rig.client.call("terminal.send", {"terminal_id": w["terminal_id"], "text": "2\r"})
    await wait_for(lambda: rig.agent(w["id"])["state"] == "done", what="a start after Accept")
