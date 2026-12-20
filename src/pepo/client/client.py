"""NDJSON JSON-RPC client. AsyncClient for the TUI (events via callback), SyncClient for the CLI."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import socket
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from pepo.contracts.paths import ENV_CALLER, ENV_CALLER_TOKEN, PepoPaths
from pepo.contracts.rpc import RpcError

EventCallback = Callable[[str, int, dict[str, Any]], Awaitable[None] | None]
LIMIT = 64 * 1024 * 1024
log = logging.getLogger("pepo.client")


class DaemonNotRunning(ConnectionError):
    pass


def _hello_params(client: str) -> dict[str, Any]:
    p: dict[str, Any] = {"client": client}
    if os.environ.get(ENV_CALLER):
        p["caller"] = os.environ[ENV_CALLER]
        p["token"] = os.environ.get(ENV_CALLER_TOKEN)
    return p


class AsyncClient:
    def __init__(self, socket_path: Path | None = None, client: str = "cli"):
        # "tui" counts as a person (CallContext.is_person): only the app says it, on purpose
        self.socket_path = socket_path or PepoPaths.from_env().socket
        self.client = client
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task[None] | None = None
        self._on_event: EventCallback | None = None
        self._on_close: Callable[[], Any] | None = None
        self._events: asyncio.Queue[tuple[str, int, dict[str, Any]] | None] | None = None
        self._event_task: asyncio.Task[None] | None = None
        self.hello: dict[str, Any] = {}

    async def connect(
        self,
        on_event: EventCallback | None = None,
        on_close: Callable[[], Any] | None = None,
    ) -> AsyncClient:
        """on_close() runs once when the connection drops (daemon stopped or crashed)."""
        try:
            self._reader, self._writer = await asyncio.open_unix_connection(
                str(self.socket_path), limit=LIMIT
            )
        except (FileNotFoundError, ConnectionRefusedError) as e:
            raise DaemonNotRunning(str(self.socket_path)) from e
        self._on_event = on_event
        self._on_close = on_close
        # Events run on their own task, in order. The read loop must never wait for an event
        # callback: a callback that calls the daemon (layout.set while handling terminal.changed)
        # needs the read loop to deliver its reply, or both wait forever.
        self._events = asyncio.Queue()
        self._event_task = asyncio.create_task(self._event_loop(self._events))
        self._task = asyncio.create_task(self._read_loop())
        self.hello = await self.call("system.hello", _hello_params(self.client))
        return self

    async def _read_loop(self) -> None:
        assert self._reader
        try:
            while line := await self._reader.readline():
                msg = json.loads(line)
                if "id" in msg and msg["id"] in self._pending:
                    fut = self._pending.pop(msg["id"])
                    if fut.done():
                        # the caller gave up on this call (its task was cancelled): the answer
                        # has nowhere to go, and must not end the read loop for everyone else
                        continue
                    if "error" in msg:
                        e = msg["error"]
                        fut.set_exception(RpcError(e["code"], e["message"], e.get("data")))
                    else:
                        fut.set_result(msg.get("result"))
                elif msg.get("method") == "event" and self._on_event and self._events:
                    p = msg["params"]
                    self._events.put_nowait((p["topic"], p["seq"], p["data"]))
        finally:
            if self._events is not None:
                self._events.put_nowait(None)  # the event task ends after what is queued
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(DaemonNotRunning("connection closed"))
            self._pending.clear()
            if self._on_close:
                cb, self._on_close = self._on_close, None
                r = cb()
                if asyncio.iscoroutine(r):
                    await r

    async def _event_loop(self, q: asyncio.Queue[tuple[str, int, dict[str, Any]] | None]) -> None:
        while (item := await q.get()) is not None:
            if self._on_event is None:
                continue
            try:
                r = self._on_event(*item)
                if asyncio.iscoroutine(r):
                    await r
            except Exception:  # one bad event must not stop the ones after it
                log.exception("event callback failed (%s)", item[0])

    async def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        assert self._writer, "connect() first"
        req_id = next(self._ids)
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        req = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
        self._writer.write(json.dumps(req).encode() + b"\n")
        try:
            await self._writer.drain()
            return await fut
        except asyncio.CancelledError:
            self._pending.pop(req_id, None)  # v2.13: a cancelled call leaves nothing behind
            raise

    async def subscribe(self, topics: list[str]) -> None:
        await self.call("system.subscribe", {"topics": topics})

    async def close(self) -> None:
        self._on_close = None  # a close we asked for is not a drop
        if self._writer:
            self._writer.close()
        if self._task:
            self._task.cancel()
        if self._event_task:
            self._event_task.cancel()


class SyncClient:
    """Blocking client for short CLI calls (one request per call, no events)."""

    def __init__(self, socket_path: Path | None = None, client: str = "cli", timeout: float = 30):
        self.socket_path = socket_path or PepoPaths.from_env().socket
        self.client = client
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._buf = b""
        self._ids = itertools.count(1)

    def __enter__(self) -> SyncClient:
        self.connect()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def connect(self) -> SyncClient:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        try:
            s.connect(str(self.socket_path))
        except (FileNotFoundError, ConnectionRefusedError) as e:
            raise DaemonNotRunning(str(self.socket_path)) from e
        self._sock = s
        self.call("system.hello", _hello_params(self.client))
        return self

    def _readline(self) -> bytes:
        assert self._sock
        while b"\n" not in self._buf:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise DaemonNotRunning("connection closed")
            self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        return line

    def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        assert self._sock
        req_id = next(self._ids)
        req = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
        self._sock.sendall(json.dumps(req).encode() + b"\n")
        while True:
            msg = json.loads(self._readline())
            if msg.get("id") != req_id:
                continue  # events or stray replies
            if "error" in msg:
                e = msg["error"]
                raise RpcError(e["code"], e["message"], e.get("data"))
            return msg.get("result")

    @property
    def sock(self) -> socket.socket:
        """The raw socket, for terminal.attach after its response (binary frames follow)."""
        assert self._sock
        return self._sock

    def take_buffer(self) -> bytes:
        b, self._buf = self._buf, b""
        return b

    def close(self) -> None:
        if self._sock:
            self._sock.close()
            self._sock = None
