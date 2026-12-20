"""Start, find and stop the background daemon. Used by `pepo daemon ...`, the TUI and the CLI.

    from pepo.daemon.launcher import ensure_daemon
    pid = ensure_daemon()        # starts `python -m pepo.daemon` detached when nothing answers

Liveness is decided by the socket answering system.hello and by the flock on the pidfile, never by
the pid alone (a stale pidfile may name a reused pid).

Terminals live in the pty host (pepo.pty.host), not in the daemon: `stop_daemon()` leaves them
running and the next daemon adopts them; `stop_daemon(kill_terminals=True)` (`pepo daemon stop
--all`) closes them first and then the host ends too. orca's "stop" ends the terminal daemon and its
terminals (tmp/orca/src/main/daemon/launch/local-terminal-daemon-stop.ts:54-80) because its app
restarts never stop that daemon; pepo's `daemon stop` is the restart path, so it keeps them.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pepo.client import DaemonNotRunning, SyncClient
from pepo.contracts.paths import (
    ENV_AGENT_SESSION_ID,
    ENV_CALLER,
    ENV_CALLER_TOKEN,
    ENV_SOCKET,
    ENV_TERMINAL_ID,
    ENV_WORKTREE_ID,
    PepoPaths,
)
from pepo.contracts.rpc import RpcError
from pepo.pty import hostwire

from .process import LOG_FILE, read_pid

OUT_FILE = "daemon.out"  # stdout/stderr of the detached process (crashes before logging is up)

# The daemon outlives the shell that started it: it must not inherit a tmux client identity or a
# caller identity (agents it launches get their own).
_STRIP_ENV = (
    "TMUX",
    "TMUX_PANE",
    ENV_CALLER,
    ENV_CALLER_TOKEN,
    ENV_TERMINAL_ID,
    ENV_WORKTREE_ID,
    ENV_AGENT_SESSION_ID,
)


class DaemonStartError(RuntimeError):
    pass


@dataclass
class DaemonInfo:
    running: bool
    pid: int | None
    socket: Path
    hello: dict[str, Any] | None = None


def probe(paths: PepoPaths | None = None, timeout: float = 2.0) -> dict[str, Any] | None:
    """The hello result when a daemon answers on the socket, else None."""
    paths = paths or PepoPaths.from_env()
    try:
        c = SyncClient(socket_path=paths.socket, client="cli", timeout=timeout)
        c.connect()
    except (DaemonNotRunning, OSError):
        return None
    except RpcError:
        return {"pid": None}  # it answered, only our caller token was refused
    try:
        return c.call("system.hello", {"client": "cli"})
    except (DaemonNotRunning, OSError, RpcError):
        return {"pid": None}
    finally:
        c.close()


def lock_held(paths: PepoPaths) -> bool:
    """True when a live daemon holds the pidfile lock."""
    try:
        fd = os.open(paths.pidfile, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def status(paths: PepoPaths | None = None) -> DaemonInfo:
    paths = paths or PepoPaths.from_env()
    hello = probe(paths)
    pid = (hello or {}).get("pid") or (read_pid(paths.pidfile) if lock_held(paths) else None)
    return DaemonInfo(running=hello is not None, pid=pid, socket=paths.socket, hello=hello)


def daemon_env(paths: PepoPaths) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    env["PEPO_HOME"] = str(paths.home)
    # not the default one: an exported default would hide Settings > General > Workspace directory
    if paths.workspaces != Path.home() / "pepo" / "workspaces":
        env["PEPO_WORKSPACES"] = str(paths.workspaces)
    env["PEPO_SKILLS_HOME"] = str(paths.skills_home)
    env["PEPO_AGENT_HOME"] = str(paths.agent_home)
    env[ENV_SOCKET] = str(paths.socket)
    return env


def _tail(path: Path, n: int = 20) -> str:
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-n:])
    except OSError:
        return ""


def start_detached(paths: PepoPaths | None = None, timeout: float = 10.0) -> int:
    """Start the daemon in the background and wait until it answers. Returns its pid."""
    paths = paths or PepoPaths.from_env()
    paths.ensure()
    out_path = paths.logs / OUT_FILE
    with open(out_path, "ab") as out:
        proc = subprocess.Popen(
            [sys.executable, "-m", "pepo.daemon"],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            cwd=str(paths.home),
            env=daemon_env(paths),
            start_new_session=True,
            close_fds=True,
        )
    # Reap the child if it exits while we are still alive (long-lived TUI), so no zombie stays.
    threading.Thread(target=proc.wait, name="pepo-daemon-reaper", daemon=True).start()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        hello = probe(paths, timeout=1.0)
        if hello is not None:
            return int(hello.get("pid") or proc.pid)
        if proc.poll() is not None:
            # Lost a start race to another daemon? Then that one answers soon.
            hello = probe(paths, timeout=1.0)
            if hello is not None:
                return int(hello.get("pid") or 0)
            raise DaemonStartError(
                f"pepo daemon exited with code {proc.returncode}\n"
                f"{_tail(paths.logs / LOG_FILE)}\n{_tail(out_path)}".rstrip()
            )
        time.sleep(0.05)
    raise DaemonStartError(f"pepo daemon did not answer on {paths.socket} within {timeout:.0f}s")


def ensure_daemon(paths: PepoPaths | None = None, timeout: float = 10.0) -> int:
    """Return the running daemon's pid, starting one first when nothing answers."""
    paths = paths or PepoPaths.from_env()
    hello = probe(paths)
    if hello is not None:
        return int(hello.get("pid") or read_pid(paths.pidfile) or 0)
    return start_detached(paths, timeout=timeout)


