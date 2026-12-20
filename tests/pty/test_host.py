"""The pty host (pepo.pty.host) and its wire (pepo.pty.hostwire), plus a daemon restart in-process
(PtyManager.shutdown keeping terminals, the next manager adopting them)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pepo.contracts.testing import FakeDaemon
from pepo.pty import host as H
from pepo.pty import hostwire as W

from ._server import short_socket_dir
from .conftest import wait_for


def test_frames_roundtrip_and_partial_reads():
    a = W.encode_json(W.CMD_JSON, {"id": 1, "op": "hello"})
    b = W.encode_data(W.EVT_DATA, "term_x", b"\x1b[31mhi")
    buf = bytearray(a + b[:5])
    assert W.parse(buf) == [(W.CMD_JSON, a[W.HEADER.size :])]
    assert bytes(buf) == b[:5]
    buf += b[5:]
    [(kind, payload)] = W.parse(buf)
    assert kind == W.EVT_DATA and W.split_data(payload) == ("term_x", b"\x1b[31mhi")
    assert buf == bytearray()
    with pytest.raises(ValueError):
        W.parse(bytearray(W.HEADER.pack(W.MAX_FRAME + 1, W.CMD_JSON)))


def test_host_socket_sits_next_to_the_daemon_socket():
    assert W.host_socket(Path("/x/run/pepo.sock")) == Path("/x/run/pepo-ptyhost.sock")
    assert W.host_lockfile(Path("/x/run/pepo.sock")) == Path("/x/run/pepo-ptyhost.pid")


class _FakeProc:
    pid = 0

    def poll(self):
        return None


def test_pending_buffer_keeps_the_newest_bytes():
    h = H.Host("/nonexistent")
    s = H.Session("t", _FakeProc(), -1, 80, 24)  # type: ignore[arg-type]
    s.fd = None
    h._output(s, b"a" * (H.PENDING_MAX - 10))
    h._output(s, b"b" * 30)
    assert len(s.pending) == H.PENDING_MAX
    assert s.dropped == 20
    assert s.pending.endswith(b"b" * 30) and s.pending.startswith(b"a")


# ------------------------------------------------------------------ a real host process


class HostProc:
    def __init__(self, d: Path, idle: float = 30.0):
        self.sock = d / "h.sock"
        self.lock = d / "h.pid"
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "pepo.pty.host",
                "--socket",
                str(self.sock),
                "--lock",
                str(self.lock),
                "--idle",
                str(idle),
            ],
            stdin=subprocess.DEVNULL,
            stderr=open(d / "host.log", "ab"),  # noqa: SIM115
            start_new_session=True,
        )
        end = time.monotonic() + 10
        while not self.sock.exists():
            assert self.proc.poll() is None, (d / "host.log").read_text()
            assert time.monotonic() < end, "host did not start"
            time.sleep(0.01)

    def stop(self):
        if self.proc.poll() is None:
            with __import__("contextlib").suppress(OSError):
                W.sync_call(self.sock, "shutdown", kill=True)
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()


class Ctl:
    """A blocking controller connection for tests."""

    def __init__(self, sock: Path):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.settimeout(5)
        self.s.connect(str(sock))
        self.buf = bytearray()
        self.frames: list[tuple[int, bytes]] = []
        self.n = 0

    def send(self, op: str, **kw) -> int:
        self.n += 1
        self.s.sendall(W.encode_json(W.CMD_JSON, {"id": self.n, "op": op, **kw}))
        return self.n

    def call(self, op: str, **kw) -> dict:
        rid = self.send(op, **kw)
        return self.wait(lambda k, m: k == W.EVT_JSON and m.get("id") == rid)

    def write(self, tid: str, data: bytes) -> None:
        self.s.sendall(W.encode_data(W.CMD_WRITE, tid, data))

    def _pump(self) -> None:
        chunk = self.s.recv(65536)
        if not chunk:
            raise ConnectionError("closed")
        self.buf += chunk
        self.frames += W.parse(self.buf)

    def wait(self, pred, timeout: float = 5.0):
        end = time.monotonic() + timeout
        while True:
            for i, (k, p) in enumerate(self.frames):
                m = json.loads(p) if k == W.EVT_JSON else p
                if pred(k, m):
                    del self.frames[i]
                    return m
            assert time.monotonic() < end, f"timed out; frames={self.frames!r}"
            self._pump()

    def data(self, tid: str) -> bytes:
        return b"".join(
            W.split_data(p)[1]
            for k, p in self.frames
            if k == W.EVT_DATA and W.split_data(p)[0] == tid
        )

    def wait_data(self, tid: str, text: bytes, timeout: float = 5.0) -> None:
        end = time.monotonic() + timeout
        while text not in self.data(tid):
            assert time.monotonic() < end, f"no {text!r} in {self.data(tid)!r}"
            self._pump()

    def close(self):
        self.s.close()


@pytest.fixture
def hostdir():
    d = short_socket_dir()
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def host(hostdir):
    h = HostProc(hostdir)
    yield h
    h.stop()


ECHO = ["/bin/sh", "-c", 'echo ready; while read l; do echo "got:$l"; done']


def spawn(c: Ctl, tid: str, argv=ECHO, **kw) -> dict:
    return c.call("spawn", tid=tid, argv=argv, cwd="/", env={"PATH": os.environ["PATH"]}, **kw)


def test_spawn_write_resize_signal_exit(host):
    c = Ctl(host.sock)
    hello = c.call("hello", protocol=W.HOST_PROTOCOL, buffered=False)
    assert hello["ok"] and hello["sessions"] == [] and hello["pid"] == host.proc.pid
    r = spawn(c, "t1", cols=90, rows=30)
    assert r["ok"] and r["pid"] > 0
    c.wait_data("t1", b"ready")
    c.write("t1", b"abc\n")
    c.wait_data("t1", b"got:abc")
    c.send("resize", tid="t1", cols=100, rows=40)
    lst = c.call("list")
    assert lst["sessions"][0]["winsize"] == [100, 40]
    c.send("signal", tid="t1", sig=int(signal.SIGTERM))
    ev = c.wait(lambda k, m: k == W.EVT_JSON and m.get("event") == "exit")
    assert ev == {"event": "exit", "tid": "t1", "code": 128 + signal.SIGTERM}
    assert c.call("list")["sessions"][0]["alive"] is False
    c.call("forget", tid="t1")
    assert c.call("list")["sessions"] == []
    bad = spawn(c, "t2", argv=["/nonexistent/prog"])
    assert "error" in bad and bad["errno"] == 2


def test_output_and_exit_kept_while_no_controller(host, hostdir):
    c = Ctl(host.sock)
    c.call("hello", protocol=W.HOST_PROTOCOL, buffered=False)
    go = hostdir / "go"
    script = f"echo one; while [ ! -e {go} ]; do sleep 0.02; done; echo two; exit 3"
    spawn(c, "t1", argv=["/bin/sh", "-c", script])
    spawn(c, "t2")
    c.wait_data("t1", b"one")
    c.close()  # the daemon goes away
    go.write_text("")
    time.sleep(0.5)  # t1 prints and exits with nobody listening
    c2 = Ctl(host.sock)
    hello = c2.call("hello", protocol=W.HOST_PROTOCOL, buffered=True)
    by = {s["tid"]: s for s in hello["sessions"]}
    assert by["t1"]["alive"] is False and by["t1"]["exit_code"] == 3
    assert by["t2"]["alive"] is True and by["t1"]["pending"] > 0
    time.sleep(0.2)
    c2.s.setblocking(False)
    with __import__("contextlib").suppress(BlockingIOError):
        c2._pump()
    assert not c2.frames, "data sent before resume"
    c2.s.setblocking(True)
    c2.s.settimeout(5)
    c2.call("resume")  # buffered data and the exit come before the reply
    assert b"two" in c2.data("t1")
    ev = c2.wait(lambda k, m: k == W.EVT_JSON and m.get("event") == "exit")
    assert ev["tid"] == "t1" and ev["code"] == 3
    c2.write("t2", b"x\n")
    c2.wait_data("t2", b"got:x")


def test_children_get_default_signal_handling(host):
    """The host ignores SIGHUP/SIGINT; its children must not inherit that."""
    c = Ctl(host.sock)
    c.call("hello", protocol=W.HOST_PROTOCOL, buffered=False)
    for tid, sig in (("hup", "HUP"), ("int", "INT")):
        spawn(c, tid, argv=["/bin/sh", "-c", f"kill -{sig} $$; echo survived"])
        ev = c.wait(lambda k, m, tid=tid: k == W.EVT_JSON and m.get("tid") == tid)
        assert ev["code"] == 128 + getattr(signal, f"SIG{sig}"), (tid, c.data(tid))
        assert b"survived" not in c.data(tid)


def test_new_controller_evicts_the_old(host):
    a = Ctl(host.sock)
    a.call("hello", protocol=W.HOST_PROTOCOL, buffered=False)
    b = Ctl(host.sock)
    b.call("hello", protocol=W.HOST_PROTOCOL, buffered=False)
    with pytest.raises(ConnectionError):
        a._pump()


def test_incompatible_daemon_can_only_list_and_shut_down(host):
    c = Ctl(host.sock)
    c.call("hello", protocol=W.HOST_PROTOCOL, buffered=False)
    spawn(c, "t1")
    old = Ctl(host.sock)
    hello = old.call("hello", protocol=W.HOST_PROTOCOL + 1)
    assert hello["protocol"] == W.HOST_PROTOCOL and len(hello["sessions"]) == 1
    c.write("t1", b"still\n")  # `c` is still the controller
    c.wait_data("t1", b"got:still")
    res = old.call("shutdown", kill=True)
    assert res["retiring"] is True and res["killed"] == 1
    assert host.proc.wait(5) == 0
    assert not host.sock.exists()


def test_idle_host_exits_and_a_second_host_refuses_the_lock(hostdir):
    h = HostProc(hostdir, idle=0.3)
    try:
        second = subprocess.run(
            [sys.executable, "-m", "pepo.pty.host", "--socket", str(h.sock), "--lock", str(h.lock)],
            timeout=10,
        )
        assert second.returncode == H.EXIT_ALREADY_RUNNING
        assert h.proc.wait(5) == 0  # nothing to run: gone after its idle time
        assert not h.sock.exists()
    finally:
        h.stop()


def test_shutdown_without_kill_keeps_a_busy_host(host):
    c = Ctl(host.sock)
    c.call("hello", protocol=W.HOST_PROTOCOL, buffered=False)
    spawn(c, "t1")
    assert c.call("shutdown", kill=False)["retiring"] is False
    assert host.proc.poll() is None


# ------------------------------------------------------------------ daemon restart, in-process


@pytest.fixture
def host_env(monkeypatch):
    d = short_socket_dir()
    monkeypatch.setenv("PEPO_SOCKET", str(d / "s.sock"))
    monkeypatch.setenv("PEPO_PTY_HOST", "1")
    yield d
    with __import__("contextlib").suppress(OSError):
        W.sync_call(d / "s-ptyhost.sock", "shutdown", kill=True)
    shutil.rmtree(d, ignore_errors=True)


async def _daemon(tmp_path) -> FakeDaemon:
    d = FakeDaemon.open(tmp_path)
    d.keep_terminals = True  # type: ignore[attr-defined]  # like run_foreground
    await d.setup_modules("pty")
    return d


async def test_manager_restart_adopts_terminals(tmp_path, host_env):
    d1 = await _daemon(tmp_path)
    mgr = d1.service("pty")
    t = await mgr.create(argv=ECHO, cwd="/", env={}, cols=80, rows=24, title="sh", worktree_id=None)
    await wait_for(lambda: "ready" in "\n".join(mgr.snapshot(t.id).lines))
    exited: list[tuple[str, int | None]] = []
    mgr.add_exit_listener(lambda tid, code: exited.append((tid, code)))
    await mgr.shutdown()
    assert not exited, "a kept terminal was reported exited"
    assert (mgr.log_dir / f"{t.id}.screen").exists()
    # raw terminal output is the owner's alone, whatever the umask
    assert (mgr.log_dir / f"{t.id}.raw").stat().st_mode & 0o777 == 0o600
    assert d1.paths.logs.stat().st_mode & 0o777 == 0o700
    os.kill(t.pid, 0)

    d2 = await _daemon(tmp_path)
    mgr2 = d2.service("pty")
    t2 = mgr2.get(t.id)
    assert t2.status == "running" and t2.pid == t.pid
    assert "ready" in "\n".join(mgr2.snapshot(t.id).lines)
    assert not (mgr2.log_dir / f"{t.id}.screen").exists()  # used once
    await mgr2.send(t.id, b"hey\n")
    await wait_for(lambda: "got:hey" in "\n".join(mgr2.snapshot(t.id).lines))
    # a test daemon (no keep) ends its terminals and the host on stop
    await mgr2.shutdown(kill=True)
    assert mgr2.get(t.id).status == "exited"
    await asyncio.sleep(0.2)
    with pytest.raises(OSError):
        W.sync_call(host_env / "s-ptyhost.sock", "list")


async def test_host_gone_marks_terminals_exited(tmp_path, host_env):
    d1 = await _daemon(tmp_path)
    mgr = d1.service("pty")
    t = await mgr.create(argv=ECHO, cwd="/", env={}, cols=80, rows=24, title="sh", worktree_id=None)
    exited: list[tuple[str, int | None]] = []
    mgr.add_exit_listener(lambda tid, code: exited.append((tid, code)))
    os.kill(mgr.host.pid, signal.SIGKILL)
    await wait_for(lambda: exited)
    assert exited == [(t.id, None)] and mgr.get(t.id).status == "exited"
    # the next terminal starts a new host
    t2 = await mgr.create(
        argv=ECHO, cwd="/", env={}, cols=80, rows=24, title="sh", worktree_id=None
    )
    await wait_for(lambda: "ready" in "\n".join(mgr.snapshot(t2.id).lines))
    await mgr.shutdown(kill=True)
