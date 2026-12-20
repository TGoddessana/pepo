"""A minimal socket server over FakeDaemon for lane C tests: NDJSON JSON-RPC, system.hello binds
the caller, and handlers returning runtime.StreamTakeover take the connection over exactly as
documented (response line, then run(reader, writer) with no await in between).

DaemonThread runs the same thing on its own event loop in a thread, for blocking tests (pexpect).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import threading
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from pepo.contracts import rpc
from pepo.contracts.runtime import CallContext, StreamTakeover, registered_handlers
from pepo.contracts.testing import FakeDaemon


def _dump(res: Any) -> Any:
    if isinstance(res, BaseModel):
        return res.model_dump(mode="json")
    return res


class MiniServer:
    def __init__(self, daemon: FakeDaemon, path: Path):
        self.daemon = daemon
        self.path = path
        self.server: asyncio.base_events.Server | None = None
        self.calls: list[tuple[str, str]] = []  # (caller, method)

    async def start(self) -> MiniServer:
        self.server = await asyncio.start_unix_server(
            self._handle, path=str(self.path), limit=64 * 1024 * 1024
        )
        return self

    async def close(self) -> None:
        if self.server:
            self.server.close()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        caller = "owner"
        try:
            while line := await reader.readline():
                msg = json.loads(line)
                rid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
                self.calls.append((caller, method))
                try:
                    if method == "system.hello":
                        caller = params.get("caller") or "owner"
                        res: Any = {
                            "daemon_version": "test",
                            "contract_version": rpc.CONTRACT_VERSION,
                            "pid": os.getpid(),
                            "caller": caller,
                        }
                    else:
                        handler = registered_handlers().get(method)
                        if handler is None:
                            raise rpc.RpcError(rpc.ErrorCode.METHOD_NOT_FOUND, method)
                        pm, _ = rpc.METHODS[method]
                        try:
                            p = pm.model_validate(params)
                        except ValidationError as e:
                            raise rpc.RpcError(rpc.ErrorCode.INVALID_PARAMS, str(e)) from e
                        res = await handler(CallContext(self.daemon, caller, "mini"), p)
                    if isinstance(res, StreamTakeover):
                        writer.write(json.dumps(rpc.make_result(rid, _dump(res.result))).encode())
                        writer.write(b"\n")
                        await res.run(reader, writer)
                        return
                    out = rpc.make_result(rid, _dump(res))
                except rpc.RpcError as e:
                    out = rpc.make_error(rid, e)
                writer.write(json.dumps(out).encode() + b"\n")
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()


def short_socket_dir() -> Path:
    # AF_UNIX paths are limited to ~104 bytes on macOS; pytest's tmp_path is often longer.
    return Path(tempfile.mkdtemp(prefix="pc-"))


class DaemonThread:
    """FakeDaemon + MiniServer on an event loop in a background thread."""

    def __init__(self, root: Path, modules: tuple[str, ...] = ("pty",), services=None):
        self.root = root
        self.modules = modules
        self.extra_services = services or {}
        self.sockdir = short_socket_dir()
        self.socket = self.sockdir / "s.sock"
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.daemon: FakeDaemon | None = None
        self.server: MiniServer | None = None

    def __enter__(self) -> DaemonThread:
        os.environ["PEPO_SOCKET"] = str(self.socket)
        self.thread.start()
        self.run(self._start())
        return self

    async def _start(self) -> None:
        self.daemon = FakeDaemon.open(self.root)
        for name, svc in self.extra_services.items():
            self.daemon.register_service(name, svc)
        await self.daemon.setup_modules(*self.modules)
        self.server = await MiniServer(self.daemon, self.socket).start()

    async def _stop(self) -> None:
        assert self.daemon
        if self.daemon.has_service("pty"):
            await self.daemon.service("pty").shutdown()
        if self.server:
            await self.server.close()

    def run(self, coro: Coroutine[Any, Any, Any], timeout: float = 20) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def __exit__(self, *exc: object) -> None:
        try:
            self.run(self._stop())
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(5)
            os.environ.pop("PEPO_SOCKET", None)
            shutil.rmtree(self.sockdir, ignore_errors=True)
