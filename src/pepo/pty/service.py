"""service('pty'): terminals of the daemon (runtime.PtyService).

The PTYs live in the pty host (pepo.pty.host), a separate small process, so terminals outlive the
daemon (orca keeps its PTYs in a detached terminal host for the same reason:
tmp/orca/native/orca-terminal-host/README.md:11, "keeps PTY master FDs ... alive across JS daemon
upgrades"). The daemon keeps everything else: rows, the screen copy, the raw log, attach clients.

- daemon start (reattach): connect to the host if one runs, adopt the terminals it kept, rebuild
  their screen copy (saved screen, else raw log tail), take the output it buffered, then the exits
  that happened meanwhile (with their codes). Rows the host does not know are marked exited.
- daemon stop: with keep_on_stop (the real daemon process) save each screen and leave the host
  running; otherwise (tests, `pepo daemon stop --all` closes terminals first) end them.
- PEPO_PTY_HOST=0, or a host that cannot start: PTYs in this process, they die with it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import sqlite3
import time
from collections.abc import Callable
from typing import Any

from pepo.contracts import paths as P
from pepo.contracts.frames import (
    FRAME_DATA,
    FRAME_EXIT,
    FRAME_HISTORY,
    FRAME_RESIZE,
    read_frame,
    resize_payload,
)
from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.launchenv import apply_removed
from pepo.contracts.models import Terminal
from pepo.contracts.rpc import ErrorCode, RpcError, TerminalChangedEvent, TerminalSnapshot
from pepo.contracts.runtime import DaemonContext, StreamTakeover
from pepo.settings import read_settings

from . import hostwire as W
from .hostclient import HostClient, HostError, HostGone, HostPty, HostStartError, open_host
from .session import AttachedClient, PtySession
from .vt import HISTORY_LINES, dec_modes

log = logging.getLogger("pepo.pty")

ExitListener = Callable[[str, int | None], None]


def typed_facts(prev: tuple[float, bool] | None, data: bytes) -> tuple[float, bool]:
    """What a chunk of keys from a person does to (last typed at, unsent text pending). Text makes
    a draft; Enter, Ctrl+C and Ctrl+U end it; escape sequences (arrows, mouse and focus reports,
    a paste's brackets) and other control keys change nothing."""
    import re
    import time

    pending = prev[1] if prev else False
    plain = re.sub(rb"\x1b\[[0-9;?<>=]*[ -/]*[@-~]|\x1bO.|\x1b.", b"", data)
    for byte in plain:
        if byte in (0x0D, 0x0A, 0x03, 0x15):
            pending = False
        elif byte >= 0x20 and byte != 0x7F:
            pending = True
    return time.monotonic(), pending


def child_env(extra: dict[str, str]) -> dict[str, str]:
    """The daemon's env minus tmux markers, plus terminal settings and `extra`."""
    env = dict(os.environ)
    for k in ("TMUX", "TMUX_PANE"):
        env.pop(k, None)
    # never leak the daemon's own caller identity into a child
    for k in (P.ENV_CALLER, P.ENV_CALLER_TOKEN, P.ENV_AGENT_SESSION_ID, P.ENV_TERMINAL_ID):
        env.pop(k, None)
    env["TERM"] = "xterm-256color"
    env["COLORTERM"] = "truecolor"
    env.update(extra)
    # v2.14: variables this start asked to be left out (pepo.contracts.launchenv)
    return apply_removed(env)


class PtyManager:
    def __init__(self, daemon: DaemonContext):
        self._typed: dict[str, tuple[float, bool]] = {}  # v2.14: input_facts
        self.daemon = daemon
        self.sessions: dict[str, PtySession] = {}
        self._last_bell: dict[str, float] = {}
        self.log_dir = daemon.paths.logs / "terminals"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._exit_listeners: list[ExitListener] = []
        self.client_queue_bytes: int | None = None  # tests shrink it
        self.use_host = os.environ.get("PEPO_PTY_HOST", "1") != "0"
        # The real daemon process sets daemon.keep_terminals: its stop leaves terminals running.
        self.keep_on_stop = bool(getattr(daemon, "keep_terminals", False))
        self.host: HostClient | None = None
        self._host_lock = asyncio.Lock()
        self.host_socket = W.host_socket(daemon.paths.socket)
        self.host_lock = W.host_lockfile(daemon.paths.socket)
        self.host_log = daemon.paths.logs / "ptyhost.log"

    # ------------------------------------------------------------------ store

    @property
    def conn(self) -> sqlite3.Connection:
        return self.daemon.store.conn

    def recover(self) -> int:
        """Mark terminals left running by a previous daemon as exited (their PTYs died with it)."""
        with self.daemon.store.tx() as c:
            cur = c.execute(
                "UPDATE terminals SET status='exited', exited_at=? WHERE status='running'",
                (now_ms(),),
            )
            return cur.rowcount

    # ------------------------------------------------------------------ pty host

    async def reattach(self) -> int:
        """Daemon start: adopt what the pty host kept. Returns how many terminals were adopted."""
        if not self.use_host:
            self.recover()
            return 0
        try:
            client = await self._attach_host(start=False)
        except (HostStartError, HostError, OSError) as e:
            log.warning("pty host did not answer (%s): its terminals are lost", e)
            client = None
        if client is None:
            self.recover()
            return 0
        return sum(1 for s in self.sessions.values() if s.status == "running")

    async def _host_for_spawn(self) -> HostClient | None:
        if not self.use_host:
            return None
        if self.host is not None and not self.host.closed:
            return self.host
        try:
            return await self._attach_host(start=True)
        except (HostStartError, HostError, OSError) as e:
            log.warning("pty host unavailable, the terminal runs inside the daemon: %s", e)
            return None

    async def _attach_host(self, *, start: bool) -> HostClient | None:
        """Connect (starting the host when `start`), claim the controller, adopt, resume."""
        async with self._host_lock:
            if self.host is not None and not self.host.closed:
                return self.host
            for _ in range(2):
                pair = await open_host(
                    self.host_socket,
                    self.host_lock,
                    self.host_log,
                    self.daemon.paths.home,
                    start=start,
                )
                if pair is None:
                    return None
                client = HostClient(
                    *pair, on_data=self._host_data, on_exit=self._host_exit, on_lost=self._host_lost
                )
                hello = await client.request("hello", protocol=W.HOST_PROTOCOL, buffered=True)
                if hello.get("protocol") == W.HOST_PROTOCOL:
                    break
                # orca versions its host protocol too (tmp/orca/src/main/pty/rust-pty-host/
                # rust-pty-host-endpoint.ts:55, pty-host-v1.sock). pepo keeps one name and retires
                # an incompatible host through the two ops that never change shape.
                log.warning(
                    "pty host %s speaks protocol %s (this daemon %s): ending its %d terminal(s)",
                    hello.get("pid"),
                    hello.get("protocol"),
                    W.HOST_PROTOCOL,
                    len(hello.get("sessions") or []),
                )
                with contextlib.suppress(HostError, OSError):
                    await client.request("shutdown", kill=True)
                await client.close()
                await asyncio.sleep(0.2)
            else:
                return None
            client.pid = hello.get("pid")
            self.host = client
            adopted, nudge = self._adopt(client, hello.get("sessions") or [])
            await client.request("resume")  # buffered output and exits arrive before this reply
            for s in nudge:
                if s.status == "running":
                    asyncio.get_running_loop().create_task(s.nudge())
            if adopted:
                log.info("pty host %s: %d terminal(s) adopted", client.pid, adopted)
            return client

    def _adopt(
        self, client: HostClient, infos: list[dict[str, Any]]
    ) -> tuple[int, list[PtySession]]:
        """Sessions for the host's terminals that this daemon shows as running. Returns how many
        were adopted and those whose screen copy may be off (to nudge)."""
        running = {
            r["id"]: r for r in self.conn.execute("SELECT * FROM terminals WHERE status='running'")
        }
        adopted = 0
        nudge: list[PtySession] = []
        seen: set[str] = set()
        for info in infos:
            tid = str(info.get("tid"))
            seen.add(tid)
            if tid not in running or tid in self.sessions:
                # not a terminal this daemon shows as running: end it, collect the exit
                if info.get("alive"):
                    client.notify("signal", tid=tid, sig=int(signal.SIGHUP))
                else:
                    client.notify("forget", tid=tid)
                continue
            s = PtySession(
                tid,
                cols=int(info.get("cols") or 80),
                rows=int(info.get("rows") or 24),
                log_dir=self.log_dir,
                on_exit=self._session_exited,
                on_clients=self._clients_changed,
                history_lines=self.history_lines(),
            )
            if self.client_queue_bytes:
                s.client_queue_bytes = self.client_queue_bytes
            s.on_bell = self._bell
            s.adopt(HostPty(client, tid, info.get("pid")))
            how = s.restore_screen()
            if info.get("dropped"):
                log.info("%s: %s bytes of output dropped while no daemon ran", tid, info["dropped"])
            self.sessions[tid] = s
            adopted += 1
            with self.daemon.store.tx() as c:
                c.execute(
                    "UPDATE terminals SET pid=?, cols=?, rows=? WHERE id=?",
                    (s.pid, s.cols, s.rows, tid),
                )
            log.info("%s: adopted from the pty host (screen from %s)", tid, how)
            # an app repaints on SIGWINCH: do it where the screen copy may be off
            if how != "screen" or info.get("dropped"):
                nudge.append(s)
        gone = [tid for tid in running if tid not in seen and tid not in self.sessions]
        if gone:
            with self.daemon.store.tx() as c:
                c.executemany(
                    "UPDATE terminals SET status='exited', exited_at=? WHERE id=?",
                    [(now_ms(), tid) for tid in gone],
                )
        return adopted, nudge

    BELL_EVERY_S = 10.0  # a terminal that beeps in a loop notifies once in a while

    def _bell(self, s: PtySession) -> None:
        """v2.9 (docs/08 section 4): a bell from a terminal in the background becomes a
        notification when "Terminal bell" is on (pepo.notify.policy)."""
        from pepo.notify import policy

        now = time.monotonic()
        if now - self._last_bell.get(s.id, -1e9) < self.BELL_EVERY_S:
            return
        settings = policy.allow_bell(self.daemon, s.id)
        if settings is None or not self.daemon.has_service("notify"):
            return
        self._last_bell[s.id] = now
        try:
            title = self.get(s.id).title or "terminal"
        except Exception:
            title = "terminal"
        self.daemon.service("notify").desktop("pepo", f"Bell in {title}", settings.sound)

    def _host_data(self, tid: str, data: bytes) -> None:
        s = self.sessions.get(tid)
        if s is not None and s.status == "running" and isinstance(s.pty, HostPty):
            s._output(data)

    def _host_exit(self, tid: str, code: int | None) -> None:
        s = self.sessions.get(tid)
        if s is not None and s.status == "running" and isinstance(s.pty, HostPty):
            s._finalize(code)
        if self.host is not None:
            self.host.notify("forget", tid=tid)

    def _host_lost(self, client: HostClient) -> None:
        if client is not self.host:
            return
        self.host = None
        lost = [
            s
            for s in self.sessions.values()
            if s.status == "running" and isinstance(s.pty, HostPty) and s.pty.client is client
        ]
        if lost:
            log.error("pty host %s went away: %d terminal(s) lost", client.pid, len(lost))
        for s in lost:
            s._finalize(None)

    def host_info(self) -> dict[str, Any] | None:
        if self.host is None or self.host.closed:
            return None
        return {"pid": self.host.pid, "socket": str(self.host_socket)}

    def _row(self, terminal_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM terminals WHERE id=?", (terminal_id,)).fetchone()

    def to_model(self, row: sqlite3.Row) -> Terminal:
        s = self.sessions.get(row["id"])
        d = dict(row)
        d["argv"] = json.loads(d["argv"])
        d["attached_clients"] = len(s.clients) if s else 0
        if s:
            d["cols"], d["rows"] = s.cols, s.rows
        return Terminal.model_validate(d)

    def get(self, terminal_id: str) -> Terminal:
        row = self._row(terminal_id)
        if row is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"terminal not found: {terminal_id}")
        return self.to_model(row)

    def list(self, worktree_id: str | None = None, include_exited: bool = False) -> list[Terminal]:
        q = "SELECT * FROM terminals WHERE 1=1"
        args: list[Any] = []
        if worktree_id:
            q += " AND worktree_id=?"
            args.append(worktree_id)
        if not include_exited:
            q += " AND status='running'"
        q += " ORDER BY created_at"
        return [self.to_model(r) for r in self.conn.execute(q, args)]

    def _publish(self, terminal_id: str) -> None:
        row = self._row(terminal_id)
        if row is not None:
            self.daemon.publish(
                "terminal.changed", TerminalChangedEvent(terminal=self.to_model(row))
            )

    def add_exit_listener(self, fn: ExitListener) -> None:
        self._exit_listeners.append(fn)

    def session(self, terminal_id: str) -> PtySession:
        s = self.sessions.get(terminal_id)
        if s is None:
            if self._row(terminal_id) is None:
                raise RpcError(ErrorCode.NOT_FOUND, f"terminal not found: {terminal_id}")
            raise RpcError(
                ErrorCode.BAD_STATE, f"terminal {terminal_id} is not live (daemon restarted)"
            )
        return s

    def history_lines(self) -> int:
        """Lines of scrollback a new terminal keeps: Settings > Terminal > Scrollback rows, else
        pepo's own 5,000 (orca terminalScrollbackRows, default 5,000)."""
        rows = read_settings(self.daemon.paths).terminal_scrollback_rows
        return rows if rows else HISTORY_LINES

    # ------------------------------------------------------------------ PtyService

    async def create(
        self,
        *,
        argv: list[str],
        cwd: str,
        env: dict[str, str],
        cols: int,
        rows: int,
        title: str,
        worktree_id: str | None,
        kind: str = "shell",
        terminal_id: str | None = None,
        before_spawn: Callable[[str], None] | None = None,
    ) -> Terminal:
        """Spawn `argv` on a new PTY. `terminal_id` and `before_spawn(terminal_id)` (pepo lane C
        additions) let the agent service insert its row before the child can send a hook."""
        if not argv:
            raise RpcError(ErrorCode.INVALID_PARAMS, "empty argv")
        if not os.path.isdir(cwd):
            raise RpcError(ErrorCode.NOT_FOUND, f"cwd does not exist: {cwd}")
        tid = terminal_id or new_id("terminal")
        extra = {
            P.ENV_HOME: str(self.daemon.paths.home),
            P.ENV_SOCKET: str(self.daemon.paths.socket),
            P.ENV_TERMINAL_ID: tid,
        }
        if worktree_id:
            extra[P.ENV_WORKTREE_ID] = worktree_id
        extra.update(env)
        s = PtySession(
            tid,
            cols=cols,
            rows=rows,
            log_dir=self.log_dir,
            on_exit=self._session_exited,
            on_clients=self._clients_changed,
            history_lines=self.history_lines(),
        )
        if self.client_queue_bytes:
            s.client_queue_bytes = self.client_queue_bytes
        s.on_bell = self._bell
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT INTO terminals(id, worktree_id, kind, title, cwd, argv, cols, rows, status,"
                " created_at) VALUES (?,?,?,?,?,?,?,?, 'running', ?)",
                (tid, worktree_id, kind, title, cwd, json.dumps(argv), s.cols, s.rows, now_ms()),
            )
            if before_spawn:
                before_spawn(tid)
        self.sessions[tid] = s
        env_all = child_env(extra)
        try:
            host = await self._host_for_spawn()
            try:
                await s.spawn(argv, cwd, env_all, host)
            except HostGone:
                # the host retired (idle) just as we asked: start a fresh one, once
                await s.spawn(argv, cwd, env_all, await self._host_for_spawn())
        except OSError as e:
            del self.sessions[tid]
            with self.daemon.store.tx() as c:
                c.execute(
                    "UPDATE terminals SET status='exited', exit_code=127, exited_at=? WHERE id=?",
                    (now_ms(), tid),
                )
            s._finalized = True
            self._notify_exit(tid, 127)
            raise RpcError(ErrorCode.UNAVAILABLE, f"cannot start {argv[0]}: {e}") from e
        with self.daemon.store.tx() as c:
            c.execute("UPDATE terminals SET pid=? WHERE id=?", (s.pid, tid))
        self._publish(tid)
        return self.get(tid)

    def input_facts(self, terminal_id: str) -> tuple[float | None, bool]:
        """(when a person attached to this terminal last typed, on time.monotonic(); whether what
        they typed since their last Enter is still unsent). Only keys from an attached client
        count: terminal.send and pepo's own writes are not a person typing. v2.14, for mail typed
        into agents whose prompt pepo cannot read (orchestration/backends/hooked.py; orca keeps
        the same facts: readLastTypedInputAt, terminal-delivery-hold.ts:17-21)."""
        at, pending = self._typed.get(terminal_id, (None, False))
        return at, pending

    async def send(self, terminal_id: str, data: bytes) -> None:
        s = self.session(terminal_id)
        if s.status != "running":
            raise RpcError(ErrorCode.BAD_STATE, f"terminal {terminal_id} has exited")
        s.write(data)

    async def close(self, terminal_id: str) -> None:
        s = self.sessions.get(terminal_id)
        if s is None:
            self.get(terminal_id)  # NOT_FOUND when unknown; an old row is already exited
            return
        await s.terminate()

    def snapshot(self, terminal_id: str) -> TerminalSnapshot:
        s = self.session(terminal_id)
        scr = s.vt.screen
        return TerminalSnapshot(
            terminal_id=terminal_id,
            cols=s.cols,
            rows=s.rows,
            lines=s.vt.lines(),
            ansi=s.vt.render(),
            cursor=(scr.cursor.x, scr.cursor.y),
            alt_screen=scr.alt_screen,
            cursor_visible=not scr.cursor.hidden,
            modes=dec_modes(scr),
            kitty_flags=s.vt.filter.kitty_flags,
            modify_other_keys=s.vt.filter.modify_other_keys,
            title=getattr(scr, "title", "") or None,
        )

    def resize(self, terminal_id: str, cols: int, rows: int) -> None:
        s = self.session(terminal_id)
        if s.resize(cols, rows):
            with self.daemon.store.tx() as c:
                c.execute(
                    "UPDATE terminals SET cols=?, rows=? WHERE id=?", (s.cols, s.rows, terminal_id)
                )

    # ------------------------------------------------------------------ attach

    def attach(
        self, terminal_id: str, *, cols: int, rows: int, redraw: str, readonly: bool
    ) -> StreamTakeover:
        s = self.session(terminal_id)

        async def run(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            c = s.attach(writer, cols, rows, redraw, readonly)  # before the first await
            await self._serve(s, c, reader, redraw)

        return StreamTakeover(result={"ok": True}, run=run)

    async def _serve(
        self, s: PtySession, c: AttachedClient, reader: asyncio.StreamReader, redraw: str
    ) -> None:
        reader_task: asyncio.Task[None] | None = None
        try:
            if not c.closing:
                await s.settle_attach_size(c, redraw)
                self._store_size(s)
            reader_task = asyncio.create_task(self._read_client(s, c, reader))
            await asyncio.wait({reader_task, c.task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if reader_task and not reader_task.done():
                reader_task.cancel()
            if not c.task.done():
                if c.closing:  # exit frame queued: let it go out
                    try:
                        await asyncio.wait_for(asyncio.shield(c.task), 2)
                    except (TimeoutError, asyncio.CancelledError):
                        c.task.cancel()
                else:
                    c.task.cancel()
            s.detach(c)
            self._store_size(s)

    async def _read_client(
        self, s: PtySession, c: AttachedClient, reader: asyncio.StreamReader
    ) -> None:
        while True:
            try:
                f = await read_frame(reader)
            except (ConnectionError, ValueError):
                return
            if f is None:
                return
            kind, payload = f
            if kind == FRAME_DATA:
                if not c.readonly:
                    self._typed[s.id] = typed_facts(self._typed.get(s.id), payload)
                    s.write(payload)
            elif kind == FRAME_RESIZE:
                try:
                    cols, rows = resize_payload(payload)
                except (ValueError, KeyError, TypeError):
                    continue
                s.client_resized(c, cols, rows)
                self._store_size(s)
            elif kind == FRAME_HISTORY:
                try:
                    req = json.loads(payload or b"{}")
                except ValueError:
                    req = {}
                c.push_answer(s.history_answer(req if isinstance(req, dict) else {}))
            elif kind == FRAME_EXIT:
                return

    def _store_size(self, s: PtySession) -> None:
        if s.id in self.sessions and self._row(s.id) is not None:
            with self.daemon.store.tx() as c:
                c.execute("UPDATE terminals SET cols=?, rows=? WHERE id=?", (s.cols, s.rows, s.id))

    # ------------------------------------------------------------------ callbacks

    def _clients_changed(self, s: PtySession) -> None:
        self._publish(s.id)

    def _session_exited(self, s: PtySession) -> None:
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE terminals SET status='exited', exit_code=?, exited_at=? WHERE id=?",
                (s.exit_code, now_ms(), s.id),
            )
        self._publish(s.id)
        self._notify_exit(s.id, s.exit_code)

    def _notify_exit(self, terminal_id: str, exit_code: int | None) -> None:
        for fn in list(self._exit_listeners):
            try:
                fn(terminal_id, exit_code)
            except Exception:
                log.exception("terminal exit listener failed")

    async def shutdown(self, kill: bool | None = None) -> None:
        """Daemon stop. Terminals in the pty host keep running when keep_on_stop (and kill is not
        True): their screens are saved for the next daemon and the host buffers their output.
        Everything else ends here (in-process PTYs always do)."""
        keep = self.keep_on_stop if kill is None else not kill
        host = self.host if self.host is not None and not self.host.closed else None
        live = [s for s in self.sessions.values() if s.status == "running"]
        hosted = [s for s in live if isinstance(s.pty, HostPty)] if keep and host else []
        ending = [s for s in live if s not in hosted]
        for s in hosted:
            s.save_screen()
        await asyncio.gather(*(s.terminate(grace=1.0) for s in ending), return_exceptions=True)
        if host is not None:
            # nothing left to keep: let the host go now instead of after its idle time
            with contextlib.suppress(HostError, OSError):
                await host.request("shutdown", kill=not hosted, timeout=5)
            await host.close()
        self.host = None
        if hosted:
            log.info("%d terminal(s) keep running in the pty host", len(hosted))
