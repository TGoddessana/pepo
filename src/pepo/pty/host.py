"""`pepo ptyhost`: the process that owns every terminal's PTY, so terminals outlive the daemon.

    python -m pepo.pty.host --socket <path> --lock <path> [--idle <seconds>]

Started detached by the daemon (pepo.pty.hostclient) on the first terminal, in its own session.
Modelled on orca's thin native PTY host (tmp/orca/native/orca-terminal-host/README.md:3, :26-30):
it owns the PTY master fds, the children and their exit codes, "and nothing else". The daemon keeps
the screen copy (VtState), the raw log, the store rows, attach clients and query answers.

What it does (orca rule it follows):
- one controller at a time; a new `hello` takes over and evicts the old one
  (tmp/orca/native/orca-terminal-host/src/server.rs:450-487, claimController);
- with no controller, or before the controller says `resume`, output goes into a bounded buffer
  per terminal that keeps the newest bytes, and an exit is kept until the controller `forget`s it
  (server.rs:11 MAX_RECONNECT_BUFFER_BYTES, :34-60 push_data, :232-250 exited_unacked). The PTY is
  always read, so a child never blocks because the daemon is gone;
- `hello` with buffered=true, then `resume` once the daemon has rebuilt its state
  (README.md:12 "startBuffered ... resumeStream");
- exits on its own once it has no terminals left and nothing to report for IDLE_S seconds
  (tmp/orca/native/orca-terminal-host/src/main.rs:25 DEFAULT_IDLE_TIMEOUT_MS = 15 s,
  server.rs:552-590 tick_idle_reaper; exits nobody collected expire after EXITED_TTL_S,
  server.rs:12 UNACKED_EXIT_ORPHAN_TTL = 300 s);
- `shutdown` with kill=true hangs up every terminal (SIGHUP, SIGKILL after a grace period, as
  orca's unix_pty.rs:546 dispose does) and exits.

Stdlib only and no asyncio (a selectors loop): asyncio alone costs ~10 MB here, and the host is
meant to stay small (bench/README.md).
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import selectors
import signal
import socket
import struct
import subprocess
import sys
import termios
import time

from pepo.pty import hostwire as W

# typing, pathlib and argparse are left out on purpose: each costs memory in this process
TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

READ_CHUNK = 64 * 1024
PENDING_MAX = 1024 * 1024  # per terminal while no controller listens (orca keeps 4 MiB)
INPUT_MAX = 4 * 1024 * 1024  # bytes waiting to be written to one PTY
CTRL_HIGH = 4 * 1024 * 1024  # controller output buffer: stop reading PTYs above this
CTRL_LOW = 1024 * 1024  # ... and read again below this
IDLE_S = 30.0
EXITED_TTL_S = 300.0
KILL_GRACE_S = 1.0


def log(msg: str) -> None:
    sys.stderr.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} ptyhost[{os.getpid()}] {msg}\n")
    sys.stderr.flush()


def _set_winsize(fd: int, cols: int, rows: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


# The host ignores these; an ignored signal stays ignored across exec, so the child gets them back
# (else Ctrl-C and hangups would not reach what runs in the terminal).
_CHILD_DEFAULT_SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGPIPE, signal.SIGTERM)


def _child_setup() -> None:  # in the child, after setsid (start_new_session=True)
    for sig in _CHILD_DEFAULT_SIGNALS:
        signal.signal(sig, signal.SIG_DFL)
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def exit_code(rc: int) -> int:
    return 128 - rc if rc < 0 else rc  # killed by signal N -> 128+N, like a shell


class Conn:
    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.inbuf = bytearray()
        self.outbuf = bytearray()
        self.closed = False


class Session:
    def __init__(self, tid: str, proc: subprocess.Popen[bytes], fd: int, cols: int, rows: int):
        self.tid = tid
        self.proc = proc
        self.pid = proc.pid
        self.fd: int | None = fd
        self.cols, self.rows = cols, rows
        self.alive = True
        self.code: int | None = None
        self.exited_at = 0.0
        self.exit_sent = False
        self.reading = True  # False after EOF/EIO on the master
        self.pending = bytearray()
        self.dropped = 0
        self.input = bytearray()

    def winsize(self) -> tuple[int, int] | None:
        """(cols, rows) as the kernel has them (tests, `pepo daemon status`)."""
        if self.fd is None:
            return None
        try:
            rows, cols, _, _ = struct.unpack(
                "HHHH", fcntl.ioctl(self.fd, termios.TIOCGWINSZ, b"\0" * 8)
            )
        except OSError:
            return None
        return cols, rows

    def info(self) -> dict[str, Any]:
        return {
            "tid": self.tid,
            "pid": self.pid,
            "cols": self.cols,
            "rows": self.rows,
            "alive": self.alive,
            "exit_code": self.code,
            "pending": len(self.pending),
            "dropped": self.dropped,
            "winsize": self.winsize(),
        }


class Host:
    def __init__(self, sock_path: str, idle_s: float = IDLE_S):
        self.sock_path = sock_path
        self.idle_s = idle_s
        self.sel = selectors.DefaultSelector()
        self.conns: dict[int, Conn] = {}
        self.sessions: dict[str, Session] = {}
        self.ctrl: Conn | None = None
        self.buffering = True
        self.paused = False  # PTY reads paused: the controller is not keeping up
        self.idle_since: float | None = time.monotonic()
        self.stopping = False
        self.listener: socket.socket | None = None
        self._ino: int | None = None
        self._wake_r, self._wake_w = os.pipe()

    # ------------------------------------------------------------------ setup

    def bind(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.sock_path)  # we hold the lock: any file here is a dead host's
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o077)
        try:
            s.bind(self.sock_path)
        finally:
            os.umask(old)
        s.listen(16)
        s.setblocking(False)
        self._ino = os.stat(self.sock_path).st_ino
        self.listener = s
        self.sel.register(s, selectors.EVENT_READ, ("accept", None))
        for fd in (self._wake_r, self._wake_w):
            os.set_blocking(fd, False)
        self.sel.register(self._wake_r, selectors.EVENT_READ, ("wake", None))
        signal.set_wakeup_fd(self._wake_w)
        signal.signal(signal.SIGCHLD, lambda *_: None)  # a handler, so the wakeup fd fires
        signal.signal(signal.SIGTERM, self._on_term)
        for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGPIPE):
            signal.signal(sig, signal.SIG_IGN)

    def _on_term(self, *_: Any) -> None:
        self.stopping = True

    # ------------------------------------------------------------------ loop

    def run(self) -> None:
        log(f"listening on {self.sock_path}")
        while not self.stopping:
            for key, mask in self.sel.select(timeout=1.0):
                what, obj = key.data
                try:
                    if what == "accept":
                        self._accept()
                    elif what == "wake":
                        self._drain_wake()
                    elif what == "conn":
                        self._conn_event(obj, mask)
                    elif what == "pty":
                        self._pty_event(obj, mask)
                except Exception as e:  # one bad event must not take every terminal down
                    log(f"error in {what} event: {type(e).__name__}: {e}")
            self._reap()
            if self._idle_tick():
                break
        if self.stopping:
            self.kill_all()
        self.close()

    def _idle_tick(self) -> bool:
        now = time.monotonic()
        if self.ctrl is None:
            for tid in [t for t, s in self.sessions.items() if not s.alive]:
                if now - self.sessions[tid].exited_at > EXITED_TTL_S:
                    log(f"{tid}: exit never collected, dropping it")
                    del self.sessions[tid]
        if self.sessions:
            self.idle_since = None
            return False
        if self.idle_since is None:
            self.idle_since = now
        if now - self.idle_since >= self.idle_s:
            log("no terminals left, exiting")
            return True
        return False

    def close(self) -> None:
        # Remove our socket only while it is still ours (orca: tmp/orca/src/main/daemon/
        # AGENTS.md:5-7, "no actor removes a name it did not create").
        with contextlib.suppress(OSError):
            if self._ino is not None and os.stat(self.sock_path).st_ino == self._ino:
                os.unlink(self.sock_path)
        for c in list(self.conns.values()):
            self._drop(c)
        if self.listener is not None:
            self.listener.close()

    # ------------------------------------------------------------------ connections

    def _accept(self) -> None:
        assert self.listener is not None
        try:
            s, _ = self.listener.accept()
        except (BlockingIOError, InterruptedError):
            return
        s.setblocking(False)
        c = Conn(s)
        self.conns[s.fileno()] = c
        self.sel.register(s, selectors.EVENT_READ, ("conn", c))

    def _conn_event(self, c: Conn, mask: int) -> None:
        if mask & selectors.EVENT_WRITE:
            self._flush_conn(c)
        if mask & selectors.EVENT_READ and not c.closed:
            try:
                data = c.sock.recv(256 * 1024)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                data = b""
            if not data:
                self._drop(c)
                return
            c.inbuf += data
            try:
                frames = W.parse(c.inbuf)
            except ValueError as e:
                log(f"bad frame: {e}")
                self._drop(c)
                return
            for kind, payload in frames:
                if c.closed:
                    return
                if kind == W.CMD_WRITE:
                    tid, data = W.split_data(payload)
                    self.write(tid, data)
                elif kind == W.CMD_JSON:
                    self._command(c, json.loads(payload))

    def _send(self, c: Conn, frame: bytes) -> None:
        if c.closed:
            return
        c.outbuf += frame
        self._flush_conn(c)

    def _flush_conn(self, c: Conn) -> None:
        while c.outbuf and not c.closed:
            try:
                n = c.sock.send(c.outbuf)
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                self._drop(c)
                return
            del c.outbuf[:n]
        if c.closed:
            return
        want = selectors.EVENT_READ | (selectors.EVENT_WRITE if c.outbuf else 0)
        if self.sel.get_key(c.sock).events != want:
            self.sel.modify(c.sock, want, ("conn", c))
        if c is self.ctrl:
            self._backpressure()

    def _drop(self, c: Conn) -> None:
        if c.closed:
            return
        c.closed = True
        with contextlib.suppress(KeyError, ValueError):
            self.sel.unregister(c.sock)
        self.conns.pop(c.sock.fileno(), None)
        c.sock.close()
        if c is self.ctrl:
            self.ctrl = None
            self.buffering = True
            for s in self.sessions.values():
                if not s.alive:
                    s.exit_sent = False  # the next controller learns about it from hello
            self._backpressure()
            log("controller gone, buffering output")

    def _reply(self, c: Conn, rid: Any, **res: Any) -> None:
        if rid is not None:
            self._send(c, W.encode_json(W.EVT_JSON, {"id": rid, **res}))

    # ------------------------------------------------------------------ commands

    def _command(self, c: Conn, msg: dict[str, Any]) -> None:
        rid, op = msg.get("id"), msg.get("op")
        try:
            res = self._do(c, op, msg)
        except Exception as e:
            self._reply(c, rid, error=f"{type(e).__name__}: {e}", errno=getattr(e, "errno", None))
            return
        if res is not None:
            self._reply(c, rid, ok=True, **res)

    def _do(self, c: Conn, op: Any, m: dict[str, Any]) -> dict[str, Any] | None:
        if op == "hello":
            return self._hello(c, m)
        if op == "list":
            return {"protocol": W.HOST_PROTOCOL, "pid": os.getpid(), "sessions": self._infos()}
        if op == "shutdown":
            live = [s for s in self.sessions.values() if s.alive]
            if m.get("kill") or not live:
                self._reply(c, m.get("id"), ok=True, retiring=True, killed=len(live))
                self.stopping = True
                return None
            return {"retiring": False, "live": len(live)}
        if op == "resume":
            if c is not self.ctrl:
                raise RuntimeError("not the controller")
            self._resume()
            return {}
        if op == "spawn":
            return self._spawn(m)
        s = self.sessions.get(str(m.get("tid")))
        if s is None:
            raise KeyError(f"no terminal {m.get('tid')}")
        if op == "resize":
            s.cols, s.rows = max(int(m["cols"]), 2), max(int(m["rows"]), 2)
            if s.fd is not None:
                with contextlib.suppress(OSError):
                    _set_winsize(s.fd, s.cols, s.rows)  # the kernel sends SIGWINCH
            return {}
        if op == "signal":
            self._signal(s, int(m["sig"]))
            return {}
        if op == "forget":
            if not s.alive:
                del self.sessions[s.tid]
            return {}
        raise ValueError(f"unknown op {op!r}")

    def _infos(self) -> list[dict[str, Any]]:
        return [s.info() for s in self.sessions.values()]

    def _hello(self, c: Conn, m: dict[str, Any]) -> dict[str, Any]:
        res = {"protocol": W.HOST_PROTOCOL, "pid": os.getpid(), "sessions": self._infos()}
        if m.get("protocol") != W.HOST_PROTOCOL:
            # An incompatible daemon may only list and shut down (pepo.pty.hostwire docstring).
            return res
        old = self.ctrl
        if old is not None and old is not c:
            log("a new controller took over")
            self._drop(old)
        self.ctrl = c
        self.buffering = bool(m.get("buffered", True))
        if not self.buffering:
            self._resume()
        return res

    def _resume(self) -> None:
        """Send what was kept while nobody listened: each terminal's bytes, then its exit."""
        assert self.ctrl is not None
        self.buffering = False
        for s in list(self.sessions.values()):
            if s.pending:
                data, s.pending = bytes(s.pending), bytearray()
                self._send(self.ctrl, W.encode_data(W.EVT_DATA, s.tid, data))
            if not s.alive and not s.exit_sent:
                self._send_exit(s)

    # ------------------------------------------------------------------ terminals

    def _spawn(self, m: dict[str, Any]) -> dict[str, Any]:
        tid = str(m["tid"])
        if tid in self.sessions:
            raise ValueError(f"terminal {tid} exists")
        cols, rows = max(int(m.get("cols", 80)), 2), max(int(m.get("rows", 24)), 2)
        master, slave = os.openpty()
        try:
            _set_winsize(master, cols, rows)
            proc = subprocess.Popen(
                list(m["argv"]),
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=m.get("cwd") or None,
                env=dict(m.get("env") or {}),
                start_new_session=True,
                preexec_fn=_child_setup,
                close_fds=True,
            )
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        os.set_blocking(master, False)
        s = Session(tid, proc, master, cols, rows)
        self.sessions[tid] = s
        self.idle_since = None
        self.sel.register(master, selectors.EVENT_READ, ("pty", s))
        return {"pid": s.pid}

    def _pty_mask(self, s: Session) -> int:
        mask = 0
        if s.reading and not self.paused:
            mask |= selectors.EVENT_READ
        if s.input:
            mask |= selectors.EVENT_WRITE
        return mask

    def _update_pty(self, s: Session) -> None:
        if s.fd is None:
            return
        mask = self._pty_mask(s)
        try:
            key = self.sel.get_key(s.fd)
        except KeyError:
            key = None
        if key is None:
            if mask:
                self.sel.register(s.fd, mask, ("pty", s))
        elif not mask:
            self.sel.unregister(s.fd)
        elif key.events != mask:
            self.sel.modify(s.fd, mask, ("pty", s))

    def _backpressure(self) -> None:
        size = len(self.ctrl.outbuf) if self.ctrl is not None and not self.buffering else 0
        paused = self.paused
        if not paused and size > CTRL_HIGH:
            self.paused = True
        elif paused and size < CTRL_LOW:
            self.paused = False
        if self.paused != paused:
            for s in self.sessions.values():
                self._update_pty(s)

    def _pty_event(self, s: Session, mask: int) -> None:
        if mask & selectors.EVENT_WRITE:
            self._flush_input(s)
        if mask & selectors.EVENT_READ:
            self._read(s)

    def _read(self, s: Session, budget: int = 4) -> None:
        for _ in range(budget):
            if s.fd is None or not s.reading or self.paused:
                return
            try:
                data = os.read(s.fd, READ_CHUNK)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:  # EIO: every slave fd is closed
                data = b""
            if not data:
                s.reading = False
                self._update_pty(s)
                return
            self._output(s, data)

    def _output(self, s: Session, data: bytes) -> None:
        if self.ctrl is not None and not self.buffering:
            self._send(self.ctrl, W.encode_data(W.EVT_DATA, s.tid, data))
            return
        s.pending += data
        over = len(s.pending) - PENDING_MAX
        if over > 0:  # keep the newest bytes (orca server.rs:34-60)
            del s.pending[:over]
            s.dropped += over

    def write(self, tid: str, data: bytes) -> None:
        s = self.sessions.get(tid)
        if s is None or not s.alive or s.fd is None:
            return
        if len(s.input) + len(data) > INPUT_MAX:
            log(f"{tid}: input queue full, dropping {len(data)} bytes")
            return
        s.input += data
        self._flush_input(s)

    def _flush_input(self, s: Session) -> None:
        while s.input and s.fd is not None:
            try:
                n = os.write(s.fd, s.input)
            except (BlockingIOError, InterruptedError):
                break
            except OSError as e:
                if e.errno in (errno.EIO, errno.EBADF):
                    s.input.clear()
                break
            del s.input[:n]
        self._update_pty(s)

    def _signal(self, s: Session, sig: int) -> None:
        if not s.alive:
            return
        try:
            os.killpg(s.pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            with contextlib.suppress(ProcessLookupError):
                os.kill(s.pid, sig)

    def _drain_wake(self) -> None:
        with contextlib.suppress(OSError):
            while os.read(self._wake_r, 512):
                pass

    def _reap(self) -> None:
        for s in list(self.sessions.values()):
            if s.alive:
                rc = s.proc.poll()
                if rc is not None:
                    self._exited(s, exit_code(rc))

    def _exited(self, s: Session, code: int) -> None:
        for _ in range(256):  # what the child wrote before it exited
            if s.fd is None:
                break
            try:
                data = os.read(s.fd, READ_CHUNK)
            except OSError:  # EAGAIN: nothing left (a grandchild may hold the slave), EIO: closed
                break
            if not data:
                break
            self._output(s, data)
        s.alive = False
        s.code = code
        s.exited_at = time.monotonic()
        if s.fd is not None:
            with contextlib.suppress(KeyError, ValueError):
                self.sel.unregister(s.fd)
            os.close(s.fd)
            s.fd = None
        s.input.clear()
        if self.ctrl is not None and not self.buffering:
            self._send_exit(s)

    def _send_exit(self, s: Session) -> None:
        assert self.ctrl is not None
        s.exit_sent = True
        self._send(
            self.ctrl, W.encode_json(W.EVT_JSON, {"event": "exit", "tid": s.tid, "code": s.code})
        )

    def kill_all(self, grace: float = KILL_GRACE_S) -> None:
        live = [s for s in self.sessions.values() if s.alive]
        if live:
            log(f"hanging up {len(live)} terminal(s)")
        for s in live:
            self._signal(s, signal.SIGHUP)
            self._signal(s, signal.SIGCONT)
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline and any(s.proc.poll() is None for s in live):
            time.sleep(0.02)
        for s in live:
            if s.proc.poll() is None:
                self._signal(s, signal.SIGKILL)
        for s in live:
            with contextlib.suppress(subprocess.TimeoutExpired):
                s.proc.wait(timeout=1.0)
            if s.fd is not None:
                with contextlib.suppress(OSError):
                    os.close(s.fd)
                s.fd = None


class Lock:
    """flock on the pidfile for the host's lifetime: two hosts never serve one socket."""

    def __init__(self, path: str):
        self.fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self.fd)
            raise
        os.ftruncate(self.fd, 0)
        os.write(self.fd, f"{os.getpid()}\n".encode())


