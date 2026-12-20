"""One terminal in the daemon: its screen copy, its byte log and its attached clients.

The PTY itself sits behind `self.pty`: hostclient.HostPty when the pty host (pepo.pty.host) owns
it, so it outlives the daemon, or LocalPty in this process (PEPO_PTY_HOST=0, or no host).

P0 S1 fixes carried here (spikes/s1/REPORT.md "Bugs found"):
- bytes go to clients before pyte sees them, and pyte errors never stop the PTY (bug 2),
- the attach snapshot and the client registration happen in one synchronous step (bug 6),
- the nudge resizes only the PTY, never the screen copy (bug 5),
- modes are tracked in stream order by vt.ByteFilter / VtScreen (bugs 1, 3, 4).
Per-client bounded queues: a client that falls behind loses its queued bytes and gets a fresh
snapshot instead (S1 "Not built").
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import fcntl
import json
import logging
import os
import signal
import struct
import termios
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pepo.contracts.frames import FRAME_DATA, FRAME_EXIT, FRAME_HISTORY, HISTORY_PAGE_MAX, encode

from .vt import HISTORY_LINES, QueryStripper, VtState

log = logging.getLogger("pepo.pty")

READ_CHUNK = 16 * 1024
NUDGE_DELAY = 0.06
LOG_MAX_BYTES = 8 * 1024 * 1024  # raw log rotates once at this size (current + .1)
CLIENT_QUEUE_BYTES = 1024 * 1024  # per client, beyond the transport's own buffer
RESTORE_TAIL_BYTES = 256 * 1024  # raw log replayed when no saved screen is usable


def _set_winsize(fd: int, cols: int, rows: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _child_setup() -> None:  # runs in the child after setsid (start_new_session=True)
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


class AttachedClient:
    """One attach stream. Output goes through a bounded queue drained by its own writer task."""

    def __init__(
        self,
        session: PtySession,
        writer: asyncio.StreamWriter,
        cols: int,
        rows: int,
        readonly: bool,
        max_queue: int,
    ):
        self.session = session
        self.writer = writer
        self.cols, self.rows = cols, rows
        self.readonly = readonly
        self.max_queue = max_queue
        self.queue: deque[bytes] = deque()
        self.queued = 0
        self.refreshes = 0  # times the queue was dropped for a fresh snapshot
        self.closing = False
        self.resized = False  # its attach changed the terminal size (no nudge needed then)
        self._wake = asyncio.Event()
        self.task: asyncio.Task[None] = asyncio.get_running_loop().create_task(self._pump())

    def push(self, frame: bytes) -> bool:
        """Queue a frame; False when the client is too far behind (caller sends a snapshot)."""
        if self.closing:
            return True
        if self.queued + len(frame) > self.max_queue and self.queue:
            return False
        self.queue.append(frame)
        self.queued += len(frame)
        self._wake.set()
        return True

    def push_answer(self, frame: bytes) -> None:
        """Queue an answer the client waits for (scrollback page) even past the queue limit:
        it is bounded by HISTORY_PAGE_MAX lines and dropping it would leave the client waiting."""
        if self.closing:
            return
        self.queue.append(frame)
        self.queued += len(frame)
        self._wake.set()

    def replace(self, frame: bytes) -> None:
        self.queue.clear()
        self.queue.append(frame)
        self.queued = len(frame)
        self.refreshes += 1
        self._wake.set()

    def finish(self, frame: bytes | None) -> None:
        """Send a last frame (exit) and end the stream once everything queued is written."""
        if frame is not None:
            self.queue.append(frame)
            self.queued += len(frame)
        self.closing = True
        self._wake.set()

    async def _pump(self) -> None:
        try:
            while True:
                await self._wake.wait()
                self._wake.clear()
                while self.queue:
                    f = self.queue.popleft()
                    self.queued -= len(f)
                    self.writer.write(f)
                    await self.writer.drain()
                if self.closing:
                    return
        except (ConnectionError, RuntimeError):
            return


class LocalPty:
    """A PTY owned by this process (PEPO_PTY_HOST=0, or the host could not start). Dies with the
    daemon, like every terminal did before pepo.pty.host."""

    def __init__(self, session: PtySession):
        self.session = session
        self.proc: asyncio.subprocess.Process | None = None
        self.pid: int | None = None
        self.fd: int | None = None
        self._out = bytearray()  # input waiting for the PTY to accept it
        self._writer_added = False
        self._reading = False

    async def spawn(self, argv: list[str], cwd: str, env: dict[str, str]) -> None:
        master, slave = os.openpty()
        try:
            _set_winsize(master, self.session.cols, self.session.rows)
            self.proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=cwd,
                env=env,
                start_new_session=True,
                preexec_fn=_child_setup,
            )
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        self.fd = master
        self.pid = self.proc.pid
        os.set_blocking(master, False)
        loop = asyncio.get_running_loop()
        loop.add_reader(master, self._on_readable)
        self._reading = True
        loop.create_task(self._wait_exit())

    async def _wait_exit(self) -> None:
        assert self.proc
        rc = await self.proc.wait()
        self._drain()
        self.session._finalize(128 - rc if rc < 0 else rc)  # killed by signal N -> 128+N

    def _stop_reading(self) -> None:
        if self._reading and self.fd is not None:
            asyncio.get_running_loop().remove_reader(self.fd)
            self._reading = False

    def _on_readable(self) -> None:
        assert self.fd is not None
        try:
            data = os.read(self.fd, READ_CHUNK)
        except BlockingIOError:
            return
        except OSError:  # EIO: every slave fd is closed
            data = b""
        if not data:
            self._stop_reading()
            return
        self.session._output(data)

    def _drain(self) -> None:
        """Read what the child wrote before it exited."""
        if self.fd is None:
            return
        for _ in range(256):
            try:
                data = os.read(self.fd, READ_CHUNK)
            except OSError:
                break
            if not data:
                break
            self.session._output(data)

    def close(self) -> None:
        self._stop_reading()
        if self._writer_added and self.fd is not None:
            asyncio.get_running_loop().remove_writer(self.fd)
            self._writer_added = False
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def write(self, data: bytes) -> None:
        self._out += data
        self._flush_input()

    def _flush_input(self) -> None:
        if self.fd is None:
            return
        while self._out:
            try:
                n = os.write(self.fd, self._out)
            except BlockingIOError:
                break
            except OSError as e:
                if e.errno in (errno.EIO, errno.EBADF):
                    self._out.clear()
                break
            del self._out[:n]
        loop = asyncio.get_running_loop()
        if self._out and not self._writer_added:
            loop.add_writer(self.fd, self._flush_input)
            self._writer_added = True
        elif not self._out and self._writer_added:
            loop.remove_writer(self.fd)
            self._writer_added = False

    def set_size(self, cols: int, rows: int) -> None:
        if self.fd is not None:
            with contextlib.suppress(OSError):
                _set_winsize(self.fd, cols, rows)  # kernel sends SIGWINCH to the fg group

    def signal(self, sig: int) -> None:
        if self.pid is None:
            return
        try:
            os.killpg(self.pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            with contextlib.suppress(ProcessLookupError):
                os.kill(self.pid, sig)


def _private(path: str, flags: int) -> int:
    """Raw terminal output can show anything an agent printed: the log is the owner's (0600)."""
    return os.open(path, flags, 0o600)