def _pid_gone(pid: int | None) -> bool:
    if pid is None:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def host_status(paths: PepoPaths | None = None, timeout: float = 2.0) -> dict[str, Any] | None:
    """The pty host's `list` answer ({pid, protocol, sessions}), None when no host answers."""
    paths = paths or PepoPaths.from_env()
    try:
        res = hostwire.sync_call(hostwire.host_socket(paths.socket), "list", timeout=timeout)
    except (OSError, ValueError):
        return None
    return res if res.get("ok") else None


def live_host_terminals(paths: PepoPaths | None = None) -> int:
    st = host_status(paths)
    return sum(1 for s in (st or {}).get("sessions", []) if s.get("alive"))


def stop_host(paths: PepoPaths | None = None, timeout: float = 10.0) -> bool:
    """End the pty host and every terminal in it. False when no host answered."""
    paths = paths or PepoPaths.from_env()
    sock = hostwire.host_socket(paths.socket)
    try:
        hostwire.sync_call(sock, "shutdown", timeout=timeout, kill=True)
    except (OSError, ValueError):
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and host_status(paths, timeout=0.5) is not None:
        time.sleep(0.05)
    return True


def close_terminals(paths: PepoPaths, timeout: float = 10.0) -> int:
    """terminal.close every running terminal through the daemon (rows and agents end properly).
    Returns how many were closed."""
    from concurrent.futures import ThreadPoolExecutor

    with SyncClient(socket_path=paths.socket, client="cli", timeout=timeout) as c:
        terms = c.call("terminal.list", {})["terminals"]

    def close(tid: str) -> None:
        with SyncClient(socket_path=paths.socket, client="cli", timeout=timeout) as c:
            c.call("terminal.close", {"terminal_id": tid})

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(close, [t["id"] for t in terms]))
    return len(terms)


def stop_daemon(
    paths: PepoPaths | None = None, timeout: float = 10.0, *, kill_terminals: bool = False
) -> bool:
    """Stop the daemon (system.shutdown, then SIGTERM, then SIGKILL). False if none was running.
    Terminals keep running in the pty host unless `kill_terminals`."""
    paths = paths or PepoPaths.from_env()
    if kill_terminals:
        with contextlib.suppress(DaemonNotRunning, OSError):
            close_terminals(paths, timeout=timeout)
    try:
        return _stop_daemon(paths, timeout)
    finally:
        if kill_terminals:
            stop_host(paths, timeout=timeout)  # terminals the daemon did not know, or no daemon


def _stop_daemon(paths: PepoPaths, timeout: float) -> bool:
    held = lock_held(paths)
    pid = read_pid(paths.pidfile) if held else None
    asked = False
    try:
        with SyncClient(socket_path=paths.socket, client="cli", timeout=timeout) as c:
            c.call("system.shutdown", {})
            asked = True
    except (DaemonNotRunning, OSError):
        pass
    # RpcError (REFUSED: an agent's caller identity is not the owner) propagates: no signal
    # fallback, or the owner check would mean nothing.
    if not asked and not held:
        return False
    if not asked and pid is not None:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not lock_held(paths) and _pid_gone(pid):
            return True
        time.sleep(0.05)
    if pid is not None and lock_held(paths):
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        time.sleep(0.2)
        with contextlib.suppress(OSError):
            paths.socket.unlink()
    return True


def log_path(paths: PepoPaths | None = None) -> Path:
    paths = paths or PepoPaths.from_env()
    return paths.logs / LOG_FILE
