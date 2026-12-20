"""Domain loading, single instance, stale files, and `pepo daemon` as a real subprocess."""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import pepo
from pepo.client import AsyncClient
from pepo.contracts.rpc import ErrorCode, P, R, RpcError
from pepo.daemon import DaemonAlreadyRunning
from pepo.daemon.launcher import ensure_daemon, lock_held, probe, stop_daemon
from pepo.daemon.server import Daemon, load_domain_modules, setup_order
from pepo.daemon.testing import running_daemon, temp_paths

# ---------------------------------------------------------------- domain loading

DEMO_RPC = """
from pepo.contracts.runtime import rpc_method

CALLS = []


async def setup(daemon):
    CALLS.append(("setup", "{name}"))
    daemon.register_service("{name}", object())


async def shutdown(daemon):
    CALLS.append(("shutdown", "{name}"))


@rpc_method("{name}.ping")
async def ping(cc, p):
    return {{"pong": "{name}", "has_store": cc.daemon.has_service("store") or True}}
"""


@pytest.fixture
def fake_domains(tmp_path, monkeypatch):
    """Adds packages pepo.zzdemo, pepo.zzother (working) and pepo.zzbroken (bad import)."""
    root = tmp_path / "fakepkgs"
    for name in ("zzdemo", "zzother"):
        (root / name).mkdir(parents=True)
        (root / name / "__init__.py").write_text("")
        (root / name / "rpc.py").write_text(DEMO_RPC.format(name=name))
    (root / "zzbroken").mkdir()
    (root / "zzbroken" / "__init__.py").write_text("")
    (root / "zzbroken" / "rpc.py").write_text("import pepo_module_that_does_not_exist\n")
    monkeypatch.setattr(pepo, "__path__", [*pepo.__path__, str(root)])
    yield
    from pepo.contracts import runtime

    for m in list(sys.modules):
        if m.startswith(("pepo.zzdemo", "pepo.zzother", "pepo.zzbroken")):
            del sys.modules[m]
    for name in ("zzdemo.ping", "zzother.ping"):
        runtime._HANDLERS.pop(name, None)  # the modules are re-imported by the next test


def test_setup_order_runs_attention_early():
    order = setup_order()
    assert order[:3] == ["store", "notify", "attention"]
    assert sorted(order) == sorted(
        __import__("pepo.contracts.runtime").contracts.runtime.SETUP_ORDER
    )


def test_missing_domain_is_skipped_and_broken_one_fails(fake_domains):
    assert [n for n, _ in load_domain_modules(["zzabsent", "zzdemo"])] == ["zzdemo"]
    with pytest.raises(ModuleNotFoundError) as e:
        load_domain_modules(["zzbroken"])
    assert e.value.name == "pepo_module_that_does_not_exist"


class Empty(P):
    pass


async def test_modules_filter_setup_and_shutdown_order(tmp_path, fake_domains):
    methods = {"zzdemo.ping": (Empty, R), "zzother.ping": (Empty, R)}
    async with running_daemon(
        tmp_path, modules=["store", "zzdemo", "zzother"], extra_methods=methods
    ) as (d, sock):
        calls = sys.modules["pepo.zzdemo.rpc"].CALLS
        others = sys.modules["pepo.zzother.rpc"].CALLS
        assert calls == [("setup", "zzdemo")] and others == [("setup", "zzother")]
        assert d.has_service("zzdemo") and not d.has_service("attention")
        c = await AsyncClient(socket_path=sock, client="test").connect()
        assert (await c.call("zzdemo.ping"))["pong"] == "zzdemo"
        await c.close()
        # snapshot for the shutdown order check
        log = []
        sys.modules["pepo.zzdemo.rpc"].CALLS = log
        sys.modules["pepo.zzother.rpc"].CALLS = log
    assert log == [("shutdown", "zzother"), ("shutdown", "zzdemo")]

    # zzother not loaded: its handler is registered globally but not served
    async with running_daemon(tmp_path, modules=["store", "zzdemo"], extra_methods=methods) as (
        d,
        sock,
    ):
        c = await AsyncClient(socket_path=sock, client="test").connect()
        with pytest.raises(RpcError) as e:
            await c.call("zzother.ping")
        assert e.value.code == ErrorCode.METHOD_NOT_FOUND
        await c.close()


async def test_default_load_has_lane_a_domains(tmp_path):
    async with running_daemon(tmp_path) as (d, sock):
        names = [n for n, _ in d.loaded]
        assert names[:3] == ["store", "notify", "attention"]
        assert d.has_service("attention") and d.has_service("notify")
        assert {"layout.get", "layout.set", "needs_you.list", "activity.list"} <= set(d.handlers)


# ---------------------------------------------------------------- single instance


async def test_second_daemon_on_same_home_is_refused(tmp_path):
    async with running_daemon(tmp_path) as (d, sock):
        other = Daemon(d.paths, socket_path=sock)
        with pytest.raises(DaemonAlreadyRunning) as e:
            await other.start()
        assert e.value.pid == os.getpid()
        # the refused start must not have touched the live socket
        c = await AsyncClient(socket_path=sock, client="test").connect()
        assert (await c.call("system.status"))["pid"] == os.getpid()
        await c.close()


