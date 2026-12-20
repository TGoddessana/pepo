"""JSON-RPC 2.0 with an agent process over its stdin and stdout, one JSON object per line.

Both `codex app-server` and every ACP agent speak this framing (Codex leaves the "jsonrpc" member
out, which is accepted here). The peer is symmetric: pepo sends requests and notifications, and the
agent sends its own (approval requests, session updates) to the two handlers.

orca's counterparts: tmp/orca/src/main/acp/transport/ (AcpJsonRpcPeer) and
tmp/orca/src/main/codex/app-server/codex-app-server-connection.ts. As there:
- a line that is not JSON is a diagnostic (agents print banners to stdout), never an error;
- a request the client does not know gets -32601 so the agent does not wait forever;
- when the process ends, every pending request fails with what it printed last on stderr.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

log = logging.getLogger("pepo.agents.stdio_rpc")

# One line may carry a whole file diff or a base64 image (orca caps a Codex frame at 64 MiB,
# codex-app-server-frame-size-error.ts).
LINE_LIMIT = 64 * 1024 * 1024
STDERR_TAIL_LINES = 40
METHOD_NOT_FOUND = -32601
INTERNAL_ERROR = -32603

RequestHandler = Callable[[str, Any], Awaitable[Any]]
NotificationHandler = Callable[[str, Any], Awaitable[None] | None]


class RpcFailure(Exception):
    """The agent answered a request with an error."""

    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data


class PeerClosed(Exception):
    """The agent's process ended (or its pipes closed) before it answered."""


