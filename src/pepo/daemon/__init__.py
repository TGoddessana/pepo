"""pepo daemon: socket server, domain loading, events (lane A).

from pepo.daemon import Daemon, run_foreground
from pepo.daemon.launcher import ensure_daemon
"""

from __future__ import annotations

import asyncio
import logging
import signal

from pepo.contracts.paths import PepoPaths

from . import cli_path
from .process import DaemonAlreadyRunning, setup_logging
from .server import Daemon

__all__ = ["Daemon", "DaemonAlreadyRunning", "run_foreground"]

log = logging.getLogger("pepo.daemon")


async def _serve(daemon: Daemon) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        loop.add_signal_handler(sig, daemon.request_stop)
    await daemon.serve_forever()


def run_foreground(paths: PepoPaths | None = None, *, log_stderr: bool = True) -> int:
    """Run the daemon in this process until SIGTERM/SIGINT or system.shutdown. Returns exit code."""
    paths = paths or PepoPaths.from_env()
    paths.ensure()
    setup_logging(paths, stderr=log_stderr)
    try:
        cli_path.install(paths.home)  # agents and bots call `pepo`
    except OSError:
        log.exception("could not put pepo on the agents' PATH")
    daemon = Daemon(paths)
    daemon.keep_terminals = True  # `pepo daemon stop` keeps terminals (pepo.pty.service)
    try:
        asyncio.run(_serve(daemon))
    except DaemonAlreadyRunning as e:
        log.error("%s", e)
        return 1
    except Exception:
        log.exception("pepo daemon crashed")
        return 2
    return 0
