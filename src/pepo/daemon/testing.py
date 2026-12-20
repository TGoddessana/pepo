"""A real in-process daemon for tests (lane tests and the integrator's e2e tests).

    async with running_daemon(tmp_path) as (daemon, sock):
        c = await AsyncClient(socket_path=sock, client="test").connect()
        await c.call("layout.get", {})

    async with running_daemon(tmp_path, modules=["store", "attention"]) as (daemon, sock): ...

The daemon runs on the test's event loop with PEPO_HOME under tmp_path (same layout as
contracts.testing.FakeDaemon) and a short socket path in the system temp dir (AF_UNIX paths are
limited to ~104 bytes, pytest's tmp_path is often longer). While the context is open, PEPO_HOME,
PEPO_WORKSPACES, PEPO_SKILLS_HOME, PEPO_AGENT_HOME and PEPO_SOCKET point at it (so `SyncClient()`,
`pepo ...` subprocesses and `ensure_daemon()` find it) and PEPO_NO_NOTIFY=1; all are restored after.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from pepo.contracts.paths import PepoPaths

from .server import Daemon

_ENV_KEYS = (
    "PEPO_HOME",
    "PEPO_WORKSPACES",
    "PEPO_SKILLS_HOME",
    "PEPO_AGENT_HOME",
    "PEPO_SOCKET",
    "PEPO_NO_NOTIFY",
)


def temp_paths(root: Path) -> PepoPaths:
    return PepoPaths(
        home=root / "pepo-home",
        workspaces=root / "workspaces",
        skills_home=root / "skills",
        agent_home=root / "agent-home",
    )


def short_socket_dir() -> Path:
    return Path(tempfile.mkdtemp(prefix="pepo-"))


@asynccontextmanager
async def running_daemon(
    tmp_path: Path,
    modules: list[str] | None = None,
    **daemon_kwargs: Any,
) -> AsyncIterator[tuple[Daemon, Path]]:
    """Start a real Daemon on a temp PEPO_HOME; yield (daemon, socket_path); stop it after.

    modules: domain names to load (e.g. ["store", "git", "workspace"]); None loads every
    pepo.<name>.rpc in SETUP_ORDER that exists. Extra keyword arguments go to Daemon()
    (extra_handlers, extra_methods, queue_max).
    """
    paths = temp_paths(tmp_path)
    sock_dir = short_socket_dir()
    sock = sock_dir / "pepo.sock"
    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    os.environ.update(
        {
            "PEPO_HOME": str(paths.home),
            "PEPO_WORKSPACES": str(paths.workspaces),
            "PEPO_SKILLS_HOME": str(paths.skills_home),
            "PEPO_AGENT_HOME": str(paths.agent_home),
            "PEPO_SOCKET": str(sock),
            "PEPO_NO_NOTIFY": "1",
        }
    )
    daemon = Daemon(paths, socket_path=sock, modules=modules, **daemon_kwargs)
    try:
        await daemon.start()
        try:
            yield daemon, sock
        finally:
            await daemon.stop()
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(sock_dir, ignore_errors=True)