async def test_live_socket_from_another_home_is_refused(tmp_path):
    async with running_daemon(tmp_path / "a") as (d, sock):
        other = Daemon(temp_paths(tmp_path / "b"), socket_path=sock)
        with pytest.raises(DaemonAlreadyRunning):
            await other.start()
        assert sock.exists()


async def test_stale_socket_and_pidfile_are_replaced(tmp_path):
    paths = temp_paths(tmp_path)
    paths.ensure()
    sock_dir = Path(tempfile.mkdtemp(prefix="pepo-"))
    sock = sock_dir / "pepo.sock"
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(sock))
        s.close()  # bound, never listened: a dead daemon's leftover
        paths.pidfile.write_text("999999\n")
        d = Daemon(paths, socket_path=sock)
        await d.start()
        try:
            assert paths.pidfile.read_text().strip() == str(os.getpid())
            c = await AsyncClient(socket_path=sock, client="test").connect()
            await c.close()
        finally:
            await d.stop()
        assert not sock.exists()
    finally:
        shutil.rmtree(sock_dir, ignore_errors=True)


async def test_too_long_socket_path_is_explained(tmp_path):
    d = Daemon(temp_paths(tmp_path), socket_path=tmp_path / ("x" * 120) / "pepo.sock")
    with pytest.raises(OSError, match="PEPO_SOCKET"):
        await d.start()
    assert not d.paths.pidfile.exists()


# ---------------------------------------------------------------- subprocess


@pytest.fixture
def proc_env(tmp_path, monkeypatch):
    sock_dir = Path(tempfile.mkdtemp(prefix="pepo-"))
    monkeypatch.setenv("PEPO_SOCKET", str(sock_dir / "pepo.sock"))
    yield
    try:
        stop_daemon(timeout=5)
    finally:
        shutil.rmtree(sock_dir, ignore_errors=True)


def _pepo(*args, check=True):
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    r = subprocess.run(
        [sys.executable, "-m", "pepo.cli.main", *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    if check:
        assert r.returncode == 0, r.stdout + r.stderr
    return r


def test_cli_daemon_start_status_stop(proc_env):
    from pepo.contracts.paths import PepoPaths

    paths = PepoPaths.from_env()
    r = _pepo("daemon", "status", check=False)
    assert r.returncode == 3 and "not running" in r.stdout

    r = _pepo("daemon", "start")
    assert "started" in r.stdout
    pid = int(r.stdout.split("pid ")[1].rstrip(")\n"))
    assert pid != os.getpid()
    assert lock_held(paths)
    assert probe(paths)["pid"] == pid

    r = _pepo("daemon", "start")
    assert "already running" in r.stdout
    assert ensure_daemon() == pid

    # a second daemon process on the same home exits non-zero
    r = subprocess.run(
        [sys.executable, "-m", "pepo.daemon"], capture_output=True, text=True, timeout=30
    )
    assert r.returncode == 1
    assert probe(paths)["pid"] == pid

    st = json.loads(_pepo("daemon", "status", "--json").stdout)
    assert st["running"] and st["pid"] == pid and st["needs_you"] == 0

    out = _pepo("status").stdout
    assert "needs you 0" in out

    assert (paths.logs / "daemon.log").exists()
    assert "pepo daemon" in _pepo("daemon", "logs", "-n", "5").stdout

    r = _pepo("daemon", "stop")
    assert "stopped" in r.stdout
    assert probe(paths) is None
    assert not lock_held(paths)
    assert not paths.socket.exists()
    assert "not running" in _pepo("daemon", "stop").stdout


def test_ensure_daemon_starts_once(proc_env):
    pid = ensure_daemon(timeout=15)
    assert ensure_daemon() == pid
    assert stop_daemon(timeout=10) is True
    assert stop_daemon(timeout=2) is False


def test_sigterm_stops_gracefully(proc_env):
    import signal
    import time

    from pepo.contracts.paths import PepoPaths

    paths = PepoPaths.from_env()
    pid = ensure_daemon(timeout=15)
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and lock_held(paths):
        time.sleep(0.05)
    assert not lock_held(paths)
    assert not paths.socket.exists()
    assert not paths.pidfile.exists()
    assert "pepo daemon stopped" in (paths.logs / "daemon.log").read_text()


async def test_event_loop_unblocked_by_running_daemon(tmp_path):
    """running_daemon restores the env it changed."""
    before = os.environ.get("PEPO_SOCKET")
    async with running_daemon(tmp_path) as (d, sock):
        assert os.environ["PEPO_SOCKET"] == str(sock)
        assert os.environ["PEPO_NO_NOTIFY"] == "1"
        await asyncio.sleep(0)
    assert os.environ.get("PEPO_SOCKET") == before
