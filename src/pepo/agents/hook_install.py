"""Managed status hooks: pepo's hook entries in an agent's own config file, for the agents that
read hooks from nowhere else (docs/10-p5.html section 4, pepo.agents.hook_specs).

Rules, all orca's (tmp/orca/src/main/agent-hooks/installation/configuration/hooks-json-write.ts and
the per-agent hook services):
- only pepo's own entries are touched: an entry is pepo's when its command has the marker;
- a file that cannot be parsed is never rewritten (status "error");
- an install first drops pepo's older entries, so it never stacks and a moved install heals;
- a write goes through a temp file in the same folder and keeps a symlinked config a symlink.

Nothing here runs unless the person asked for it: Settings > Agents, `pepo agent hooks install`,
or an agent already named in settings managed_agent_hooks when the daemon starts.
"""

from __future__ import annotations

import json
import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pepo.accounts.jsonfile import BackupRefused, write_text_atomic
from pepo.contracts.paths import PepoPaths
from pepo.contracts.rpc import AgentHookStatus, ErrorCode, RpcError

from .hook_specs import (
    HOOK_SPECS,
    MANAGED_HOOK_TIMEOUT_S,
    HookSpec,
    is_managed_command,
    managed_command,
)

COPILOT_TIMEOUT_S = 5  # copilot-managed-hook-definitions.ts:44
KIMI_START = "# >>> pepo-managed-kimi-hooks (managed by pepo; do not edit) >>>"
KIMI_END = "# <<< pepo-managed-kimi-hooks <<<"
OWN_FILE_STYLES = ("own-file", "copilot")


def get_spec(agent: str) -> HookSpec:
    spec = HOOK_SPECS.get(agent)
    if spec is None or spec.mode != "managed":
        raise RpcError(
            ErrorCode.INVALID_PARAMS,
            f"{agent} has no status hooks pepo installs"
            + (" (its hooks ride on each start)" if spec is not None else ""),
        )
    return spec


