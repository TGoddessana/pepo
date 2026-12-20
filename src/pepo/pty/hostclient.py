"""The daemon's side of the pty host (pepo.pty.host): start it, talk to it, adopt its terminals.

orca does the same from its daemon: start the host detached when its socket does not answer, then
connect (tmp/orca/src/main/pty/rust-pty-host/rust-pty-host-endpoint.ts:130-175,
ensureDetachedRustPtyHostServer: probe, spawn detached + unref, poll until reachable), and claim
the controller with a buffered start (tmp/orca/src/main/pty/rust-pty-host/pty-backend.ts:192-203).
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import hostwire as W
from .host import EXIT_ALREADY_RUNNING

log = logging.getLogger("pepo.pty")

START_TIMEOUT_S = 10.0
REQUEST_TIMEOUT_S = 10.0
WRITE_CHUNK = 1024 * 1024
# never hand the daemon's own identity to the host (it passes each child its own env anyway)
_STRIP_ENV = (
    "TMUX",
    "TMUX_PANE",
    "PEPO_CALLER",
    "PEPO_CALLER_TOKEN",
    "PEPO_TERMINAL_ID",
    "PEPO_WORKTREE_ID",
    "PEPO_AGENT_SESSION_ID",
)


class HostGone(ConnectionError):
    """The host connection closed (host exited or was retiring)."""


class HostStartError(RuntimeError):
    pass


class HostError(RuntimeError):
    def __init__(self, message: str, errno_: int | None = None):
        super().__init__(message)
        self.errno = errno_


def _tail(path: Path, n: int = 10) -> str:
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-n:])
    except OSError:
        return ""


def start_host_process(sock: Path, lock: Path, log_path: Path, cwd: Path) -> subprocess.Popen:
    """`python -m pepo.pty.host` in its own session, so it outlives the daemon (orca:
    tmp/orca/src/main/daemon/launch/daemon-launched-child-spawn.ts:137-142, detached child with a
    durable cwd)."""
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as out:
        proc = subprocess.Popen(
            [sys.executable, "-m", "pepo.pty.host", "--socket", str(sock), "--lock", str(lock)],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            cwd=str(cwd),
            env=env,
            start_new_session=True,
            close_fds=True,
        )
    # reap it if it exits while we live, so no zombie stays (it is our child until we exit)
    threading.Thread(target=proc.wait, name="pepo-ptyhost-reaper", daemon=True).start()
    return proc


async def open_host(
    sock: Path, lock: Path, log_path: Path, cwd: Path, *, start: bool, timeout: float = 0
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
    """Connect to the host; start one first when `start` and nothing answers. None when nothing
    answers and `start` is False."""
    loop = asyncio.get_running_loop()
    timeout = timeout or START_TIMEOUT_S
    deadline = loop.time() + timeout
    proc: subprocess.Popen | None = None
    while True:
        try:
            return await asyncio.open_unix_connection(str(sock), limit=W.MAX_FRAME)
        except (FileNotFoundError, ConnectionRefusedError):
            if not start:
                return None
        rc = proc.poll() if proc is not None else None
        if proc is None or rc == EXIT_ALREADY_RUNNING:
            # none started yet, or a retiring host still holds the lock: (re)try
            proc = await asyncio.to_thread(start_host_process, sock, lock, log_path, cwd)
        elif rc is not None:
            raise HostStartError(f"pty host exited with code {rc}\n{_tail(log_path)}".rstrip())
        if loop.time() > deadline:
            raise HostStartError(f"pty host did not answer on {sock} within {timeout:.0f}s")
        await asyncio.sleep(0.02)


class HostClient:
    """One controller connection. Data and exit events go to the callbacks, in stream order."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        on_data: Callable[[str, bytes], None],
        on_exit: Callable[[str, int | None], None],
        on_lost: Callable[[HostClient], None],
    ):
        self.reader, self.writer = reader, writer
        self.on_data, self.on_exit, self.on_lost = on_data, on_exit, on_lost
        self.closed = False
        self.pid: int | None = None
        self._intentional = False
        self._ids = itertools.count(1)
        self._waiting: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self.task = asyncio.get_running_loop().create_task(self._read_loop())

    async def _read_loop(self) -> None:
        buf = bytearray()
        try:
            while True:
                chunk = await self.reader.read(256 * 1024)
                if not chunk:
                    break
                buf += chunk
                for kind, payload in W.parse(buf):
                    self._dispatch(kind, payload)
        except (ConnectionError, OSError, ValueError) as e:
            log.warning("pty host connection: %s", e)
        finally:
            self.closed = True
            for fut in self._waiting.values():
                if not fut.done():
                    fut.set_exception(HostGone("pty host went away"))
            self._waiting.clear()
            with contextlib.suppress(Exception):
                self.writer.close()
            if not self._intentional:
                try:
                    self.on_lost(self)
                except Exception:
                    log.exception("pty host loss handling failed")

    def _dispatch(self, kind: int, payload: bytes) -> None:
        try:
            if kind == W.EVT_DATA:
                tid, data = W.split_data(payload)
                self.on_data(tid, data)
            elif kind == W.EVT_JSON:
                msg = json.loads(payload)
                if msg.get("event") == "exit":
                    self.on_exit(str(msg.get("tid")), msg.get("code"))
                    return
                fut = self._waiting.pop(msg.get("id"), None)
                if fut is not None and not fut.done():
                    fut.set_result(msg)
        except Exception:
            log.exception("pty host frame handling failed")

    async def request(self, op: str, timeout: float = REQUEST_TIMEOUT_S, **params: Any) -> dict:
        if self.closed:
            raise HostGone("pty host is not connected")
        rid = next(self._ids)
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._waiting[rid] = fut
        self.writer.write(W.encode_json(W.CMD_JSON, {"id": rid, "op": op, **params}))
        try:
            msg = await asyncio.wait_for(fut, timeout)
        finally:
            self._waiting.pop(rid, None)
        if "error" in msg:
            raise HostError(str(msg["error"]), msg.get("errno"))
        return msg

    def notify(self, op: str, **params: Any) -> None:
        """Fire and forget (resize, signal, forget): stream order keeps it right."""
        if not self.closed:
            self.writer.write(W.encode_json(W.CMD_JSON, {"id": None, "op": op, **params}))

    def write(self, tid: str, data: bytes) -> None:
        if self.closed:
            return
        for i in range(0, len(data), WRITE_CHUNK):
            self.writer.write(W.encode_data(W.CMD_WRITE, tid, data[i : i + WRITE_CHUNK]))

    async def close(self) -> None:
        """Leave the host running (its terminals keep going, their output is buffered)."""
        self._intentional = True
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.writer.drain(), 2.0)
        with contextlib.suppress(Exception):
            self.writer.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.task, 2.0)


