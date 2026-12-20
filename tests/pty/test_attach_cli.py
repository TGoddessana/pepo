"""`pepo attach` in a real pty (pexpect), against a daemon on a background loop."""

from __future__ import annotations

import os
import signal
import time

import pexpect
import pytest

from pepo.client import SyncClient

from ._server import DaemonThread
from .conftest import PY

# pexpect forks from this multi-threaded test process (the daemon loop runs in a thread)
pytestmark = pytest.mark.filterwarnings("ignore:This process .* is multi-threaded")


@pytest.fixture
def dt(tmp_path):
    with DaemonThread(tmp_path) as d:
        yield d


def make_terminal(dt: DaemonThread, argv: list[str]) -> str:
    with SyncClient(dt.socket) as c:
        t = c.call("terminal.create", {"argv": argv, "cwd": str(dt.root), "cols": 80, "rows": 24})
    return t["id"]


def clients(dt: DaemonThread, tid: str) -> int:
    with SyncClient(dt.socket) as c:
        t = c.call("terminal.list", {})
    return next(x for x in t["terminals"] if x["id"] == tid)["attached_clients"]


def wait_clients(dt, tid, n, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if clients(dt, tid) == n:
            return
        time.sleep(0.05)
    raise AssertionError(f"attached_clients != {n}")


def spawn_attach(dt: DaemonThread, tid: str, *extra: str, shell_after: str | None = None):
    env = dict(os.environ, PEPO_SOCKET=str(dt.socket))
    env.pop("TMUX", None)
    if shell_after:
        cmd = f"{PY} -m pepo.cli.attach {tid} {' '.join(extra)}; echo RC=$?; {shell_after}"
        return pexpect.spawn("/bin/sh", ["-c", cmd], env=env, dimensions=(24, 80), timeout=10)
    return pexpect.spawn(
        PY, ["-m", "pepo.cli.attach", tid, *extra], env=env, dimensions=(24, 80), timeout=10
    )


@pytest.mark.parametrize("key", [b"\x1d", b"\x1b[93;5u", b"\x1b[27;5;93~"])
def test_detach_keys_and_tty_restored(dt, key):
    tid = make_terminal(dt, ["/bin/cat"])
    child = spawn_attach(dt, tid, shell_after="stty -a")
    wait_clients(dt, tid, 1)
    child.send(b"hello pepo\r")
    child.expect("hello pepo")
    child.send(key)
    child.expect(r"\[detached from term_")
    child.expect("RC=0")
    child.expect(pexpect.EOF)
    after = child.before.decode(errors="replace")
    # tty back in cooked mode for the pane's shell
    assert " icanon" in after and " echo" in after and "-icanon" not in after
    wait_clients(dt, tid, 0)
    # the terminal keeps running after a detach
    with SyncClient(dt.socket) as c:
        snap = c.call("terminal.snapshot", {"terminal_id": tid})
    assert any("hello pepo" in line for line in snap["lines"])


def test_modes_reset_on_exit_and_exit_code(dt):
    tid = make_terminal(
        dt,
        [
            PY,
            "-c",
            "import sys; sys.stdout.write('\\x1b[?2004h\\x1b[>4;2mready\\r\\n');"
            "sys.stdout.flush(); input(); sys.exit(7)",
        ],
    )
    child = spawn_attach(dt, tid)
    child.expect("ready")
    child.send(b"\r")
    child.expect(r"exited with code 7")
    child.expect(pexpect.EOF)
    child.close()
    assert child.exitstatus == 7


def test_sighup_detaches_and_resets(dt):
    tid = make_terminal(dt, ["/bin/cat"])
    child = spawn_attach(dt, tid)
    wait_clients(dt, tid, 1)
    child.send(b"abc\r")
    child.expect("abc")
    os.kill(child.pid, signal.SIGHUP)
    child.expect(r"\x1b\[\?2004l")
    child.expect(r"\[detached from")
    child.expect(pexpect.EOF)
    wait_clients(dt, tid, 0)


def test_readonly_and_unknown_terminal(dt):
    tid = make_terminal(dt, ["/bin/cat"])
    child = spawn_attach(dt, tid, "--readonly")
    wait_clients(dt, tid, 1)
    child.send(b"nope\r")
    time.sleep(0.3)
    with SyncClient(dt.socket) as c:
        snap = c.call("terminal.snapshot", {"terminal_id": tid})
    assert not any("nope" in line for line in snap["lines"])
    child.send(b"\x1d")
    child.expect(pexpect.EOF)
    bad = spawn_attach(dt, "term_missing")
    bad.expect("terminal not found")
    bad.expect(pexpect.EOF)
    bad.close()
    assert bad.exitstatus == 2


def test_attach_starts_fast(dt):
    """Startup budget for tmux panes: the module must not import pydantic."""
    import subprocess

    out = subprocess.run(
        [PY, "-X", "importtime", "-c", "import pepo.cli.attach"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "pydantic" not in out.stderr