EXIT_ALREADY_RUNNING = 3


def _args(argv: list[str]) -> dict[str, str]:
    """--socket PATH --lock PATH [--idle SECONDS] (no argparse: it pulls in ~30 modules)."""
    out: dict[str, str] = {}
    it = iter(argv)
    for a in it:
        if a not in ("--socket", "--lock", "--idle"):
            raise SystemExit(f"pepo ptyhost: unknown argument {a!r}")
        out[a[2:]] = next(it, "")
    if not out.get("socket") or not out.get("lock"):
        raise SystemExit("usage: python -m pepo.pty.host --socket PATH --lock PATH [--idle S]")
    return out


def main(argv: list[str] | None = None) -> int:
    a = _args(sys.argv[1:] if argv is None else argv)
    try:
        idle = float(a.get("idle") or os.environ.get("PEPO_PTYHOST_IDLE_S") or IDLE_S)
    except ValueError:
        idle = IDLE_S
    try:
        lock = Lock(a["lock"])
    except BlockingIOError:
        return EXIT_ALREADY_RUNNING  # another host serves this socket
    host = Host(a["socket"], idle_s=idle)
    host.bind()
    try:
        host.run()
    finally:
        log("exited")
        with contextlib.suppress(OSError):
            os.ftruncate(lock.fd, 0)  # no stale pid for readers (pepo daemon status, bench)
        os.close(lock.fd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
