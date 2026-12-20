"""Per-run status hooks for Codex terminals (docs/10-p5.html section 4).

Codex reads hooks from the config layers of one invocation, and `-c key=value` is such a layer, so
`-c hooks.<Event>=[...]` adds pepo's hook to this start alone and leaves ~/.codex untouched. Codex
runs a hook only once it is trusted, and trust is a hash it keeps per hook
(`hooks.state."<key>".trusted_hash`). pepo asks Codex itself for the hash of the hooks it is about
to pass: it starts `codex ... app-server` with the same flags, calls hooks/list, and reads the key
and currentHash of the hooks whose source is the session flags. Those go back in as
`-c hooks.state={...}` on the real start. Nothing is written anywhere, and no other hook is trusted
by it (unlike `--dangerously-bypass-hook-trust`).

Checked against codex-cli 0.178.0 (docs/10 section 7): the hooks appear with source
"sessionFlags", untrusted without the state entry and trusted with it.

orca instead writes ~/.codex/hooks.json and its trust entries into ~/.codex/config.toml
(tmp/orca/src/main/codex/hooks/, tmp/orca/src/main/codex/trust/hooks/); pepo's rule is that a hook
rides on the start when the agent has a way to take it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os

from .hook_specs import (
    HOOK_SPECS,
    MANAGED_HOOK_TIMEOUT_S,
    PERMISSION_HOOK_TIMEOUT_S,
    per_run_command,
)

log = logging.getLogger("pepo.agents")

PROBE_TIMEOUT_S = 12.0
SESSION_FLAGS = "sessionFlags"
_cache: dict[tuple[str, ...], list[str]] = {}


def _toml_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def codex_hook_flags(source: str = "codex", python: str | None = None) -> list[str]:
    """`-c hooks.<Event>=[{hooks=[{type="command",command="...",timeout=10}]}]` per event."""
    spec = HOOK_SPECS["codex"]
    flags: list[str] = []
    for event in spec.events:
        command = _toml_string(per_run_command(source, event, python))
        # v2.14: a supervised worker's PermissionRequest waits for pepo's answer
        timeout = (
            PERMISSION_HOOK_TIMEOUT_S if event == "PermissionRequest" else MANAGED_HOOK_TIMEOUT_S
        )
        hook = f'{{type="command",command={command},timeout={timeout}}}'
        matcher = 'matcher="*",' if event in spec.matcher else ""
        flags += ["-c", f"hooks.{event}=[{{{matcher}hooks=[{hook}]}}]"]
    return flags


async def _list_session_hooks(
    base: list[str], flags: list[str], cwd: str, env: dict[str, str]
) -> list[dict]:
    proc = await asyncio.create_subprocess_exec(
        *base,
        *flags,
        "app-server",
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=16 * 1024 * 1024,
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
        for msg in (
            {
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": "pepo", "title": "pepo", "version": "1"},
                    "capabilities": {"experimentalApi": True},
                },
            },
            {"method": "initialized"},
            {"id": 2, "method": "hooks/list", "params": {"cwds": [cwd]}},
        ):
            proc.stdin.write(json.dumps(msg).encode() + b"\n")
        await proc.stdin.drain()
        while True:
            line = await proc.stdout.readline()
            if not line:
                return []
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") != 2:
                continue
            data = (msg.get("result") or {}).get("data") or []
            hooks = data[0].get("hooks") if data and isinstance(data[0], dict) else []
            return [h for h in hooks or [] if isinstance(h, dict)]
    finally:
        with contextlib.suppress(Exception):
            proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 3.0)
        except (TimeoutError, asyncio.CancelledError):
            with contextlib.suppress(ProcessLookupError):
                proc.kill()


def trust_flag(hooks: list[dict]) -> list[str]:
    """`-c hooks.state={"<key>"={trusted_hash="<hash>"},...}` for the session-flag hooks."""
    entries = [
        f"{_toml_string(str(h['key']))}={{trusted_hash={_toml_string(str(h['currentHash']))}}}"
        for h in hooks
        if h.get("source") == SESSION_FLAGS and h.get("key") and h.get("currentHash")
    ]
    return ["-c", "hooks.state={" + ",".join(entries) + "}"] if entries else []


async def codex_hook_args(
    base: list[str],
    *,
    cwd: str,
    env: dict[str, str] | None = None,
    source: str = "codex",
    python: str | None = None,
) -> list[str]:
    """The flags that give one Codex start pepo's status hooks, trusted. [] when Codex cannot say
    the hashes (an older Codex, a start that fails): the agent then runs without hooks and its
    state is not read, which pepo shows; it is never a reason to refuse the start."""
    flags = codex_hook_flags(source, python)
    key = (*base, *flags)
    if key in _cache:
        return list(_cache[key])
    try:
        hooks = await asyncio.wait_for(
            _list_session_hooks(base, flags, cwd, {**os.environ, **(env or {})}), PROBE_TIMEOUT_S
        )
    except (TimeoutError, OSError) as e:
        log.warning("could not ask Codex for its hook hashes: %s", e)
        return []
    trust = trust_flag(hooks)
    if not trust:
        log.warning("Codex listed none of pepo's hooks: starting it without status hooks")
        return []
    _cache[key] = [*flags, *trust]
    return list(_cache[key])
