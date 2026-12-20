"""The pepo daemon: NDJSON JSON-RPC 2.0 over a Unix socket (contracts/rpc.py docstring).

    d = Daemon(PepoPaths.from_env())
    await d.start()          # lock, store, domain setup, bind socket
    ...                      # serve until d.request_stop() / SIGTERM
    await d.stop()

Per connection: requests run concurrently (one task each), except system.* which run inline in
the read loop so `hello` binds the caller before any later request on the same connection.
Everything the daemon sends goes through a bounded queue drained by one writer task; a client that
lets its queue overflow is dropped, so a slow reader never blocks publish() or other clients.

A handler may return runtime.StreamTakeover (terminal.attach). The request task does not write the
response; it hands the takeover to the read loop, which stops reading, flushes the queue, writes
the response line and, with no await in between, awaits `run(reader, writer)`. The connection
is closed when `run` returns.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import itertools
import json
import logging
import os
import sqlite3
import threading
from collections import deque
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

from pydantic import BaseModel, ValidationError
from pydantic_core import to_jsonable_python

from pepo.contracts import rpc
from pepo.contracts.ids import now_ms
from pepo.contracts.paths import PepoPaths
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import (
    SETUP_ORDER,
    CallContext,
    Handler,
    StreamTakeover,
    registered_handlers,
)
from pepo.store import Store

from .callers import verify_caller
from .process import InstanceLock, bind_socket

log = logging.getLogger("pepo.daemon")

LINE_LIMIT = 64 * 1024 * 1024  # same as pepo.client.LIMIT
DEFAULT_QUEUE_MAX = 4096  # outgoing messages per connection before it is dropped
FLUSH_TIMEOUT_S = 5.0

MethodSpec = tuple[type[BaseModel], type[BaseModel]]


def daemon_version() -> str:
    try:
        from importlib.metadata import version

        return version("pepo")
    except Exception:
        return "0.0.0"


def setup_order() -> list[str]:
    """SETUP_ORDER, with store/notify/attention first even if the contract list changes, because
    lanes call daemon.service("attention").add_source() in their own setup()."""
    early = [n for n in ("store", "notify", "attention") if n in SETUP_ORDER]
    return early + [n for n in SETUP_ORDER if n not in early]


def load_domain_modules(names: list[str] | None = None) -> list[tuple[str, ModuleType]]:
    """Import pepo.<name>.rpc for each name in setup order (names=None: all of SETUP_ORDER).

    A missing module means that lane is absent: skipped quietly. An ImportError raised from
    inside a module that exists is a bug and propagates.
    """
    wanted = setup_order() if names is None else [n for n in setup_order() if n in names]
    if names is not None:
        wanted += [n for n in names if n not in wanted]  # extra names, e.g. test packages
    out: list[tuple[str, ModuleType]] = []
    for name in wanted:
        modname = f"pepo.{name}.rpc"
        try:
            mod = importlib.import_module(modname)
        except ModuleNotFoundError as e:
            if e.name in (modname, f"pepo.{name}"):
                log.debug("domain %s absent (%s not found)", name, modname)
                continue
            raise
        out.append((name, mod))
    return out


def jsonable(result: Any, result_model: type[BaseModel] | None = None) -> Any:
    if isinstance(result, BaseModel):
        return result.model_dump(mode="json")
    if result is None and result_model is rpc.Ok:
        return {"ok": True}
    return to_jsonable_python(result)


def _line(msg: dict[str, Any]) -> bytes:
    return json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


class Connection:
    def __init__(
        self,
        daemon: Daemon,
        conn_id: str,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        queue_max: int,
    ):
        self.daemon = daemon
        self.id = conn_id
        self.reader = reader
        self.writer = writer
        self.caller = "owner"
        self.client: str | None = None
        self.subs: set[str] = set()
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=queue_max)
        self.closed = False
        self.taken_over = False
        self.takeover: asyncio.Future[tuple[Any, StreamTakeover]] = (
            asyncio.get_running_loop().create_future()
        )
        self.inflight: set[asyncio.Task[None]] = set()
        self.writer_task: asyncio.Task[None] | None = None
        self.serve_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------ outgoing

    def wants(self, topic: str) -> bool:
        if not self.subs:
            return False
        if "*" in self.subs or topic in self.subs:
            return True
        return any(s.endswith(".*") and topic.startswith(s[:-1]) for s in self.subs)

    def send_line(self, data: bytes) -> bool:
        if self.closed or self.taken_over:
            return False
        try:
            self.queue.put_nowait(data)
        except asyncio.QueueFull:
            self.daemon.drop(self, f"outgoing queue full ({self.queue.maxsize} messages)")
            return False
        return True

    def send(self, msg: dict[str, Any]) -> bool:
        return self.send_line(_line(msg))

    def reply(self, req_id: Any, result: Any) -> None:
        self.send(rpc.make_result(req_id, result))

    def reply_error(self, req_id: Any, err: RpcError) -> None:
        self.send(rpc.make_error(req_id, err))

    async def _write_loop(self) -> None:
        try:
            while True:
                data = await self.queue.get()
                if data is None:
                    break
                self.writer.write(data)
                # Batch whatever else is queued into one drain.
                stop = False
                while not self.queue.empty():
                    more = self.queue.get_nowait()
                    if more is None:
                        stop = True
                        break
                    self.writer.write(more)
                await self.writer.drain()
                if stop:
                    break
        except (ConnectionError, OSError) as e:
            log.debug("conn %s write failed: %s", self.id, e)
            self.closed = True

    async def _stop_writer(self) -> None:
        """Let the writer flush what is queued, then stop it."""
        task = self.writer_task
        if task is None or task.done():
            return
        try:
            self.queue.put_nowait(None)
        except asyncio.QueueFull:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.queue.put(None), FLUSH_TIMEOUT_S)
        try:
            await asyncio.wait_for(asyncio.shield(task), FLUSH_TIMEOUT_S)
        except TimeoutError:
            task.cancel()

    # ------------------------------------------------------------ incoming

    async def serve(self) -> None:
        self.writer_task = asyncio.create_task(self._write_loop())
        read_task: asyncio.Task[bytes] | None = None
        try:
            while not self.closed:
                read_task = asyncio.create_task(self.reader.readline())
                await asyncio.wait({read_task, self.takeover}, return_when=asyncio.FIRST_COMPLETED)
                if self.takeover.done():
                    await self._cancel_read(read_task)
                    read_task = None
                    req_id, tk = self.takeover.result()
                    await self._run_takeover(req_id, tk)
                    return
                try:
                    line = read_task.result()
                except (ValueError, asyncio.LimitOverrunError):
                    self.reply_error(None, RpcError(ErrorCode.PARSE_ERROR, "line too long"))
                    break
                except (ConnectionError, OSError):
                    break
                finally:
                    read_task = None
                if not line:
                    # EOF: finish what the client asked for, then flush and close.
                    if self.inflight:
                        await asyncio.wait(set(self.inflight))
                    if self.takeover.done():
                        continue  # a request turned into a takeover meanwhile; loop handles it
                    break
                self._dispatch(line)
        finally:
            if read_task is not None:
                await self._cancel_read(read_task)
            await self._close()

    async def _cancel_read(self, task: asyncio.Task[bytes]) -> None:
        if not task.done():
            task.cancel()
        try:
            data = await task
        except (asyncio.CancelledError, Exception):
            return
        if data:
            log.warning("conn %s: bytes arrived before the takeover response; dropped", self.id)

    def _dispatch(self, raw: bytes) -> None:
        try:
            msg = json.loads(raw)
        except ValueError as e:
            self.reply_error(None, RpcError(ErrorCode.PARSE_ERROR, f"parse error: {e}"))
            return
        if not isinstance(msg, dict) or not isinstance(msg.get("method"), str):
            self.reply_error(
                msg.get("id") if isinstance(msg, dict) else None,
                RpcError(ErrorCode.INVALID_REQUEST, "invalid request"),
            )
            return
        method: str = msg["method"]
        if method in self.daemon.system_methods:
            self._run_system(msg)
            return
        task = asyncio.create_task(self._handle(msg))
        self.inflight.add(task)
        task.add_done_callback(self.inflight.discard)

    def _validate(self, msg: dict[str, Any]) -> tuple[Handler, Any, MethodSpec]:
        method = msg["method"]
        spec = self.daemon.methods.get(method)
        handler = self.daemon.handlers.get(method)
        if spec is None or handler is None:
            why = "unknown method" if spec is None else "method not available (lane not loaded)"
            raise RpcError(ErrorCode.METHOD_NOT_FOUND, f"{why}: {method}", {"method": method})
        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise RpcError(ErrorCode.INVALID_PARAMS, "params must be an object")
        try:
            p = spec[0].model_validate(params)
        except ValidationError as e:
            raise RpcError(
                ErrorCode.INVALID_PARAMS,
                f"invalid params for {method}",
                {"errors": json.loads(e.json(include_url=False))},
            ) from None
        return handler, p, spec

    def _call_context(self) -> CallContext:
        return CallContext(
            daemon=self.daemon,
            caller=self.caller,
            conn_id=self.id,
            client=self.client or "cli",
            extra={"client_gone": self.client_gone},
        )

    def client_gone(self) -> bool:
        """The client hung up. What it asked for still finishes (serve), but a call that only
        waits, like `check --wait`, must not hand anything to nobody."""
        return self.closed or self.reader.at_eof()

    def _run_system(self, msg: dict[str, Any]) -> None:
        has_id = "id" in msg
        req_id = msg.get("id")
        try:
            _, p, spec = self._validate_system(msg)
            res = self.daemon.system_methods[msg["method"]](self, p)
        except RpcError as e:
            if has_id:
                self.reply_error(req_id, e)
            return
        except Exception as e:
            log.exception("system method %s failed", msg["method"])
            if has_id:
                self.reply_error(req_id, RpcError(ErrorCode.INTERNAL, f"internal error: {e!r}"))
            return
        if has_id:
            self.reply(req_id, jsonable(res, spec[1]))

    def _validate_system(self, msg: dict[str, Any]) -> tuple[None, Any, MethodSpec]:
        method = msg["method"]
        spec = self.daemon.methods[method]
        params = msg.get("params") or {}
        if not isinstance(params, dict):
            raise RpcError(ErrorCode.INVALID_PARAMS, "params must be an object")
        try:
            return None, spec[0].model_validate(params), spec
        except ValidationError as e:
            raise RpcError(
                ErrorCode.INVALID_PARAMS,
                f"invalid params for {method}",
                {"errors": json.loads(e.json(include_url=False))},
            ) from None

    async def _handle(self, msg: dict[str, Any]) -> None:
        has_id = "id" in msg
        req_id = msg.get("id")
        method = msg["method"]
        try:
            handler, p, spec = self._validate(msg)
            res = await handler(self._call_context(), p)
            if isinstance(res, StreamTakeover):
                if not has_id or self.takeover.done():
                    raise RpcError(ErrorCode.BAD_STATE, "connection already taken over")
                self.takeover.set_result((req_id, res))
                return
            payload = jsonable(res, spec[1])
        except RpcError as e:
            if has_id:
                self.reply_error(req_id, e)
            return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("handler %s failed (conn %s, caller %s)", method, self.id, self.caller)
            if has_id:
                self.reply_error(
                    req_id,
                    RpcError(
                        ErrorCode.INTERNAL,
                        f"internal error in {method}: {type(e).__name__}: {e}",
                    ),
                )
            return
        if has_id:
            self.reply(req_id, payload)

    async def _run_takeover(self, req_id: Any, tk: StreamTakeover) -> None:
        self.taken_over = True  # events and late replies are no longer queued
        await self._stop_writer()
        try:
            payload = jsonable(tk.result)
            self.writer.write(_line(rpc.make_result(req_id, payload)))
            # No await between the response line and run(): run registers its client in its
            # first synchronous step (P0 S1 bug 6).
            await tk.run(self.reader, self.writer)
        except (ConnectionError, OSError) as e:
            log.debug("conn %s takeover ended: %s", self.id, e)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("stream takeover failed on conn %s", self.id)

    async def _close(self) -> None:
        if not self.closed:
            await self._stop_writer()
        self.closed = True
        if self.writer_task and not self.writer_task.done():
            self.writer_task.cancel()
        with contextlib.suppress(Exception):
            self.writer.close()
        self.daemon._forget(self)

    def abort(self) -> None:
        """Hard close: used for slow clients and daemon stop."""
        self.closed = True
        transport = self.writer.transport
        if transport is not None:
            transport.abort()
        if self.writer_task and not self.writer_task.done():
            self.writer_task.cancel()


class Daemon:
    """runtime.DaemonContext implementation and the socket server."""

    def __init__(
        self,
        paths: PepoPaths | None = None,
        *,
        socket_path: Path | None = None,
        modules: list[str] | None = None,
        extra_handlers: dict[str, Handler] | None = None,
        extra_methods: dict[str, MethodSpec] | None = None,
        queue_max: int = DEFAULT_QUEUE_MAX,
    ):
        self.paths = paths or PepoPaths.from_env()
        self.socket_path = socket_path or self.paths.socket
        self.modules = modules
        self.queue_max = queue_max
        # True in the real daemon process (run_foreground): its stop leaves terminals running in
        # the pty host. In-process daemons (tests) end their terminals on stop.
        self.keep_terminals = False
        self.started_at = now_ms()
        self.version = daemon_version()
        self.store: Store = None  # type: ignore[assignment]  # set in start()
        self.services: dict[str, Any] = {}
        self._listeners: list[tuple[frozenset[str], Callable[[str, Any], None]]] = []
        self.seq = 0
        self.connections: dict[str, Connection] = {}
        self.recent_events: deque[tuple[str, int, Any]] = deque(maxlen=2000)
        self.methods: dict[str, MethodSpec] = {**rpc.METHODS, **(extra_methods or {})}
        self.handlers: dict[str, Handler] = {}
        self._extra_handlers = dict(extra_handlers or {})
        self.loaded: list[tuple[str, ModuleType]] = []
        self._setup_done: list[tuple[str, ModuleType]] = []
        self._ids = itertools.count(1)
        self._lock: InstanceLock | None = None
        self._server: asyncio.Server | None = None
        self._stop_event: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: int | None = None
        self._stopping = False
        self._stop_task: asyncio.Task[None] | None = None
        self.system_methods: dict[str, Callable[[Connection, Any], Any]] = {
            "system.hello": self._sys_hello,
            "system.status": self._sys_status,
            "system.subscribe": self._sys_subscribe,
            "system.unsubscribe": self._sys_unsubscribe,
            "system.shutdown": self._sys_shutdown,
        }
        self.system_methods = {k: v for k, v in self.system_methods.items() if k in self.methods}

    # ------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._loop_thread = threading.get_ident()
        self._stop_event = asyncio.Event()
        self.paths.ensure()
        self._lock = InstanceLock.acquire(self.paths, self.socket_path)
        try:
            self.store = Store.open(self.paths.db)
            self.loaded = load_domain_modules(self.modules)
            self.handlers = self._select_handlers()
            for name, mod in self.loaded:
                setup = getattr(mod, "setup", None)
                if setup is not None:
                    await setup(self)
                self._setup_done.append((name, mod))
            self._normalize_onboarding()
            sock = bind_socket(self.socket_path)
            self._server = await asyncio.start_unix_server(
                self._on_client, sock=sock, limit=LINE_LIMIT
            )
        except BaseException:
            await self._teardown()
            raise
        log.info(
            "pepo daemon %s pid %d on %s, domains: %s",
            self.version,
            os.getpid(),
            self.socket_path,
            ", ".join(n for n, _ in self.loaded) or "-",
        )

    def _normalize_onboarding(self) -> None:
        """v2.9: someone who used pepo before onboarding existed does not see it (docs/08 s7)."""
        from pepo.settings import normalize_onboarding

        try:
            normalize_onboarding(self.paths, self.store.conn)
        except Exception:
            log.warning("onboarding normalization failed", exc_info=True)

    def _select_handlers(self) -> dict[str, Handler]:
        allh = registered_handlers()
        if self.modules is not None:
            pkgs = tuple(f"pepo.{n}" for n, _ in self.loaded)

            def served(fn: Handler) -> bool:
                mod = getattr(fn, "__module__", "") or ""
                if not mod.startswith("pepo."):
                    return True  # test code
                return any(mod == p or mod.startswith(p + ".") for p in pkgs)

            allh = {m: h for m, h in allh.items() if served(h)}
        allh.update(self._extra_handlers)
        for m in self.system_methods:
            allh.pop(m, None)
        return allh

    def request_stop(self) -> None:
        """Start a graceful stop (signals, system.shutdown). Safe to call more than once."""
        if self._loop is None or self._stop_task is not None:
            return
        self._stop_task = self._loop.create_task(self._stop())

    async def wait_stopped(self) -> None:
        assert self._stop_event is not None
        await self._stop_event.wait()

    async def serve_forever(self) -> None:
        await self.start()
        try:
            await self.wait_stopped()
        finally:
            await self.stop()

    async def stop(self) -> None:
        if self._stop_task is None:
            assert self._loop is not None
            self._stop_task = self._loop.create_task(self._stop())
        await asyncio.shield(self._stop_task)

    async def _stop(self) -> None:
        self._stopping = True
        log.info("pepo daemon stopping")
        if self._server is not None:
            self._server.close()
        # Give queued replies (e.g. the system.shutdown Ok) a moment, then cut everyone.
        conns = list(self.connections.values())
        for c in conns:
            if not c.taken_over:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(c._stop_writer(), 1.0)
            c.abort()
        tasks = [c.serve_task for c in conns if c.serve_task is not None]
        for t in tasks:
            t.cancel()
        for c in conns:
            for t in list(c.inflight):
                t.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=2.0)
        if self._server is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 2.0)
        await self._teardown()
        if self._stop_event is not None:
            self._stop_event.set()
        log.info("pepo daemon stopped")

    async def _teardown(self) -> None:
        for name, mod in reversed(self._setup_done):
            shutdown = getattr(mod, "shutdown", None)
            if shutdown is None:
                continue
            try:
                await asyncio.wait_for(shutdown(self), 10.0)
            except Exception:
                log.exception("shutdown of domain %s failed", name)
        self._setup_done.clear()
        if self.store is not None:
            self.store.close()
        if self._lock is not None:
            with contextlib.suppress(OSError):
                if self._server is not None:
                    self.socket_path.unlink()
            self._lock.release()
            self._lock = None

    # ------------------------------------------------------------ connections

    async def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._stopping:
            writer.close()
            return
        conn = Connection(self, f"c{next(self._ids)}", reader, writer, self.queue_max)
        conn.serve_task = asyncio.current_task()
        self.connections[conn.id] = conn
        log.debug("conn %s open", conn.id)
        await conn.serve()

    def _forget(self, conn: Connection) -> None:
        if self.connections.pop(conn.id, None) is not None:
            log.debug("conn %s closed", conn.id)

    def drop(self, conn: Connection, reason: str) -> None:
        if conn.closed:
            return
        log.warning(
            "dropping conn %s (%s, caller %s): %s", conn.id, conn.client, conn.caller, reason
        )
        conn.abort()
        self._forget(conn)

    # ------------------------------------------------------------ DaemonContext

    def publish(self, topic: str, data: BaseModel | dict[str, Any]) -> None:
        """Push an event to subscribers. Never blocks; safe to call from other threads."""
        if self._loop_thread is not None and threading.get_ident() != self._loop_thread:
            assert self._loop is not None
            self._loop.call_soon_threadsafe(self.publish, topic, data)
            return
        payload = data.model_dump(mode="json") if isinstance(data, BaseModel) else jsonable(data)
        self.seq += 1
        seq = self.seq
        self.recent_events.append((topic, seq, payload))
        if topic not in rpc.TOPICS:
            log.debug("publish on a topic outside rpc.TOPICS: %s", topic)
        line: bytes | None = None
        for conn in list(self.connections.values()):
            if conn.wants(topic):
                if line is None:
                    line = _line(rpc.make_event(topic, seq, payload))
                conn.send_line(line)
        for topics, fn in list(self._listeners):
            if topic in topics or "*" in topics:
                try:
                    fn(topic, payload)
                except Exception:  # one bad listener must not break publish for the rest
                    log.exception("listener failed on %s", topic)

    def add_listener(self, topics: list[str], fn: Callable[[str, Any], None]) -> None:
        """In-process listeners (contracts 1.6 DaemonContext.add_listener)."""
        self._listeners.append((frozenset(topics), fn))

    def register_service(self, name: str, service: Any) -> None:
        if name in self.services and self.services[name] is not service:
            raise RuntimeError(f"service registered twice: {name}")
        self.services[name] = service

    def service(self, name: str) -> Any:
        return self.services[name]

    def has_service(self, name: str) -> bool:
        return name in self.services

    # helpers for tests
    def replace_service(self, name: str, service: Any) -> None:
        """Tests only: swap a real service for a fake after setup (lane tests written before the
        other lanes merged). Code that captured the old service object keeps it."""
        self.services[name] = service

    def events_of(self, topic: str) -> list[Any]:
        return [d for t, _, d in self.recent_events if t == topic]

    # ------------------------------------------------------------ system.*

    def _sys_hello(self, conn: Connection, p: rpc.HelloParams) -> rpc.HelloResult:
        conn.caller = verify_caller(self.store, p.caller, p.token)
        conn.client = p.client
        return rpc.HelloResult(
            daemon_version=self.version,
            contract_version=rpc.CONTRACT_VERSION,
            pid=os.getpid(),
            caller=conn.caller,
        )

    def _sys_status(self, conn: Connection, p: rpc.Empty) -> rpc.StatusResult:
        def count(sql: str) -> int:
            try:
                return int(self.store.conn.execute(sql).fetchone()[0])
            except sqlite3.Error:
                return 0

        needs = 0
        if self.has_service("attention"):
            needs = len(self.service("attention").entries)
        return rpc.StatusResult(
            pid=os.getpid(),
            uptime_ms=now_ms() - self.started_at,
            projects=count("SELECT COUNT(*) FROM projects"),
            terminals_running=count("SELECT COUNT(*) FROM terminals WHERE status='running'"),
            agents_working=count(
                "SELECT COUNT(*) FROM agent_sessions WHERE ended_at IS NULL AND state='working'"
            ),
            needs_you=needs,
        )

    def _sys_subscribe(self, conn: Connection, p: rpc.SubscribeParams) -> rpc.Ok:
        conn.subs.update(p.topics)
        return rpc.Ok()

    def _sys_unsubscribe(self, conn: Connection, p: rpc.SubscribeParams) -> rpc.Ok:
        conn.subs.difference_update(p.topics)
        return rpc.Ok()

    def _sys_shutdown(self, conn: Connection, p: rpc.Empty) -> rpc.Ok:
        if conn.caller != "owner":
            raise RpcError(ErrorCode.REFUSED, "only the owner can stop the daemon")
        log.info("shutdown requested by conn %s (%s)", conn.id, conn.client)
        # Reply first; stop() flushes queued replies before closing connections.
        assert self._loop is not None
        self._loop.call_soon(self.request_stop)
        return rpc.Ok()
