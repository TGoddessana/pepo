"""Folders the person's shell has on its PATH and the daemon does not have yet.

The daemon keeps the PATH of the shell that started it. Install Claude Code, Codex, git or gh
afterwards, into a folder that shell did not know, and the daemon would keep answering "Not on
your PATH" until it is restarted. So before it looks for an agent (agent.detect) and when `git` is
missing, the daemon asks the login shell for its PATH and adds what is new.

orca does the same for its app, which starts without any shell PATH:
tmp/orca/src/main/startup/shell-environment/hydrate-shell-path.ts:207 (hydrateShellPath, cached,
forced again after a tool is installed), shell-path-probe.ts:47-63 (the `-ilc` printf probe between
two markers), :33-36 (own session, so an interactive shell cannot take a terminal) and
ipc/command-path/agent-detection-shell-path.ts:11-22 ("Daemon/SSH PATH may omit agents available in
the user's shell").

Where pepo differs, and why:
- orca puts the shell's folders first (hydrate-shell-path.ts:300-330), because its own PATH is a
  guess. pepo's PATH is the real PATH of the shell the person started it from (an activated
  virtualenv, direnv), so that order stays and the new folders go to the end.
- One probe per PROBE_TTL_S at most, and only when something is missing: there is no "force"
  argument in agent.detect, and a login shell with a heavy profile takes a second or more.
- PEPO_NO_SHELL_PATH=1 turns it off (tests never run the real login shell).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import signal
import sys
import time
from pathlib import Path

log = logging.getLogger("pepo.daemon.shell_path")

ENV_OFF = "PEPO_NO_SHELL_PATH"
# orca: PROBE_MARKER_ENV_VAR (hydrate-shell-path.ts:31), so a heavy profile can skip its
# multiplexer or prompt when it sees the probe
ENV_PROBE_MARKER = "PEPO_SHELL_PATH_PROBE"
MARK = "__PEPO_SHELL_PATH__"  # orca: SHELL_PATH_DELIMITER (shell-path-probe.ts:5)
PROBE_TIMEOUT_S = (
    10.0  # orca: SPAWN_TIMEOUT_MS (hydrate-shell-path.ts:13), loaded profiles take 6-7 s
)
PROBE_TTL_S = 30.0  # orca: LOCAL_UNREADY_PREFLIGHT_TTL_MS (preflight/agent-detection.ts:80)

# CSI, OSC and two-byte escapes a profile's banner or prompt can leak into the output
# (orca: parseCapturedPath strips them first, shell-path-probe.ts:8)
_ESCAPES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")

_last_probe = float("-inf")
_lock: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None  # one lock per event loop


def login_shell(environ: dict[str, str] | None = None) -> str:
    """orca: resolveProfileLoadingShell (hydrate-shell-path.ts:63-64)."""
    env = os.environ if environ is None else environ
    return env.get("SHELL") or ("/bin/zsh" if sys.platform == "darwin" else "/bin/bash")


def probe_argv(shell: str) -> list[str]:
    """orca: shellPathProbeCommand (shell-path-probe.ts:47-63)."""
    if Path(shell).name.lower() == "nu":
        # Nushell keeps PATH as a list: a POSIX "$PATH" would print the text itself
        command = (
            f"print -n '{MARK}'; print -n ($env.PATH | str join (char esep)); print -n '{MARK}'"
        )
    else:
        command = f"printf '%s' '{MARK}'; printf '%s' \"$PATH\"; printf '%s' '{MARK}'"
    return [shell, "-ilc", command]


def parse(stdout: str) -> list[str]:
    """The PATH folders between the two markers, in order, each once (orca: parseCapturedPath)."""
    text = _ESCAPES.sub("", stdout)
    first = text.find(MARK)
    second = text.find(MARK, first + len(MARK)) if first != -1 else -1
    if second == -1:
        return []
    seen: dict[str, None] = {}
    for part in text[first + len(MARK) : second].split(os.pathsep):
        if part.strip():
            seen.setdefault(part.strip(), None)
    return list(seen)


async def probe(shell: str | None = None, timeout: float = PROBE_TIMEOUT_S) -> list[str]:
    """Ask the login shell for its PATH. Empty when it cannot be read (no shell, a profile that
    hangs past the timeout, no markers in the output)."""
    argv = probe_argv(shell or login_shell())
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={**os.environ, ENV_PROBE_MARKER: "1"},
            start_new_session=True,  # an -i shell must not reach a terminal (shell-path-probe.ts:33)
        )
    except OSError as e:
        log.info("shell PATH probe could not start %s: %s", argv[0], e)
        return []
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except (TimeoutError, asyncio.CancelledError) as e:
        # the whole session: what the profile started must not outlive the probe
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            await proc.wait()
        if isinstance(e, asyncio.CancelledError):
            raise
        log.info("shell PATH probe timed out after %.0fs (%s)", timeout, argv[0])
        return []
    return parse(out.decode("utf-8", "replace"))


def merge(segments: list[str], environ: dict[str, str] | None = None) -> list[str]:
    """Add the folders the PATH does not have yet, after the ones it has. Returns what was added."""
    env = os.environ if environ is None else environ
    current = [p for p in env.get("PATH", os.defpath).split(os.pathsep) if p]
    have = set(current)
    added = [s for s in dict.fromkeys(segments) if s not in have]
    if added:
        env["PATH"] = os.pathsep.join([*current, *added])
    return added


async def refresh(*, force: bool = False) -> list[str]:
    """Probe the login shell and add its new folders to this process's PATH. At most one probe per
    PROBE_TTL_S unless `force`. Returns the folders added (empty most of the time)."""
    global _last_probe, _lock
    if os.environ.get(ENV_OFF) == "1":
        return []
    loop = asyncio.get_running_loop()
    if _lock is None or _lock[0] is not loop:
        _lock = (loop, asyncio.Lock())
    async with _lock[1]:  # callers that arrive together share one probe
        if not force and time.monotonic() - _last_probe < PROBE_TTL_S:
            return []
        segments = await probe()
        _last_probe = time.monotonic()
        added = merge(segments)
        if added:
            log.info("PATH: added from the login shell: %s", os.pathsep.join(added))
        return added


async def refresh_if_missing(commands) -> list[str]:
    """refresh() when one of these commands is not on the PATH now (looking is cheap, the probe is
    not). orca hydrates before every agent detection (agent-detection-shell-path.ts:11-22)."""
    import shutil

    if all(shutil.which(c) for c in commands):
        return []
    return await refresh()


def reset_for_tests() -> None:
    global _last_probe, _lock
    _last_probe = float("-inf")
    _lock = None
