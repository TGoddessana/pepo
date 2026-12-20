"""The oldest release of an agent's CLI that serves its ACP chat, checked before the chat starts
(contracts v2.14, docs/10-p5.html section 2). v2.12 only named the needed version after a start
had already failed. orca asks first (tmp/orca/src/main/acp/launch/acp-launch-version.ts:23-62,
main/agent-launch/preflight/agent-cli-version-probe.ts:34-135): it runs `<program> --version`,
reads the first version in what is printed, and refuses a release older than the floor of its
release line. An answer it cannot read lets the start go on ("Unknown versions permit launch").

- the version: the first semver in the output (shared/app-lifecycle/identity/app-version.ts:25-32);
- the floor: per release line. `opencode` serves ACP from 1.18.31 on its 1.x line and from 2.0.14
  on 2.x (acp-minimum-versions.ts:4-6); Cursor's dated builds need 2026.10.21 and its 2.x builds
  2.0.13 (:17-23);
- the probe: 5 s, 4 KiB of output at most, exit code 0.

The answer is remembered per program file (path, size, modification time), so a chat does not pay
for the question at every start and an updated CLI is asked again.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
from dataclasses import dataclass

PROBE_TIMEOUT_S = 5.0
MAX_OUTPUT = 4096

# app-version.ts:28-30: a sentence may end on the version ("GitHub Copilot CLI 1.0.109."); a
# fourth part may not follow it
_VERSION = re.compile(
    r"(?<![\w.-])v?(\d+\.\d+\.\d+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?)(?![\w+-]|\.\w)"
)


def parse_cli_version(output: str | None) -> str | None:
    m = _VERSION.search(output or "")
    return m.group(1) if m else None


def _split(version: str) -> tuple[list[str], list[str]]:
    core, _, rest = version.partition("+")[0].partition("-")
    return core.split("."), rest.split(".") if rest else []


def _cmp_id(a: str, b: str) -> int:
    if a.isdigit() and b.isdigit():
        return (int(a) > int(b)) - (int(a) < int(b))
    if a.isdigit() != b.isdigit():
        return -1 if a.isdigit() else 1
    return (a > b) - (a < b)


def compare_versions(left: str, right: str) -> int:
    """Semver order (app-version.ts:67-108): a release is newer than its prereleases."""
    lc, lp = _split(left)
    rc, rp = _split(right)
    for a, b in zip(lc, rc, strict=False):
        c = _cmp_id(a, b)
        if c:
            return c
    if not lp and not rp:
        return 0
    if not lp:
        return 1
    if not rp:
        return -1
    for a, b in zip(lp, rp, strict=False):
        c = _cmp_id(a, b)
        if c:
            return c
    return (len(lp) > len(rp)) - (len(lp) < len(rp))


def _major(version: str) -> int:
    head = version.strip().lstrip("vV").split(".")[0]
    return int(head) if head.isdigit() else -1


def cursor_minimum(version: str) -> str:
    """acp-minimum-versions.ts:9-23: Cursor's older builds are dated (2025.10.21); the unified
    CLI is 2.x semver."""
    return "2.0.13" if 2 <= _major(version) < 2000 else "2026.10.21"


def minimum_for(version: str, floors: tuple[str, ...], agent: str = "") -> str | None:
    """agent-cli-minimum-version.ts:5-18: the last floor whose major is not above this version's,
    else the first."""
    if agent == "cursor":
        return cursor_minimum(version)
    if not floors:
        return None
    fits = [f for f in floors if _major(f) <= _major(version)]
    return fits[-1] if fits else floors[0]


@dataclass(frozen=True)
class VersionCheck:
    status: str  # "ready" | "too_old" | "unknown" | "missing"
    version: str | None = None
    minimum: str | None = None


_cache: dict[tuple[str, int, int, tuple[str, ...]], str | None] = {}


async def read_version(
    program: str, args: tuple[str, ...], *, cwd: str | None, env: dict[str, str] | None
) -> tuple[str | None, bool]:
    """(the version, whether the program started)."""
    try:
        st = os.stat(program)
        key = (program, st.st_size, st.st_mtime_ns, args)
    except OSError:
        return None, False
    if key in _cache:
        return _cache[key], True
    try:
        proc = await asyncio.create_subprocess_exec(
            program,
            *args,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError:
        return None, False
    try:
        out, err = await asyncio.wait_for(proc.communicate(), PROBE_TIMEOUT_S)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        return None, True
    if proc.returncode != 0 or len(out) + len(err) > MAX_OUTPUT:
        return None, True
    version = parse_cli_version(f"{out.decode(errors='replace')}\n{err.decode(errors='replace')}")
    _cache[key] = version
    return version, True


async def check(
    program: str,
    *,
    agent: str,
    floors: tuple[str, ...],
    version_args: tuple[str, ...] = ("--version",),
    prefix_args: tuple[str, ...] = (),
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> VersionCheck:
    if not floors and agent != "cursor":
        return VersionCheck("unknown")
    version, started = await read_version(program, (*prefix_args, *version_args), cwd=cwd, env=env)
    if version is None:
        return VersionCheck("unknown" if started else "missing")
    minimum = minimum_for(version, floors, agent)
    if minimum is not None and compare_versions(version, minimum) < 0:
        return VersionCheck("too_old", version, minimum)
    return VersionCheck("ready", version, minimum)


def too_old_message(name: str, check: VersionCheck) -> str:
    return (
        f"{name} {check.version} is too old for a chat: it needs version {check.minimum} or"
        f" newer. Update {name} and send the message again."
    )