class StdioPeer:
    def __init__(
        self,
        argv: list[str],
        *,
        cwd: str | None,
        env: dict[str, str] | None,
        on_request: RequestHandler,
        on_notification: NotificationHandler,
        name: str = "agent",
        jsonrpc_member: bool = True,
    ):
        self.argv = argv
        self.cwd = cwd
        self.env = env
        self.name = name
        self._on_request = on_request
        self._on_notification = on_notification
        self._jsonrpc = jsonrpc_member
        self._proc: asyncio.subprocess.Process | None = None
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._next_id = 0
        self._tasks: set[asyncio.Task[Any]] = set()
        self._serving: dict[str, asyncio.Task[Any]] = {}  # the agent's requests being answered
        self._reader: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self.stderr_tail: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
        self.closed = asyncio.Event()
        self.close_reason: str | None = None

    # ------------------------------------------------------------------ process

    async def start(self) -> None:
        self._proc = await asyncio.create_subprocess_exec(
            *self.argv,
            cwd=self.cwd,
            env=self.env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=LINE_LIMIT,
            start_new_session=True,  # its own group: closing takes its tool processes too
        )
        self._reader = asyncio.create_task(self._read())
        self._stderr_task = asyncio.create_task(self._read_stderr())

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None and not self.closed.is_set()

    async def close(self, grace_s: float = 2.0) -> None:
        """End the process: close stdin (both protocols exit on EOF), then TERM, then KILL."""
        proc = self._proc
        if proc is None:
            return
        if proc.stdin is not None and not proc.stdin.is_closing():
            with contextlib.suppress(Exception):
                proc.stdin.close()
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), grace_s)
            except TimeoutError:
                self._signal(signal.SIGTERM)
                try:
                    await asyncio.wait_for(proc.wait(), grace_s)
                except TimeoutError:
                    self._signal(signal.SIGKILL)
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(proc.wait(), grace_s)
        for t in (self._reader, self._stderr_task):
            if t is not None and not t.done():
                t.cancel()
                with contextlib.suppress(BaseException):
                    await t
        for t in list(self._tasks):
            t.cancel()
        self._finish("closed")

    def _signal(self, sig: int) -> None:
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, sig)

    def _finish(self, reason: str) -> None:
        if self.closed.is_set():
            return
        self.close_reason = reason
        self.closed.set()
        err = PeerClosed(self.failure_text(reason))
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(err)
        self._pending.clear()

    def failure_text(self, reason: str | None = None) -> str:
        """What to tell a person: the reason and the last thing the agent printed on stderr."""
        tail = " ".join(line for line in self.stderr_tail if line)[-600:]
        head = reason or self.close_reason or "the agent process ended"
        return f"{self.name}: {head}" + (f" ({tail})" if tail else "")

    # ------------------------------------------------------------------ reading

    async def _read(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        reason = "the agent process ended"
        try:
            while True:
                try:
                    line = await proc.stdout.readline()
                except (asyncio.LimitOverrunError, ValueError):
                    reason = "sent a line longer than pepo reads"
                    break
                if not line:
                    break
                text = line.strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except ValueError:
                    log.debug("%s stdout: %s", self.name, text[:300])
                    continue
                if isinstance(msg, dict):
                    self._dispatch(msg)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # a broken pipe while reading
            reason = f"could not be read: {e}"
        code = proc.returncode
        if code is None:
            with contextlib.suppress(Exception):
                code = await asyncio.wait_for(proc.wait(), 1.0)
        if code not in (None, 0):
            reason = f"exited with code {code}"
        self._finish(reason)

    async def _read_stderr(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stderr is not None
        while True:
            try:
                line = await proc.stderr.readline()
            except (asyncio.LimitOverrunError, ValueError):
                continue
            if not line:
                return
            self.stderr_tail.append(line.decode(errors="replace").rstrip())

    def _dispatch(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        if isinstance(method, str):
            if "id" in msg and msg["id"] is not None:
                task = self._spawn(self._serve(msg["id"], method, msg.get("params")))
                key = str(msg["id"])
                self._serving[key] = task
                task.add_done_callback(lambda _t, key=key: self._serving.pop(key, None))
            else:
                self._spawn(self._notified(method, msg.get("params")))
            return
        rid = msg.get("id")
        fut = self._pending.pop(rid, None) if isinstance(rid, int) else None
        if fut is None or fut.done():
            return
        err = msg.get("error")
        if isinstance(err, dict):
            fut.set_exception(
                RpcFailure(int(err.get("code") or 0), str(err.get("message")), err.get("data"))
            )
        else:
            fut.set_result(msg.get("result"))

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def cancel_serving(self, request_id: Any) -> bool:
        """Stop answering one of the agent's requests (it says the request is settled)."""
        task = self._serving.get(str(request_id))
        if task is None or task.done():
            return False
        task.cancel()
        return True

    async def _serve(self, rid: Any, method: str, params: Any) -> None:
        try:
            result = await self._on_request(method, params)
        except RpcFailure as e:
            self._write({"id": rid, "error": {"code": e.code, "message": str(e)}})
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("%s: request %s failed", self.name, method, exc_info=True)
            self._write({"id": rid, "error": {"code": INTERNAL_ERROR, "message": str(e)}})
        else:
            self._write({"id": rid, "result": result if result is not None else {}})

    async def _notified(self, method: str, params: Any) -> None:
        try:
            r = self._on_notification(method, params)
            if asyncio.iscoroutine(r):
                await r
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("%s: notification %s failed", self.name, method, exc_info=True)

    # ------------------------------------------------------------------ writing

    def _write(self, msg: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdin.is_closing() or self.closed.is_set():
            return
        if self._jsonrpc:
            msg = {"jsonrpc": "2.0", **msg}
        try:
            proc.stdin.write(json.dumps(msg, ensure_ascii=False).encode() + b"\n")
        except Exception:  # the pipe closed under us: the reader reports it
            log.debug("%s: write failed", self.name, exc_info=True)

    async def request(self, method: str, params: Any = None, timeout: float | None = None) -> Any:
        if self.closed.is_set() or self._proc is None:
            raise PeerClosed(self.failure_text())
        self._next_id += 1
        rid = self._next_id
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        msg: dict[str, Any] = {"id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        self._write(msg)
        try:
            return await asyncio.wait_for(fut, timeout) if timeout else await fut
        except TimeoutError:
            self._pending.pop(rid, None)
            raise TimeoutError(f"{self.name}: no answer to {method} in {timeout:g} s") from None
        finally:
            self._pending.pop(rid, None)

    def notify(self, method: str, params: Any = None) -> None:
        msg: dict[str, Any] = {"method": method}
        if params is not None:
            msg["params"] = params
        self._write(msg)


def method_not_found(method: str) -> RpcFailure:
    return RpcFailure(METHOD_NOT_FOUND, f"pepo does not serve {method}")
