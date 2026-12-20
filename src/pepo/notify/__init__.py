"""Desktop notifications: macOS `osascript`, Linux `notify-send`. Off when PEPO_NO_NOTIFY=1 (tests
set it). pepo never writes tmux options (contracts v2.0).

Everything here is fire-and-forget: a failed notification is logged at debug level and never
raises into the daemon.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import sys
from typing import Any

log = logging.getLogger("pepo.notify")

ENV_NO_NOTIFY = "PEPO_NO_NOTIFY"
_TIMEOUT_S = 5.0

# The daemon's inherited tmux identity is not passed on to notifier processes.
_STRIP_ENV = ("TMUX", "TMUX_PANE")


def notifications_enabled() -> bool:
    return os.environ.get(ENV_NO_NOTIFY, "") not in ("1", "true", "yes")


def desktop_command(
    title: str, body: str | None = None, platform: str | None = None, sound: Any = ...
) -> list[str]:
    """argv for a desktop notification, or [] when the platform has no notifier.

    Text goes in as argv (AppleScript `on run argv`), never spliced into the script, so quotes
    and backslashes in titles cannot break or inject into it.

    sound (v2.9, settings.notifications.sound): not given = what the platform does by itself;
    None = no sound; "system" = the platform's default sound; else a macOS sound name (Linux
    follows the system sound for any name: notify-send has no way to pick a file).
    """
    platform = platform or sys.platform
    body = body or ""
    if platform == "darwin":
        named = sound is not ... and sound is not None
        show = "display notification (item 2 of argv) with title (item 1 of argv)"
        if named:
            show += " sound name (item 3 of argv)"
        argv = ["osascript", "-e", "on run argv", "-e", show, "-e", "end run", title, body]
        if named:
            argv.append("default" if sound == "system" else str(sound))
        return argv
    if platform.startswith("linux"):
        if shutil.which("notify-send") is None:
            return []
        quiet = ["--hint=boolean:suppress-sound:true"] if sound is None else []
        return ["notify-send", "--app-name=pepo", *quiet, title, body]
    return []


def system_sounds(folder: str = "/System/Library/Sounds") -> list[str]:
    """macOS sound names (Basso, Blow, ... as files in the system folder), sorted; [] elsewhere."""
    try:
        return sorted(
            os.path.splitext(n)[0] for n in os.listdir(folder) if n.lower().endswith(".aiff")
        )
    except OSError:
        return []


def _clean_env() -> dict[str, str]:
    env = dict(os.environ)
    for k in _STRIP_ENV:
        env.pop(k, None)
    return env


async def run_quiet(argv: list[str], timeout: float = _TIMEOUT_S) -> int | None:
    """Run argv, discard output, return the exit code (None when it could not run)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=_clean_env(),
        )
    except OSError as e:
        log.debug("cannot run %s: %s", argv[0], e)
        return None
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        log.debug("%s timed out", argv[0])
        return None
    if proc.returncode:
        log.debug("%s exited %s: %s", argv[0], proc.returncode, err.decode(errors="replace"))
    return proc.returncode


async def desktop(title: str, body: str | None = None, sound: Any = ...) -> bool:
    """Show a desktop notification. False when disabled, unsupported or failed."""
    if not notifications_enabled():
        return False
    argv = desktop_command(title, body, sound=sound)
    if not argv:
        return False
    return await run_quiet(argv) == 0


class Notifier:
    """service('notify'). Schedules the coroutines above on the daemon loop and keeps a handle on
    them so they are not garbage-collected mid-flight; shutdown waits briefly for them."""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[bool]] = set()

    def _spawn(self, coro: object) -> None:
        try:
            task = asyncio.get_running_loop().create_task(coro)  # type: ignore[arg-type]
        except RuntimeError:
            coro.close()  # type: ignore[attr-defined]  # no loop: nothing to do (sync tests)
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def desktop(self, title: str, body: str | None = None, sound: Any = ...) -> None:
        if notifications_enabled():
            self._spawn(desktop(title, body, sound))

    async def drain(self, timeout: float = 2.0) -> None:
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=timeout)
