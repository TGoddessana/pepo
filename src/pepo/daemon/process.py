"""Single-instance lock, pidfile, socket binding and logging for the daemon process."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import logging
import logging.handlers
import os
import socket
import sys
from dataclasses import dataclass
from pathlib import Path

from pepo.contracts.paths import PepoPaths

log = logging.getLogger("pepo.daemon")

# macOS sun_path is 104 bytes including the NUL; Linux 108.
MAX_SOCKET_PATH = 103 if sys.platform == "darwin" else 107
LOG_FILE = "daemon.log"


class DaemonAlreadyRunning(RuntimeError):
    def __init__(self, pid: int | None, socket_path: Path):
        self.pid = pid
        self.socket_path = socket_path
        who = f"pid {pid}" if pid else "another process"
        super().__init__(f"a pepo daemon is already running ({who}) on {socket_path}")


def read_pid(pidfile: Path) -> int | None:
    try:
        raw = pidfile.read_text().strip()
    except OSError:
        return None
    return int(raw) if raw.isdigit() else None


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def socket_answers(path: Path, timeout: float = 1.0) -> bool:
    """True when something accepts connections on the socket (a live daemon)."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(path))
    except (FileNotFoundError, ConnectionRefusedError):
        return False
    except OSError as e:
        # ENOTSOCK etc: a leftover non-socket file, treat as stale.
        if e.errno in (errno.ENOTSOCK, errno.ECONNREFUSED, errno.ENOENT):
            return False
        # Timeouts or odd errors: assume alive rather than delete a live daemon's socket.
        # orca: tmp/orca/src/main/daemon/launch/daemon-stale-kill.ts:86-90 (only a proven-dead
        # endpoint is cleaned up).
        return True
    finally:
        s.close()
    return True


@dataclass
class InstanceLock:
    """flock on the pidfile: held for the daemon's lifetime, released by the kernel on exit."""

    paths: PepoPaths
    socket_path: Path
    fd: int

    @classmethod
    def acquire(cls, paths: PepoPaths, socket_path: Path) -> InstanceLock:
        paths.run_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(paths.pidfile, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise DaemonAlreadyRunning(read_pid(paths.pidfile), socket_path) from None
        try:
            if socket_path.exists() or socket_path.is_symlink():
                if socket_answers(socket_path):
                    # Live socket without our lock: another PEPO_HOME shares this PEPO_SOCKET.
                    raise DaemonAlreadyRunning(None, socket_path)
                log.info("removing stale socket %s", socket_path)
                socket_path.unlink()
            os.ftruncate(fd, 0)
            os.pwrite(fd, f"{os.getpid()}\n".encode(), 0)
        except BaseException:
            os.close(fd)
            raise
        return cls(paths=paths, socket_path=socket_path, fd=fd)

    def release(self) -> None:
        if self.fd < 0:
            return
        with contextlib.suppress(OSError):
            if read_pid(self.paths.pidfile) == os.getpid():
                self.paths.pidfile.unlink()
        os.close(self.fd)
        self.fd = -1


def bind_socket(path: Path) -> socket.socket:
    """Bind the AF_UNIX socket with mode 0600 from the first moment (umask), then chmod."""
    raw = os.fsencode(path)
    if len(raw) > MAX_SOCKET_PATH:
        raise OSError(
            errno.ENAMETOOLONG,
            f"socket path is {len(raw)} bytes (max {MAX_SOCKET_PATH}); set PEPO_SOCKET to a "
            f"shorter path: {path}",
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        sock.bind(str(path))
    except BaseException:
        sock.close()
        raise
    finally:
        os.umask(old)
    os.chmod(path, 0o600)
    sock.setblocking(False)
    return sock


class RedactingFormatter(logging.Formatter):
    """v2.3: every daemon log line (message and traceback) passes through
    contracts.connectors.redact, so a connector token never lands in the log file."""

    def format(self, record: logging.LogRecord) -> str:
        from pepo.contracts.connectors import redact

        return redact(super().format(record))


def setup_logging(paths: PepoPaths, *, stderr: bool, level: int = logging.INFO) -> Path:
    """Rotating file log under PepoPaths.logs (plus stderr for `pepo daemon run`)."""
    paths.logs.mkdir(parents=True, exist_ok=True)
    logfile = paths.logs / LOG_FILE
    root = logging.getLogger("pepo")
    root.setLevel(level)
    fmt = RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    fh = logging.handlers.RotatingFileHandler(logfile, maxBytes=5_000_000, backupCount=3)
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if stderr:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        root.addHandler(sh)
    return logfile