def config_path(spec: HookSpec, paths: PepoPaths, env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    moved = (env.get(spec.home_env) or "").strip() if spec.home_env else ""
    if moved:
        return Path(moved).expanduser().joinpath(*spec.home_env_path)
    return paths.agent_home.joinpath(*spec.path)


def pointer_file(paths: PepoPaths, spec: HookSpec) -> Path:
    """Style "pointer": pepo's own hooks file, which the agent's settings name."""
    return paths.home / "agent-hooks" / f"{spec.agent}-hooks.json"


# ---------------------------------------------------------------------------- JSON


class Unreadable(Exception):
    pass


def _read_json(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise Unreadable(f"Could not read {path.name}: {e.strerror or e}") from None
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        raise Unreadable(f"Could not parse {path.name}") from None
    if not isinstance(data, dict):
        raise Unreadable(f"{path.name} is not a JSON object")
    return data


def _write_text(path: Path, text: str, *, own: bool = False) -> None:
    """An agent's config can hold keys. The file keeps the mode it had (a new one is 0600), goes
    through a temp file of its own name and a rename, and a symlink stays a symlink
    (tmp/orca/src/main/agent-hooks/installation/configuration/hooks-json-write-async.ts:194-213).
    The version it replaces stays beside it as `<name>.bak` (orca hooks-json-write.ts:56-58),
    unless the file is pepo's alone (`own`): there is nothing of the person's in it to keep.
    """
    try:
        write_text_atomic(path, text, backup=not own)
    except BackupRefused as e:
        raise Unreadable(str(e)) from None


def _write_json(path: Path, data: dict[str, Any], *, own: bool = False) -> None:
    _write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", own=own)


def _definition(spec: HookSpec, event: str, command: str) -> dict[str, Any]:
    if spec.style == "cursor":
        # cursor/hook-service.ts:197: "Cursor requires command directly on the definition"
        return {"command": command, "timeout": MANAGED_HOOK_TIMEOUT_S}
    if spec.style == "copilot":
        return {"type": "command", "bash": command, "timeoutSec": COPILOT_TIMEOUT_S}
    timeout = MANAGED_HOOK_TIMEOUT_S * (1000 if spec.style == "gemini" else 1)
    hook = {"type": "command", "command": command, "timeout": timeout}
    out: dict[str, Any] = {"hooks": [hook]}
    return {"matcher": "*", **out} if event in spec.matcher else out


def _commands(definition: Any) -> list[str]:
    """Every command a definition runs, in any of the shapes above."""
    if not isinstance(definition, dict):
        return []
    found = [definition.get(k) for k in ("command", "bash", "powershell")]
    for hook in definition.get("hooks") or []:
        if isinstance(hook, dict):
            found.append(hook.get("command"))
    return [c for c in found if isinstance(c, str)]


def _without_managed(definitions: Any) -> list[Any]:
    """The person's definitions: pepo's hooks taken out, emptied definitions dropped."""
    out = []
    for d in definitions if isinstance(definitions, list) else []:
        if not isinstance(d, dict):
            out.append(d)
            continue
        if any(is_managed_command(d.get(k)) for k in ("command", "bash", "powershell")):
            continue
        hooks = d.get("hooks")
        if isinstance(hooks, list):
            kept = [
                h
                for h in hooks
                if not (isinstance(h, dict) and is_managed_command(h.get("command")))
            ]
            if not kept and hooks:
                continue
            d = {**d, "hooks": kept}
        out.append(d)
    return out


def _event_map(spec: HookSpec, config: dict[str, Any]) -> dict[str, Any]:
    hooks = config.get("hooks")
    if spec.style == "zcode":
        hooks = hooks.get("events") if isinstance(hooks, dict) else None
    return hooks if isinstance(hooks, dict) else {}


def _with_event_map(spec: HookSpec, config: dict[str, Any], events: dict[str, Any]) -> dict:
    out = dict(config)
    if spec.style == "zcode":
        inner = dict(out["hooks"]) if isinstance(out.get("hooks"), dict) else {}
        if events:
            inner["events"] = events
        else:
            inner.pop("events", None)
        if inner:
            out["hooks"] = inner
        else:
            out.pop("hooks", None)
        return out
    if events:
        out["hooks"] = events
    else:
        out.pop("hooks", None)
    return out


def _installed_json(spec: HookSpec, config: dict[str, Any]) -> dict[str, Any]:
    events = dict(_event_map(spec, config))
    for name in list(events):
        events[name] = _without_managed(events[name])
        if not events[name]:
            del events[name]
    for event in spec.events:
        command = managed_command(spec.agent, event)
        events[event] = [*events.get(event, []), _definition(spec, event, command)]
    out = _with_event_map(spec, config, events)
    if spec.style in ("cursor", "copilot"):
        out.setdefault("version", 1)  # cursor/hook-service.ts:207-210
    return out


def _removed_json(spec: HookSpec, config: dict[str, Any]) -> dict[str, Any]:
    events = dict(_event_map(spec, config))
    for name in list(events):
        events[name] = _without_managed(events[name])
        if not events[name]:
            del events[name]
    return _with_event_map(spec, config, events)


def _json_state(spec: HookSpec, config: dict[str, Any]) -> tuple[str, str | None]:
    events = _event_map(spec, config)
    missing, stale, any_managed = [], [], False
    for event in spec.events:
        commands = [c for d in events.get(event) or [] for c in _commands(d)]
        managed = [c for c in commands if is_managed_command(c)]
        any_managed = any_managed or bool(managed)
        if managed_command(spec.agent, event) in managed:
            continue
        (stale if managed else missing).append(event)
    if not missing and not stale:
        return "installed", None
    if not any_managed:
        return "not_installed", None
    parts = []
    if missing:
        parts.append(f"Managed hook missing for events: {', '.join(missing)}")
    if stale:
        parts.append(f"Hook command is out of date for events: {', '.join(stale)}")
    return "partial", "; ".join(parts)


# ---------------------------------------------------------------------------- Kimi TOML


def _toml_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _kimi_block(spec: HookSpec) -> str:
    """kimi-hook-config-toml.ts:115-121: one [[hooks]] table per event; SessionStart only for a
    resumed session, which is the one that says the agent is idle."""
    lines = [KIMI_START]
    for event in spec.events:
        lines += ["[[hooks]]", f'event = "{event}"']
        if event == "SessionStart":
            lines.append('matcher = "^resume$"')
        lines.append(f"command = {_toml_string(managed_command(spec.agent, event))}")
        lines.append(f"timeout = {MANAGED_HOOK_TIMEOUT_S}")
        lines.append("")
    lines.append(KIMI_END)
    return "\n".join(lines) + "\n"


def _kimi_split(text: str) -> tuple[str, str | None]:
    """(the person's text, pepo's block or None)."""
    start = text.find(KIMI_START)
    end = text.find(KIMI_END)
    if start == -1 or end == -1 or end < start:
        return text, None
    end += len(KIMI_END)
    if text[end : end + 1] == "\n":
        end += 1
    return text[:start] + text[end:], text[start:end]


def _kimi_read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except OSError as e:
        raise Unreadable(f"Could not read Kimi config.toml: {e.strerror or e}") from None


def _kimi_install(spec: HookSpec, path: Path) -> None:
    own, _old = _kimi_split(_kimi_read(path))
    try:
        parsed = tomllib.loads(own)
    except tomllib.TOMLDecodeError:
        raise Unreadable("Could not parse Kimi config.toml") from None
    body = own if own.endswith("\n") or not own else own + "\n"
    text = body + ("\n" if body and not body.endswith("\n\n") else "") + _kimi_block(spec)
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        # kimi/hook-service.ts:57: an inline `hooks = [...]` cannot take [[hooks]] tables after it
        inline = isinstance(parsed.get("hooks"), list)
        raise Unreadable(
            "Could not add pepo's [[hooks]] without making Kimi config.toml invalid."
            + (
                " Remove the inline `hooks = [...]` line or convert it to [[hooks]] tables."
                if inline
                else ""
            )
        ) from None
    _write_text(path, text)


def _kimi_state(spec: HookSpec, path: Path) -> tuple[str, str | None]:
    _own, block = _kimi_split(_kimi_read(path))
    if block is None:
        return "not_installed", None
    if block.strip() == _kimi_block(spec).strip():
        return "installed", None
    return "partial", "Hook command is out of date"


# ---------------------------------------------------------------------------- the three verbs


def _status(
    spec: HookSpec, paths: PepoPaths, state: str, detail: str | None, kept: bool
) -> AgentHookStatus:
    return AgentHookStatus(
        agent=spec.agent,
        mode="managed",
        state=state,  # type: ignore[arg-type]
        config_path=str(config_path(spec, paths)),
        events=list(spec.events),
        detail=detail,
        kept=kept,
    )


def _r2(spec: HookSpec) -> Any | None:
    """The module for the styles added in v2.14 (antigravity, amp, hermes, dsh, jcode, kiro,
    prime-agent), None for the styles above."""
    from . import hook_install_r2

    return hook_install_r2 if spec.style in hook_install_r2.R2_STYLES else None


def status(spec: HookSpec, paths: PepoPaths, *, kept: bool = False) -> AgentHookStatus:
    path = config_path(spec, paths)
    try:
        r2 = _r2(spec)
        if r2 is not None:
            state, detail = r2.state(spec, paths)
            if state == "installed":
                detail = r2.needs(spec)
        elif spec.style == "kimi-toml":
            state, detail = _kimi_state(spec, path)
        elif spec.style == "pointer":
            state, detail = _pointer_state(spec, paths, path)
        else:
            state, detail = _json_state(spec, _read_json(path))
    except Unreadable as e:
        return _status(spec, paths, "error", str(e), kept)
    return _status(spec, paths, state, detail, kept)


def _pointer_state(spec: HookSpec, paths: PepoPaths, path: Path) -> tuple[str, str | None]:
    own = pointer_file(paths, spec)
    named = _read_json(path).get(spec.pointer_key or "")
    if not named:
        return "not_installed", None
    if named != str(own):
        return "error", f"{spec.pointer_key} in {path.name} names another file: {named}"
    return _json_state(spec, _read_json(own))


def install(spec: HookSpec, paths: PepoPaths, *, kept: bool = True) -> AgentHookStatus:
    path = config_path(spec, paths)
    try:
        r2 = _r2(spec)
        if r2 is not None:
            r2.install(spec, paths)
        elif spec.style == "kimi-toml":
            _kimi_install(spec, path)
        elif spec.style == "pointer":
            own = pointer_file(paths, spec)
            config = _read_json(path)
            named = config.get(spec.pointer_key or "")
            if named and named != str(own):
                # muse/hook-settings.ts:79-80: one managed hooks file; never take another tool's
                raise Unreadable(
                    f"{spec.pointer_key} in {path.name} already names another file: {named}"
                )
            _write_json(own, _installed_json(spec, {}), own=True)
            if named != str(own):
                _write_json(path, {**config, spec.pointer_key: str(own)})
        else:
            alone = spec.style in OWN_FILE_STYLES
            base = {} if alone else _read_json(path)
            _write_json(path, _installed_json(spec, base), own=alone)
    except Unreadable as e:
        return _status(spec, paths, "error", str(e), kept)
    return status(spec, paths, kept=kept)


def remove(spec: HookSpec, paths: PepoPaths) -> AgentHookStatus:
    path = config_path(spec, paths)
    try:
        r2 = _r2(spec)
        if r2 is not None:
            r2.remove(spec, paths)
        elif spec.style == "kimi-toml":
            own, block = _kimi_split(_kimi_read(path))
            if block is not None:
                _write_text(path, own.rstrip("\n") + "\n" if own.strip() else "")
        elif spec.style == "pointer":
            own_file = pointer_file(paths, spec)
            config = _read_json(path)
            if config.get(spec.pointer_key or "") == str(own_file):
                config.pop(spec.pointer_key or "", None)
                _write_json(path, config)
            own_file.unlink(missing_ok=True)
        elif spec.style in OWN_FILE_STYLES:
            path.unlink(missing_ok=True)  # the file is pepo's alone
        elif path.exists():
            config = _read_json(path)
            cleaned = _removed_json(spec, config)
            if cleaned != config:
                _write_json(path, cleaned)
    except Unreadable as e:
        return _status(spec, paths, "error", str(e), False)
    return status(spec, paths, kept=False)


def reconcile(paths: PepoPaths, kept: list[str]) -> list[AgentHookStatus]:
    """Daemon start: the agents the person keeps hooks for get them again when a file lost them
    or the install moved (orca managed-agent-hook-startup.ts). An agent that is not kept is left
    alone, also when its config still has pepo's entries."""
    out = []
    for agent in kept:
        spec = HOOK_SPECS.get(agent)
        if spec is None or spec.mode != "managed":
            continue
        now = status(spec, paths, kept=True)
        out.append(now if now.state in ("installed", "error") else install(spec, paths))
    return out