class HostPty:
    """PtySession.pty for a terminal that lives in the host."""

    def __init__(self, client: HostClient, tid: str, pid: int | None):
        self.client = client
        self.tid = tid
        self.pid = pid

    @classmethod
    async def spawn(
        cls, client: HostClient, session: Any, argv: list[str], cwd: str, env: dict[str, str]
    ) -> HostPty:
        # Set before the request: output (and query replies to write back) can follow the
        # spawn reply before this coroutine resumes.
        pty = cls(client, session.id, None)
        session.pty = pty
        try:
            res = await client.request(
                "spawn",
                tid=session.id,
                argv=argv,
                cwd=cwd,
                env=env,
                cols=session.cols,
                rows=session.rows,
            )
        except HostError as e:
            session.pty = None
            raise OSError(e.errno or 0, str(e)) from e
        except BaseException:
            session.pty = None
            raise
        pty.pid = res.get("pid")
        return pty

    def write(self, data: bytes) -> None:
        self.client.write(self.tid, data)

    def set_size(self, cols: int, rows: int) -> None:
        self.client.notify("resize", tid=self.tid, cols=cols, rows=rows)

    def signal(self, sig: int) -> None:
        self.client.notify("signal", tid=self.tid, sig=int(sig))

    def close(self) -> None:
        pass  # the host closes the master; the manager sends `forget` after the exit