class PtySession:
    def __init__(
        self,
        terminal_id: str,
        *,
        cols: int,
        rows: int,
        log_dir: Path,
        on_exit: Callable[[PtySession], None],
        on_clients: Callable[[PtySession], None],
        history_lines: int = HISTORY_LINES,
    ):
        self.id = terminal_id
        self.history_lines = history_lines  # Settings > Terminal > Scrollback rows (new ones)
        self.cols, self.rows = max(cols, 2), max(rows, 2)
        self.vt = VtState(self.cols, self.rows, self._reply, self.history_lines)
        self.stripper = QueryStripper()
        self.clients: list[AttachedClient] = []  # most recent attach/resize last (size rule)
        self.pty: Any = None  # LocalPty or hostclient.HostPty
        self.pid: int | None = None
        self.status = "running"
        self.exit_code: int | None = None
        self.client_queue_bytes = CLIENT_QUEUE_BYTES
        self._on_exit = on_exit
        self._on_clients = on_clients
        self.on_bell: Callable[[PtySession], None] | None = None  # v2.9, set by the manager
        self.vt.screen.on_bell = self._bell
        self._muted = False  # replaying old bytes: queries in them must not be answered again
        self._finalized = False
        self._log_path = log_dir / f"{terminal_id}.raw"
        self._screen_path = log_dir / f"{terminal_id}.screen"
        # unbuffered: after a daemon crash the next daemon rebuilds the screen from this log
        self._log = open(self._log_path, "ab", buffering=0, opener=_private)  # noqa: SIM115

    @property
    def fd(self) -> int | None:
        """The PTY master when this process owns it (LocalPty), else None."""
        return getattr(self.pty, "fd", None)

    # ------------------------------------------------------------------ spawn and exit

    async def spawn(self, argv: list[str], cwd: str, env: dict[str, str], host: Any = None) -> None:
        """Start `argv` on a PTY: in the pty host when `host` (hostclient.HostClient) is given,
        else in this process."""
        if host is not None:
            from .hostclient import HostPty

            self.pty = await HostPty.spawn(host, self, argv, cwd, env)
        else:
            self.pty = LocalPty(self)
            await self.pty.spawn(argv, cwd, env)
        self.pid = self.pty.pid

    def adopt(self, pty: Any) -> None:
        """Take over a terminal that kept running in the pty host while no daemon was up."""
        self.pty = pty
        self.pid = pty.pid

    def _bell(self) -> None:
        if not self._muted and self.on_bell is not None:  # not while old bytes are replayed
            self.on_bell(self)

    def _output(self, data: bytes) -> None:
        self._write_log(data)
        to_clients = self.stripper.feed(data)
        stale: list[AttachedClient] = []
        if to_clients:
            frame = encode(FRAME_DATA, to_clients)
            for c in self.clients:  # clients first: a pyte bug must never eat live bytes
                if not c.push(frame):
                    stale.append(c)
        self.vt.feed(data)
        if stale:
            snap = encode(FRAME_DATA, self.vt.render(reset=True).encode())
            for c in stale:
                c.replace(snap)

    def _write_log(self, data: bytes) -> None:
        try:
            self._log.write(data)
            if self._log.tell() > LOG_MAX_BYTES:
                self._log.close()
                os.replace(self._log_path, self._log_path.with_suffix(".raw.1"))
                self._log = open(self._log_path, "ab", buffering=0, opener=_private)  # noqa: SIM115
        except (OSError, ValueError):
            pass

    def _finalize(self, exit_code: int | None) -> None:
        if self._finalized:
            return
        self._finalized = True
        tail = self.stripper.flush()
        if tail:
            for c in self.clients:
                c.push(encode(FRAME_DATA, tail))
        self.status = "exited"
        self.exit_code = exit_code
        if self.pty is not None:
            self.pty.close()
        with contextlib.suppress(OSError):
            self._log.close()
        with contextlib.suppress(OSError):
            self._screen_path.unlink()
        payload = json.dumps({"exit_code": exit_code}).encode()
        for c in self.clients:
            c.finish(encode(FRAME_EXIT, payload))
        self._on_exit(self)

    # ------------------------------------------------------------------ screen across restarts

    def save_screen(self) -> None:
        """Write the screen copy so the next daemon starts from it (daemon stop, terminals kept).
        The raw log alone cannot rebuild it: it holds bytes written at old sizes."""
        try:
            self._log.flush()
            h = self.vt.history
            data = {
                "cols": self.cols,
                "rows": self.rows,
                "ansi": self.vt.render(),
                "log_size": self._log_path.stat().st_size,
                "history": h.get(h.first, h.total),
                "history_total": h.total,
            }
            tmp = self._screen_path.with_suffix(".screen.tmp")
            tmp.write_text(json.dumps(data))
            os.replace(tmp, self._screen_path)
        except (OSError, ValueError):
            log.exception("could not save the screen of %s", self.id)

    def restore_screen(self, tail_bytes: int = RESTORE_TAIL_BYTES) -> str:
        """Rebuild the screen copy after a daemon restart. From the saved screen when the last
        daemon stopped cleanly ("screen"), else from the end of the raw log ("log", best effort:
        the app's next repaint fixes it), else nothing ("none"). Replayed queries are not answered
        (orca: tmp/orca/src/main/daemon/emulation/headless-emulator.ts:81, replies are scoped to the
        live chunk so replayed queries cannot reach the PTY)."""
        self._muted = True
        try:
            saved = self._load_saved_screen()
            if saved is not None:
                cols, rows, ansi, history, total = saved
                if (cols, rows) != (self.cols, self.rows):
                    self.vt = VtState(cols, rows, self._reply, self.history_lines)
                    self.vt.screen.on_bell = self._bell  # the new screen needs the hook too
                self.vt.feed(ansi.encode())
                self.vt.history.load(history, total)  # before a resize pushes rows onto it
                if (cols, rows) != (self.cols, self.rows):
                    self.vt.resize(self.cols, self.rows)
                return "screen"
            tail = self._log_tail(tail_bytes)
            if tail:
                self.vt.feed(tail)
                return "log"
            return "none"
        finally:
            self._muted = False

    def _load_saved_screen(self) -> tuple[int, int, str, list[str], int] | None:
        try:
            raw = self._screen_path.read_text()
        except OSError:
            return None
        with contextlib.suppress(OSError):
            self._screen_path.unlink()  # one use: a later crash must not bring back an old screen
        try:
            d = json.loads(raw)
            if int(d.get("log_size", -1)) != self._log_path.stat().st_size:
                return None  # the log moved on since: the saved screen is not the last one
            history = [str(x) for x in d.get("history") or []]
            total = int(d.get("history_total") or len(history))
            return int(d["cols"]), int(d["rows"]), str(d["ansi"]), history, total
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _log_tail(self, n: int) -> bytes:
        try:
            with open(self._log_path, "rb") as f:
                size = f.seek(0, os.SEEK_END)
                f.seek(max(0, size - n))
                data = f.read()
        except OSError:
            return b""
        if len(data) >= n:  # started mid-stream: skip to the next line start
            cut = data.find(b"\n")
            data = data[cut + 1 :] if cut != -1 else b""
        return data

    # ------------------------------------------------------------------ scrollback

    def history_answer(self, request: dict[str, Any]) -> bytes:
        """The b"h" frame for a client's scrollback request (rpc.py, terminal.attach)."""
        h = self.vt.history
        before = request.get("before")
        try:
            limit = min(int(request.get("limit") or HISTORY_PAGE_MAX), HISTORY_PAGE_MAX)
            before = None if before is None else int(before)
        except (TypeError, ValueError):
            limit, before = HISTORY_PAGE_MAX, None
        start, lines = h.page(before, limit)
        payload = {
            "start": start,
            "lines": lines,
            "first": h.first,
            "total": h.total,
            "limit": h.limit,
            "clears": h.clears,
        }
        return encode(FRAME_HISTORY, json.dumps(payload).encode())

    # ------------------------------------------------------------------ input

    def _reply(self, data: bytes) -> None:
        """Answers to terminal queries, from the daemon's own vt state."""
        if not self._muted:
            self.write(data)

    def write(self, data: bytes) -> None:
        if self.status != "running" or self.pty is None or not data:
            return
        self.pty.write(data)

    # ------------------------------------------------------------------ size

    def resize(self, cols: int, rows: int) -> bool:
        cols, rows = max(int(cols), 2), max(int(rows), 2)
        if (cols, rows) == (self.cols, self.rows):
            return False
        self.cols, self.rows = cols, rows
        self.vt.resize(cols, rows)
        if self.pty is not None and self.status == "running":
            self.pty.set_size(cols, rows)
        return True

    async def nudge(self) -> None:
        """Force a SIGWINCH at the same size: rows-1, wait, back. Only the PTY is nudged: pyte
        drops its top row on shrink (S1 bug 5)."""
        if self.pty is None or self.status != "running":
            return
        self.pty.set_size(self.cols, max(self.rows - 1, 2))
        await asyncio.sleep(NUDGE_DELAY)
        if self.pty is not None and self.status == "running":
            self.pty.set_size(self.cols, self.rows)

    def _apply_size_rule(self) -> None:
        sizers = [c for c in self.clients if not c.readonly]
        if sizers:
            self.resize(sizers[-1].cols, sizers[-1].rows)

    # ------------------------------------------------------------------ clients

    def attach(
        self, writer: asyncio.StreamWriter, cols: int, rows: int, redraw: str, readonly: bool
    ) -> AttachedClient:
        """Snapshot + register in one synchronous step (S1 bug 6). No await in here. A sizing
        client's size is applied first, so the snapshot is drawn at the size the client shows
        (drawn at the old size, rows past the client's last one piled up on it)."""
        c = AttachedClient(self, writer, cols, rows, readonly, self.client_queue_bytes)
        if self.status == "running" and not readonly:
            c.resized = self.resize(cols, rows)  # size rule: the new client's size wins
        if redraw in ("auto", "snapshot") or self.status != "running":
            c.push(encode(FRAME_DATA, self.vt.render().encode()))
        if self.status != "running":
            c.finish(encode(FRAME_EXIT, json.dumps({"exit_code": self.exit_code}).encode()))
            return c
        self.clients.append(c)
        self._on_clients(self)
        return c

    async def settle_attach_size(self, c: AttachedClient, redraw: str) -> None:
        """Size rule after an attach: the new client's size wins; if that changes nothing and no
        one else is attached, nudge so the app repaints (redraw auto/winch)."""
        if self.status != "running" or c.readonly:
            return
        others = len(self.clients) > 1
        changed = self.resize(c.cols, c.rows) or c.resized
        if not changed and not others and redraw in ("auto", "winch"):
            await self.nudge()

    def client_resized(self, c: AttachedClient, cols: int, rows: int) -> None:
        c.cols, c.rows = cols, rows
        if c in self.clients:
            self.clients.remove(c)
            self.clients.append(c)  # most recent resize wins
        if not c.readonly:
            self.resize(cols, rows)

    def detach(self, c: AttachedClient) -> None:
        if c in self.clients:
            was_sizer = [x for x in self.clients if not x.readonly][-1:] == [c]
            self.clients.remove(c)
            if was_sizer and self.status == "running":
                self._apply_size_rule()  # fall back to the most recent remaining client
            self._on_clients(self)

    # ------------------------------------------------------------------ control

    def signal(self, sig: int) -> None:
        if self.pty is None or self.status != "running":
            return
        self.pty.signal(sig)

    async def terminate(self, grace: float = 2.0) -> None:
        """SIGHUP the process group (like closing a terminal window), SIGKILL after `grace`."""
        if self.status != "running":
            return
        self.signal(signal.SIGHUP)
        self.signal(signal.SIGCONT)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + grace
        while self.status == "running" and loop.time() < deadline:
            await asyncio.sleep(0.02)
        if self.status == "running":
            self.signal(signal.SIGKILL)
            deadline = loop.time() + 2.0
            while self.status == "running" and loop.time() < deadline:
                await asyncio.sleep(0.02)
