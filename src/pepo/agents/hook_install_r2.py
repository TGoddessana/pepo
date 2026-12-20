"""Managed status hooks for the agents added in v2.14 (docs/10-p5.html section 4): antigravity,
amp, hermes, dsh, jcode, kiro and prime-agent. pepo.agents.hook_install has the rules every
installer follows (only pepo's own entries, never an unreadable file, nothing unless the person
asked) and calls the three verbs here for these styles.

Each installer writes what orca's writes, in the same place and shape, with pepo's command in it:

- antigravity: a bundle named "pepo-status" in ~/.gemini/config/hooks.json, five events, each
  command `/bin/sh -c '...'` that first prints the no-op answer agy expects; and agy's `title`
  slot (or `statusLine` when the title is the person's) for idle conversation changes
  (tmp/orca/src/main/antigravity/hook-service.ts, hooks-json-bundle.ts, hook-command.ts,
  tui-state-settings.ts);
- amp: one plugin file in ~/.config/amp/plugins (main/amp/hook-service.ts);
- hermes: a plugin folder under $HERMES_HOME/plugins, enabled in config.yaml, with pepo's
  variables added to terminal.client_env_passthrough (main/hermes/hook-service.ts,
  hermes-config-yaml.ts);
- dsh: a marked block in $DSH_HOME/cordis.patch.yml that loads DSH's Claude-hooks package with
  pepo's own hooks file (main/dsh/hook-service.ts, dsh-home-patch.ts, hook-settings.ts);
- jcode: the [hooks] table of $JCODE_HOME/config.toml, each event running pepo's script, which
  reads jcode's JCODE_HOOK_* variables (main/jcode/hook-service.ts, hook-config.ts);
- kiro: pepo's own hooks file in $KIRO_HOME/hooks (kiro-cli V3) and a hook per event in each
  agent file under $KIRO_HOME/agents (V2) (main/kiro/hook-service.ts, hook-settings.ts,
  standalone-hook-settings.ts);
- prime-agent: the Pi extension in ~/.prime/agent/extensions, never over a file of that name the
  person wrote (main/pi/managed-extensions/titlebar-extension-service.ts:108-153).

Not ported from these installers: Windows scripts, remote (ssh) installs, Hermes named profiles
and gateway reload (pepo edits the one home it is given). orca's check that every DSH profile
carries the hooks packages is pepo.agents.dsh_packages; a jcode array spread over several lines
is edited element by element, as orca does (hook-command-array.ts).
"""

from __future__ import annotations

import json
import re
import shlex
import stat
import tomllib
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

from pepo.accounts.jsonfile import BackupRefused, write_text_atomic
from pepo.contracts.paths import PepoPaths

from .hook_install import Unreadable, config_path
from .hook_specs import (
    MANAGED_HOOK_TIMEOUT_S,
    MARKER,
    HookSpec,
    hook_argv,
    is_managed_command,
    managed_command,
)

R2_STYLES = ("antigravity", "dsh", "jcode", "kiro", "plugin-file", "hermes")
PLUGIN_MARKER = "Managed by pepo. Do not edit; changes may be overwritten."


def asset_text(rel: str) -> str:
    """One shipped plugin file (pepo/agents/plugin_assets, built by tools/orca-plugin-port)."""
    return resources.files("pepo.agents").joinpath("plugin_assets", *rel.split("/")).read_text()


def scripts_dir(paths: PepoPaths) -> Path:
    """pepo's own hook scripts and files (orca: ~/.orca/agent-hooks)."""
    return paths.home / "agent-hooks"


def _read_text(path: Path, what: str) -> str | None:
    try:
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        raise Unreadable(f"Could not read {what}: {getattr(e, 'strerror', None) or e}") from None


def _read_json(path: Path, what: str) -> dict[str, Any]:
    text = _read_text(path, what)
    if text is None or not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        raise Unreadable(f"Could not parse {what}") from None
    if not isinstance(data, dict):
        raise Unreadable(f"{what} is not a JSON object")
    return data


def _write_config(path: Path, text: str) -> None:
    """A file the person also writes: the version pepo replaces stays as `<name>.bak` (orca
    hooks-json-write.ts:56-58, dsh/hook-service.ts:111 "Reuse atomic replacement and backups")."""
    try:
        write_text_atomic(path, text, backup=True)
    except BackupRefused as e:
        raise Unreadable(str(e)) from None


def _write_json(path: Path, data: dict[str, Any], *, own: bool = False) -> None:
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if own:  # a file that is pepo's alone: nothing of the person's to keep a copy of
        write_text_atomic(path, text)
    else:
        _write_config(path, text)


def _write_script(path: Path, text: str) -> None:
    write_text_atomic(path, text, mode=stat.S_IRWXU)


def _config_path(spec: HookSpec, paths: PepoPaths) -> Path:
    return config_path(spec, paths)


# ---------------------------------------------------------------------------- antigravity

AGY_BUNDLE = "pepo-status"  # hook-events.ts:1 ANTIGRAVITY_HOOK_BUNDLE_NAME ("orca-status")
AGY_TOOL_EVENTS = ("PreToolUse", "PostToolUse")
AGY_TUI_SCRIPT = "antigravity-tui-state.sh"


def agy_command(event: str) -> str:
    """hook-command.ts:27-37 and hook-script.ts:68-79. agy reads the hook's stdout as its answer:
    Stop wants {"decision":""}, PreToolUse wants nothing (any JSON, even {}, overrides agy's own
    reviewer), every other event {}. agy's ACP host splits the command into argv, so the shell
    must be the program."""
    if event == "Stop":
        answer = 'printf \'{"decision":""}\\n\'; '
    elif event == "PreToolUse":
        answer = ""
    else:
        answer = "printf '{}\\n'; "
    return f"/bin/sh -c {shlex.quote(answer + managed_command('antigravity', event))}"


def _agy_definition(event: str) -> dict[str, Any]:
    """hooks-json-bundle.ts:158-166 (buildEventDefinition): tool events take a matcher."""
    hook = {"type": "command", "command": agy_command(event), "timeout": MANAGED_HOOK_TIMEOUT_S}
    return {"matcher": "*", "hooks": [hook]} if event in AGY_TOOL_EVENTS else hook


def _commands_of(definition: Any) -> list[str]:
    if not isinstance(definition, dict):
        return []
    found = [definition.get(k) for k in ("command", "bash", "powershell")]
    for hook in definition.get("hooks") or []:
        if isinstance(hook, dict):
            found.append(hook.get("command"))
    action = definition.get("action")
    if isinstance(action, dict):
        found.append(action.get("command"))
    return [c for c in found if isinstance(c, str)]


def _is_ours(definition: Any) -> bool:
    return any(is_managed_command(c) for c in _commands_of(definition))


def _without_ours(definitions: Any) -> list[Any]:
    """The person's definitions: pepo's hooks taken out, an emptied definition dropped."""
    out = []
    for d in definitions if isinstance(definitions, list) else []:
        if not isinstance(d, dict):
            out.append(d)
            continue
        if is_managed_command(d.get("command")):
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


def tui_state_script(python: str | None = None) -> str:
    """tui-state-script.ts:44-96: agy runs its title command with the TUI's state on stdin. When
    the terminal sits idle on another conversation (/resume, /clear) pepo is told once, and the
    script prints nothing so agy keeps its own title."""
    run = shlex.join(hook_argv("antigravity", "TuiConversationChanged", python))
    return "\n".join(
        [
            "#!/bin/sh",
            f"# {PLUGIN_MARKER}",
            '[ -n "${PEPO_AGENT_SESSION_ID:-}" ] || exit 0',
            "payload=",
            'while IFS= read -r pepo_line || [ -n "$pepo_line" ]; do'
            ' payload="${payload}${pepo_line}"; [ "${#payload}" -le 65536 ] || exit 0; done',
            'case "$payload" in'
            ' *\'"agent_state":"idle"\'*|*\'"agent_state": "idle"\'*) ;; *) exit 0 ;; esac',
            "pepo_conv_id=",
            'case "$payload" in',
            '  *\'"conversation_id":"\'*)'
            " pepo_conv_id=${payload#*'\"conversation_id\":\"'}; pepo_conv_id=${pepo_conv_id%%'\"'*} ;;",
            '  *\'"conversation_id": "\'*)'
            " pepo_conv_id=${payload#*'\"conversation_id\": \"'}; pepo_conv_id=${pepo_conv_id%%'\"'*} ;;",
            "esac",
            'case "$pepo_conv_id" in',
            "  ''|*[!0-9A-Fa-f-]*) exit 0 ;;",
            "esac",
            '[ "${#pepo_conv_id}" -eq 36 ] || exit 0',
            'pepo_stamp_dir="${PEPO_HOME:-$HOME/.pepo}/run/agent-hooks"',
            'pepo_stamp_file="${pepo_stamp_dir}/agy-conv-${PEPO_AGENT_SESSION_ID}"',
            "pepo_stamp_prev=",
            '[ -r "$pepo_stamp_file" ] && IFS= read -r pepo_stamp_prev <"$pepo_stamp_file"'
            " 2>/dev/null || :",
            '[ "$pepo_stamp_prev" = "$pepo_conv_id" ] && exit 0',
            'if printf \'{"conversation_id":"%s","agent_state":"idle"}\' "$pepo_conv_id"'
            f" | {run} >/dev/null 2>&1; then",
            '  [ -d "$pepo_stamp_dir" ] || mkdir -m 700 -p "$pepo_stamp_dir" 2>/dev/null || :',
            "  umask 077",
            '  printf \'%s\\n\' "$pepo_conv_id" >"${pepo_stamp_file}.$$" 2>/dev/null'
            ' && mv -f "${pepo_stamp_file}.$$" "$pepo_stamp_file" 2>/dev/null'
            ' || rm -f "${pepo_stamp_file}.$$" 2>/dev/null',
            "fi",
            "exit 0",
            "",
        ]
    )


def _agy_settings_path(paths: PepoPaths) -> Path:
    return paths.agent_home / ".gemini" / "antigravity-cli" / "settings.json"


def agy_tui_command(paths: PepoPaths) -> str:
    """tui-state-settings.ts:33-34: outside pepo the command exits at once, without reading."""
    script = shlex.quote(str(scripts_dir(paths) / AGY_TUI_SCRIPT))
    inner = f'{MARKER} if [ -n "${{PEPO_AGENT_SESSION_ID-}}" ]; then {script} || :; fi'
    return f"/bin/sh -c {shlex.quote(inner)}"


def _agy_slot(config: dict[str, Any], command: str) -> tuple[str, dict[str, Any]] | None:
    """tui-state-settings.ts:47-65: the slot pepo already has, else `title` (silent when the
    command prints nothing), else `statusLine` stacked on agy's own. None when both are the
    person's."""
    slots = (
        ("title", {"type": "command", "command": command}),
        ("statusLine", {"type": "command", "command": command, "stack_with_default": True}),
    )
    for key, entry in slots:
        if _is_ours(config.get(key)):
            return key, entry
    for key, entry in slots:
        if key not in config:
            return key, entry
    return None


def _agy_install(spec: HookSpec, paths: PepoPaths) -> None:
    path = _config_path(spec, paths)
    config = _read_json(path, "Antigravity hooks.json")
    bundle = config.get(AGY_BUNDLE)
    bundle = dict(bundle) if isinstance(bundle, dict) else {}
    for name in list(bundle):
        if isinstance(bundle[name], list):
            bundle[name] = _without_ours(bundle[name])
            if not bundle[name]:
                del bundle[name]
    for event in spec.events:
        current = bundle.get(event) if isinstance(bundle.get(event), list) else []
        bundle[event] = [*current, _agy_definition(event)]
    _write_json(path, {**config, AGY_BUNDLE: bundle})
    # the title slot: a settings file that is a symlink or unreadable is left alone
    settings = _agy_settings_path(paths)
    try:
        if settings.is_symlink():
            return
        current = _read_json(settings, "Antigravity settings.json")
    except Unreadable:
        return
    slot = _agy_slot(current, agy_tui_command(paths))
    if slot is None:
        return
    _write_script(scripts_dir(paths) / AGY_TUI_SCRIPT, tui_state_script())
    key, entry = slot
    if current.get(key) != entry:
        _write_json(settings, {**current, key: entry})


def _agy_remove(spec: HookSpec, paths: PepoPaths) -> None:
    path = _config_path(spec, paths)
    if path.exists():
        config = _read_json(path, "Antigravity hooks.json")
        bundle = config.get(AGY_BUNDLE)
        if isinstance(bundle, dict):
            cleaned = {}
            for name, defs in bundle.items():
                kept = _without_ours(defs) if isinstance(defs, list) else defs
                if kept or not isinstance(defs, list):
                    cleaned[name] = kept
            out = {k: v for k, v in config.items() if k != AGY_BUNDLE}
            if cleaned:
                out[AGY_BUNDLE] = cleaned
            if out != config:
                _write_json(path, out)
    settings = _agy_settings_path(paths)
    try:
        if settings.exists() and not settings.is_symlink():
            current = _read_json(settings, "Antigravity settings.json")
            kept = {
                k: v
                for k, v in current.items()
                if not (k in ("title", "statusLine") and _is_ours(v))
            }
            if kept != current:
                _write_json(settings, kept)
    except Unreadable:
        pass
    (scripts_dir(paths) / AGY_TUI_SCRIPT).unlink(missing_ok=True)


def _agy_state(spec: HookSpec, paths: PepoPaths) -> tuple[str, str | None]:
    config = _read_json(_config_path(spec, paths), "Antigravity hooks.json")
    bundle = config.get(AGY_BUNDLE)
    bundle = bundle if isinstance(bundle, dict) else {}
    missing, stale, any_ours = [], [], False
    for event in spec.events:
        commands = [c for d in bundle.get(event) or [] for c in _commands_of(d)]
        ours = [c for c in commands if is_managed_command(c)]
        any_ours = any_ours or bool(ours)
        if agy_command(event) in ours:
            continue
        (stale if ours else missing).append(event)
    if not missing and not stale:
        return "installed", None
    if not any_ours:
        return "not_installed", None
    parts = []
    if missing:
        parts.append(f"Managed hook missing for events: {', '.join(missing)}")
    if stale:
        parts.append(f"Hook command is out of date for events: {', '.join(stale)}")
    return "partial", "; ".join(parts)


# ---------------------------------------------------------------------------- plugin file


def _plugin_state(spec: HookSpec, paths: PepoPaths) -> tuple[str, str | None]:
    """amp/managed-plugin-install-status.ts:37-92 and titlebar-extension-service.ts:108-125: a
    file of that name without pepo's marker is the person's and is never replaced."""
    path = _config_path(spec, paths)
    text = _read_text(path, path.name)
    if text is None:
        return "not_installed", None
    if PLUGIN_MARKER not in text:
        return "partial", f"{path.name} exists but is not pepo's; pepo does not replace it"
    if text != asset_text(spec.plugin or ""):
        return "partial", "The plugin file is out of date"
    return "installed", None


def _plugin_install(spec: HookSpec, paths: PepoPaths) -> None:
    path = _config_path(spec, paths)
    text = _read_text(path, path.name)
    if text is not None and PLUGIN_MARKER not in text:
        return  # the person's own file: status says so
    source = asset_text(spec.plugin or "")
    if text != source:
        write_text_atomic(path, source, mode=0o644 if text is None else None)


def _plugin_remove(spec: HookSpec, paths: PepoPaths) -> None:
    path = _config_path(spec, paths)
    text = _read_text(path, path.name)
    if text is not None and PLUGIN_MARKER in text:
        path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------- hermes

HERMES_PLUGIN = "pepo-status"  # hermes-managed-plugin-source.ts:12 ("orca-status")
# the variables a Hermes client must pass on to the gateway that runs its session
# (hermes-managed-plugin-source.ts:29-37 HERMES_CLIENT_ENV_PASSTHROUGH, pepo's names)
HERMES_PASSTHROUGH = (
    "PEPO_TERMINAL_ID",
    "PEPO_AGENT_SESSION_ID",
    "PEPO_CALLER",
    "PEPO_CALLER_TOKEN",
    "PEPO_SOCKET",
    "PEPO_HOME",
    "PEPO_WORKTREE_ID",
)


def _hermes_dir(spec: HookSpec, paths: PepoPaths) -> Path:
    return _config_path(spec, paths).parent / "plugins" / HERMES_PLUGIN


def _hermes_files(spec: HookSpec) -> dict[str, str]:
    base = spec.plugin or "hermes"
    return {
        "plugin.yaml": asset_text(f"{base}/plugin.yaml"),
        "__init__.py": asset_text(f"{base}/init.py.txt"),
    }


def _hermes_plugin_state(spec: HookSpec, paths: PepoPaths) -> tuple[str, str | None]:
    """hermes-home-filesystem.ts:77-125: "managed" (both files, both pepo's), "unmanaged" (a file
    of the person's is in the way), "absent", or "stale"."""
    folder = _hermes_dir(spec, paths)
    ours, other = 0, False
    current = True
    for name, source in _hermes_files(spec).items():
        text = _read_text(folder / name, f"Hermes plugin {name}")
        if text is None:
            continue
        if PLUGIN_MARKER in text:
            ours += 1
            current = current and text == source
        else:
            other = True
    if other:
        return "unmanaged", f"Hermes {HERMES_PLUGIN} plugin exists but is not pepo's"
    if ours == 2:
        return ("managed", None) if current else ("stale", "The plugin files are out of date")
    return "absent", "pepo's Hermes plugin files are missing"


def _strings(value: Any) -> list[str] | None:
    if value is None:
        return []
    if isinstance(value, list) and all(isinstance(x, str) for x in value):
        return list(value)
    return None


def _hermes_load(text: str | None) -> dict[str, Any]:
    import yaml

    if text is None or not text.strip():
        return {}
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise Unreadable(f"Could not parse Hermes config.yaml: {e}".split("\n")[0]) from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise Unreadable("Hermes config.yaml root must be a mapping")
    return data


def hermes_wanted(config: dict[str, Any], install: bool) -> dict[str, Any]:
    """hermes-config-yaml.ts:47-110 (enablePlugin, disablePlugin, updatePassthrough): the plugin
    in plugins.enabled and out of plugins.disabled, pepo's variables in
    terminal.client_env_passthrough when that list is one pepo can read."""
    out = dict(config)
    plugins = dict(out["plugins"]) if isinstance(out.get("plugins"), dict) else {}
    enabled = _strings(plugins.get("enabled"))
    disabled = _strings(plugins.get("disabled"))
    if install:
        enabled = enabled or []
        plugins["enabled"] = enabled if HERMES_PLUGIN in enabled else [*enabled, HERMES_PLUGIN]
        if disabled is None:
            plugins[
                "disabled"
            ] = []  # "Match Hermes' loader: malformed disabled lists behave as empty"
        elif HERMES_PLUGIN in disabled:
            plugins["disabled"] = [n for n in disabled if n != HERMES_PLUGIN]
        out["plugins"] = plugins
    elif isinstance(out.get("plugins"), dict) and enabled is not None and "enabled" in plugins:
        plugins["enabled"] = [n for n in enabled if n != HERMES_PLUGIN]
        out["plugins"] = plugins
    terminal = out.get("terminal")
    if terminal is None or isinstance(terminal, dict):
        terminal = dict(terminal or {})
        names = _strings(terminal.get("client_env_passthrough"))
        if names is not None:
            if install:
                wanted = [*names, *[n for n in HERMES_PASSTHROUGH if n not in names]]
            else:
                wanted = [n for n in names if n not in HERMES_PASSTHROUGH]
            if wanted != names:
                terminal["client_env_passthrough"] = wanted
                out["terminal"] = terminal
    return out


def _line_end(text: str, at: int) -> int:
    """The index of the newline that ends the line `at` is on (len(text) on the last line)."""
    end = text.find("\n", at)
    return len(text) if end == -1 else end


def _add_lines(text: str, at: int, lines: str) -> str:
    """`lines` put after the line that ends at `at`, with the file's own line endings."""
    if text[max(0, at - 1) : at] == "\r":
        return text[: at - 1] + "\r\n" + lines.replace("\n", "\r\n") + text[at - 1 :]
    return text[:at] + "\n" + lines + text[at:]


def _yaml_child(mapping: Any, key: str) -> tuple[Any, Any] | None:
    import yaml

    if not isinstance(mapping, yaml.MappingNode):
        return None
    for key_node, value_node in mapping.value:
        if isinstance(key_node, yaml.ScalarNode) and key_node.value == key:
            return key_node, value_node
    return None


def _yaml_null(node: Any) -> bool:
    import yaml

    return isinstance(node, yaml.ScalarNode) and node.tag == "tag:yaml.org,2002:null"


def _hermes_plugins_edit(body: str, install: bool) -> str | None:
    """The person's own `plugins:` section with pepo's plugin put into, or cut out of, its
    `enabled` list, touching that one line and nothing else. orca edits the same section in
    place and keeps the comments around it (tmp/orca/src/main/hermes/
    hermes-config-source-edits.ts:147-239, hermes-config-document.ts). None when the section
    has a shape this does not edit (an alias, a tagged value, a list that is not plain names):
    the caller then says what to change by hand. The caller checks the result by parsing it."""
    import yaml

    try:
        root = yaml.compose(body)
    except yaml.YAMLError:
        return None
    found = _yaml_child(root, "plugins")
    if found is None:
        return None
    plugins_key, plugins = found
    item = f"- {HERMES_PLUGIN}"
    if _yaml_null(plugins):
        if not install:
            return body
        if isinstance(root, yaml.MappingNode) and root.flow_style:
            return None
        # `plugins:` with nothing under it (its children commented out): Hermes reads it as unset
        indent = " " * (plugins_key.start_mark.column + 2)
        at = _line_end(body, plugins_key.end_mark.index)
        if body[plugins_key.end_mark.index : at].split("#")[0].strip(": \t\r") != "":
            return None  # a spelled-out `null` or `~` cannot take children below it
        return _add_lines(body, at, f"{indent}enabled:\n{indent}  {item}")
    if not isinstance(plugins, yaml.MappingNode) or plugins.flow_style:
        return None
    enabled = _yaml_child(plugins, "enabled")
    if enabled is None or _yaml_null(enabled[1]):
        if not install:
            return body
        indent = " " * plugins.value[0][0].start_mark.column
        if enabled is None:
            last_key, last_value = plugins.value[-1]
            at = _line_end(body, max(last_key.end_mark.index, last_value.end_mark.index) - 1)
            return _add_lines(body, at, f"{indent}enabled:\n{indent}  {item}")
        at = _line_end(body, enabled[0].end_mark.index)
        if body[enabled[0].end_mark.index : at].split("#")[0].strip(": \t\r") != "":
            return None
        return _add_lines(body, at, f"{indent}  {item}")
    sequence = enabled[1]
    if not isinstance(sequence, yaml.SequenceNode):
        return None
    if not all(isinstance(n, yaml.ScalarNode) for n in sequence.value):
        return None
    names = [n.value for n in sequence.value]
    if install:
        if HERMES_PLUGIN in names:
            return body
        if sequence.flow_style:
            close = sequence.end_mark.index - 1
            if body[close : close + 1] != "]":
                return None
            if not names:
                return f"{body[:close]}{HERMES_PLUGIN}{body[close:]}"
            # right after the last name (and its comma, when the list ends with one)
            at = sequence.value[-1].end_mark.index
            rest = body[at:close]
            if rest.lstrip().startswith(","):
                at += rest.index(",") + 1
                return f"{body[:at]} {HERMES_PLUGIN}{body[at:]}"
            return f"{body[:at]}, {HERMES_PLUGIN}{body[at:]}"
        if not names:
            return None
        indent = " " * sequence.start_mark.column
        at = _line_end(body, sequence.value[-1].end_mark.index - 1)
        return _add_lines(body, at, f"{indent}{item}")
    if HERMES_PLUGIN not in names:
        return body
    if sequence.flow_style:
        out = body
        items = sequence.value
        for n in range(len(items) - 1, -1, -1):
            if items[n].value != HERMES_PLUGIN:
                continue
            if n > 0:  # with the comma before it
                out = out[: items[n - 1].end_mark.index] + out[items[n].end_mark.index :]
            elif len(items) > 1:  # the first of several: up to the next name
                out = out[: items[0].start_mark.index] + out[items[1].start_mark.index :]
            else:
                out = out[: items[0].start_mark.index] + out[items[0].end_mark.index :]
        return out
    out = body
    for node in reversed(sequence.value):
        if node.value != HERMES_PLUGIN:
            continue
        start = out.rfind("\n", 0, node.start_mark.index) + 1
        end = _line_end(out, node.end_mark.index - 1)
        line = out[start:end]
        if line.split("#")[0].strip() not in (item, f"- '{HERMES_PLUGIN}'", f'- "{HERMES_PLUGIN}"'):
            return None  # more than the one name on that line: not pepo's to cut
        out = out[:start] + out[end + 1 :]
    if len(names) == names.count(HERMES_PLUGIN):
        # the list held nothing else: an `enabled:` left with no items would read as unset, so
        # the key pepo's install put there goes with its last item
        key = enabled[0]
        start = out.rfind("\n", 0, key.start_mark.index) + 1
        end = _line_end(out, key.end_mark.index)
        if out[start:end].split("#")[0].strip() != "enabled:":
            return None
        out = out[:start] + out[end + 1 :]
    return out


def _hermes_plugin_lists(config: dict[str, Any]) -> tuple[list[str] | None, list[str] | None]:
    plugins = config.get("plugins")
    if plugins is None:
        return [], []
    if not isinstance(plugins, dict):
        return None, None
    return _strings(plugins.get("enabled")), _strings(plugins.get("disabled"))


def _hermes_reload(edited: str | None) -> dict[str, Any] | None:
    """An edit read back; None when there was no edit or it no longer parses."""
    if edited is None:
        return None
    try:
        return _hermes_load(edited)
    except Unreadable:
        return None


def _hermes_same_but_plugins(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """Nothing but plugins.enabled moved between two readings of the file."""

    def rest(config: dict[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in config.items() if k != "plugins"}
        plugins = config.get("plugins")
        if isinstance(plugins, dict):
            others = {k: v for k, v in plugins.items() if k != "enabled"}
            if others:
                out["plugins"] = others
        return out

    return rest(before) == rest(after)


def hermes_edit(text: str | None, install: bool) -> str:
    """config.yaml with pepo's plugin switched on or off. The person's file keeps its comments
    and order: a file with no `plugins:` section gets pepo's own marked block at the end, and a
    file that has one gets the plugin's name added to (or cut from) its `enabled` list in place,
    one line, as orca edits that list in place (hermes-config-source-edits.ts). The rest of the
    file is never rewritten, and every edit is checked by reading the result back. Raises
    Unreadable when the section has a shape that cannot be edited safely: pepo then leaves the
    file alone and says what to change by hand."""
    import yaml

    start, end = "# >>> pepo-status (managed by pepo; do not edit) >>>", "# <<< pepo-status <<<"
    body = text or ""
    i, j = body.find(start), body.find(end)
    if i != -1 and j != -1 and j > i:
        tail = body[j + len(end) :]
        body = body[:i] + (tail[1:] if tail.startswith("\n") else tail)
    own = _hermes_load(body)
    if not install:
        enabled, _disabled = _hermes_plugin_lists(own)
        if enabled is not None and HERMES_PLUGIN in enabled:
            # in the person's own section (pepo's install put it there, or they did): cut it
            edited = _hermes_plugins_edit(body, False)
            after = _hermes_reload(edited)
            left, _d = _hermes_plugin_lists(after) if after is not None else (None, None)
            if (
                edited is None
                or after is None
                or left != [n for n in enabled if n != HERMES_PLUGIN]
                or not _hermes_same_but_plugins(own, after)
            ):
                raise Unreadable(
                    f"Hermes config.yaml enables {HERMES_PLUGIN} in a way pepo cannot edit."
                    f" Remove it from plugins.enabled by hand."
                )
            body = edited
        return body.rstrip("\n") + "\n" if body.strip() else ""
    wanted = hermes_wanted(own, True)
    if wanted == own:
        return body  # the person's own lines already say it
    changed = {k: wanted[k] for k in ("plugins", "terminal") if wanted.get(k) != own.get(k)}
    if "plugins" in changed and "plugins" in own:
        enabled, disabled = _hermes_plugin_lists(own)
        edited = None
        if enabled is not None and disabled is not None and HERMES_PLUGIN not in disabled:
            edited = _hermes_plugins_edit(body, True)
        after = _hermes_reload(edited)
        got, _d = _hermes_plugin_lists(after) if after is not None else (None, None)
        if (
            edited is None
            or after is None
            or got != [*(enabled or []), HERMES_PLUGIN]
            or not _hermes_same_but_plugins(own, after)
        ):
            why = (
                f"Remove `{HERMES_PLUGIN}` from plugins.disabled and add it to plugins.enabled"
                if disabled and HERMES_PLUGIN in disabled
                else f"Add `{HERMES_PLUGIN}` to plugins.enabled"
            )
            raise Unreadable(
                "Hermes config.yaml has a `plugins:` section pepo cannot edit safely."
                f" {why} there by hand."
            )
        body, own = edited, after
        del changed["plugins"]
        wanted = hermes_wanted(own, True)
        if not changed:
            return body
    if "terminal" in changed and "terminal" in own:
        # hermes-config-yaml.ts:127-136: the passthrough is best effort; a terminal section pepo
        # cannot add to must not block the plugin
        del changed["terminal"]
        wanted = {**wanted, "terminal": own["terminal"]}
        if not changed:
            return body
    block = yaml.safe_dump(changed, sort_keys=False, default_flow_style=False).rstrip("\n")
    prefix = body if body.endswith("\n") or not body else body + "\n"
    out = f"{prefix}{start}\n{block}\n{end}\n"
    if _hermes_load(out) != wanted:
        raise Unreadable("Could not update Hermes config.yaml")
    return out


def _hermes_enablement(config: dict[str, Any]) -> tuple[bool, bool, str | None]:
    """hermes-config-yaml.ts:146-169 (getConfigEnablement)."""
    plugins = config.get("plugins")
    if not isinstance(plugins, dict):
        return False, False, "plugins.enabled is missing"
    enabled, disabled = _strings(plugins.get("enabled")), _strings(plugins.get("disabled"))
    if enabled is None:
        return False, False, "plugins.enabled is not a string list"
    if disabled is None:
        return False, False, "plugins.disabled is not a string list"
    return HERMES_PLUGIN in enabled, HERMES_PLUGIN in disabled, None


def _hermes_state(spec: HookSpec, paths: PepoPaths) -> tuple[str, str | None]:
    """hook-service.ts:37-67 (buildStatus)."""
    path = _config_path(spec, paths)
    config = _hermes_load(_read_text(path, "Hermes config.yaml"))
    files, files_detail = _hermes_plugin_state(spec, paths)
    enabled, disabled, detail = _hermes_enablement(config)
    present = files != "absent"
    if not present and not enabled:
        return "not_installed", None
    if files == "managed" and enabled and not disabled:
        return "installed", None
    details = [
        files_detail,
        detail,
        None if enabled else f"{HERMES_PLUGIN} is not enabled in Hermes config.yaml",
        f"{HERMES_PLUGIN} is disabled in Hermes config.yaml" if disabled else None,
    ]
    return "partial", "; ".join(d for d in details if d)


def _hermes_install(spec: HookSpec, paths: PepoPaths) -> None:
    path = _config_path(spec, paths)
    text = _read_text(path, "Hermes config.yaml")
    files, detail = _hermes_plugin_state(spec, paths)
    if files == "unmanaged":
        raise Unreadable(detail or "")
    edited = hermes_edit(text, True)
    # the plugin before the config: a failed write must not leave it enabled without its files
    folder = _hermes_dir(spec, paths)
    for name, source in _hermes_files(spec).items():
        if _read_text(folder / name, name) != source:
            write_text_atomic(folder / name, source, mode=0o644)
    if edited != (text or ""):
        _write_config(path, edited)


def _hermes_remove(spec: HookSpec, paths: PepoPaths) -> None:
    path = _config_path(spec, paths)
    text = _read_text(path, "Hermes config.yaml")
    if text is not None:
        edited = hermes_edit(text, False)
        if edited != text:
            _write_config(path, edited)
    files, _detail = _hermes_plugin_state(spec, paths)
    if files in ("managed", "stale"):
        folder = _hermes_dir(spec, paths)
        for name in _hermes_files(spec):
            (folder / name).unlink(missing_ok=True)
        try:
            folder.rmdir()
        except OSError:
            pass


# ---------------------------------------------------------------------------- dsh

DSH_START = "# >>> pepo-managed-dsh-hooks (managed by pepo; do not edit) >>>"
DSH_END = "# <<< pepo-managed-dsh-hooks <<<"
DSH_ROW_ID = "pepo-agent-hooks"  # DSH targets patch rows by id (dsh-home-patch.ts:9)
DSH_PACKAGE = "@deepseek-ai/dsh-hooks-claude-code"  # dsh-hook-packages.ts:21
DSH_HOOKS_FILE = "dsh-hooks.json"


def dsh_hooks_file(spec: HookSpec) -> str:
    """hook-settings.ts:78-84 (buildDshManagedHooksFile): pepo's own file, in Claude's shape."""
    hooks = {
        event: [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": managed_command(spec.agent, event),
                        "timeout": MANAGED_HOOK_TIMEOUT_S,
                    }
                ]
            }
        ]
        for event in spec.events
    }
    return json.dumps({"hooks": hooks}, indent=2) + "\n"


def _yaml_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def dsh_block(hooks_path: Path) -> list[str]:
    """dsh-home-patch.ts:33-43 (buildManagedBlock)."""
    return [
        DSH_START,
        "- insert:",
        f"    - id: {DSH_ROW_ID}",
        f"      name: '{DSH_PACKAGE}'",
        "      config:",
        f"        configPath: {_yaml_quote(str(hooks_path))}",
        DSH_END,
    ]


def _dsh_region(lines: list[str]) -> tuple[int, int] | None:
    """dsh-home-patch.ts:19-32: the nearest start marker before an end marker, so an orphan start
    cannot stretch the region over the person's rows."""
    start = -1
    for i, line in enumerate(lines):
        t = line.strip()
        if t == DSH_START:
            start = i
        elif t == DSH_END and start != -1:
            return start, i
    return None


def _dsh_body(lines: list[str]) -> list[str]:
    return [ln for ln in lines if ln.strip() and not ln.strip().startswith("#")]


def _no_comment(line: str) -> str:
    return (line.split("#", 1)[0] if "#" in line else line).strip()


def dsh_apply(text: str, hooks_path: Path) -> str | None:
    """dsh-home-patch.ts:118-141 (applyManagedDshPatch). None when the file is a flow sequence
    with entries: block entries cannot follow one."""
    lines = text.split("\n")
    block = dsh_block(hooks_path)
    region = _dsh_region(lines)
    if region is not None:
        out = [*lines[: region[0]], *block, *lines[region[1] + 1 :]]
    else:
        body = _dsh_body(lines)
        empty_flow = len(body) == 1 and _no_comment(body[0]) == "[]"
        if body and body[0].lstrip().startswith("[") and not empty_flow:
            return None
        if empty_flow:
            lines = [ln[ln.index("[]") + 2 :] if _no_comment(ln) == "[]" else ln for ln in lines]
        while lines and not lines[-1].strip():
            lines.pop()
        out = [*lines, *block]
    joined = "\n".join(out)
    return joined if joined.endswith("\n") or not joined else joined + "\n"


def dsh_strip(text: str) -> str:
    lines = text.split("\n")
    region = _dsh_region(lines)
    if region is None:
        return text
    kept = [*lines[: region[0]], *lines[region[1] + 1 :]]
    while kept and not kept[-1].strip():
        kept.pop()
    return "\n".join(kept) + "\n" if kept else ""


def _dsh_named_path(text: str) -> str | None:
    lines = text.split("\n")
    region = _dsh_region(lines)
    if region is None:
        return None
    for line in lines[region[0] + 1 : region[1]]:
        m = re.match(r"^\s*configPath:\s*(.+?)\s*$", line)
        if m:
            v = m.group(1)
            if len(v) >= 2 and v[0] == v[-1] == "'":
                return v[1:-1].replace("''", "'")
            return v.strip('"')
    return None


def _dsh_install(spec: HookSpec, paths: PepoPaths) -> None:
    path = _config_path(spec, paths)
    hooks_path = scripts_dir(paths) / DSH_HOOKS_FILE
    text = _read_text(path, "DSH cordis.patch.yml") or ""
    edited = dsh_apply(text, hooks_path)
    if edited is None:
        raise Unreadable(
            "DSH cordis.patch.yml is a one-line list ([...]); pepo cannot add its entry to it."
            " Write the list as `- ` lines."
        )
    write_text_atomic(hooks_path, dsh_hooks_file(spec))
    if edited != text:
        _write_config(path, edited)


def _dsh_remove(spec: HookSpec, paths: PepoPaths) -> None:
    path = _config_path(spec, paths)
    text = _read_text(path, "DSH cordis.patch.yml")
    if text is not None:
        stripped = dsh_strip(text)
        if stripped != text:
            _write_config(path, stripped)
    (scripts_dir(paths) / DSH_HOOKS_FILE).unlink(missing_ok=True)


def _dsh_state(spec: HookSpec, paths: PepoPaths) -> tuple[str, str | None]:
    text = _read_text(_config_path(spec, paths), "DSH cordis.patch.yml") or ""
    hooks_path = scripts_dir(paths) / DSH_HOOKS_FILE
    named = _dsh_named_path(text)
    if named is None:
        return "not_installed", None
    if named != str(hooks_path):
        return "partial", f"pepo's block in cordis.patch.yml names another file: {named}"
    if _read_text(hooks_path, DSH_HOOKS_FILE) != dsh_hooks_file(spec):
        return "partial", "pepo's DSH hooks file is missing or out of date"
    # the row is in place; a profile that cannot load the package still reports nothing
    # (hook-service.ts getStatus with describeDshProfilesMissingHookPackages)
    from .dsh_packages import describe_missing

    broken = describe_missing(_config_path(spec, paths).parent)
    if broken:
        return "partial", broken
    return "installed", None


# ---------------------------------------------------------------------------- jcode

JCODE_SCRIPT = "jcode-hook.sh"
_JCODE_OURS = "agent-hooks/jcode-hook"  # hook-settings.ts:56-59 (isJcodeManagedCommand)
_HOOKS_HEADER = re.compile(r"^\s*\[\s*hooks\s*\]\s*(#.*)?$")
_ANY_HEADER = re.compile(r"^\s*\[")


def jcode_script(python: str | None = None) -> str:
    """hook-service.ts:66-92 (the POSIX managed script). jcode gives a hook its event in
    JCODE_HOOK_* variables and, for pre_tool, the tool input on stdin, which must be drained or
    jcode blocks writing it. pre_tool is a gate jcode waits on, so its report is sent in the
    background."""
    run = shlex.join(hook_argv("jcode", None, python))
    return "\n".join(
        [
            "#!/bin/sh",
            f"# {PLUGIN_MARKER}",
            'if [ "$JCODE_HOOK_EVENT" = pre_tool ]; then',
            "  { command -p cat 2>/dev/null || cat; } >/dev/null 2>&1 || :",
            "fi",
            '[ -n "${PEPO_AGENT_SESSION_ID-}" ] || exit 0',
            'PEPO_HOOK_SESSION_ID="${JCODE_HOOK_SESSION_ID-}"',
            'PEPO_HOOK_CWD="${JCODE_HOOK_CWD-}"',
            "export PEPO_HOOK_SESSION_ID PEPO_HOOK_CWD",
            "pepo_post_jcode_event() {",
            f'  printf \'%s\' "${{JCODE_HOOK_PAYLOAD-}}" | {run} "$JCODE_HOOK_EVENT"',
            "}",
            'if [ "$JCODE_HOOK_EVENT" = pre_tool ]; then',
            "  pepo_post_jcode_event >/dev/null 2>&1 &",
            "else",
            "  pepo_post_jcode_event >/dev/null 2>&1 || :",
            "fi",
            "exit 0",
            "",
        ]
    )


def jcode_command(paths: PepoPaths) -> str:
    """hook-settings.ts:48-52: jcode splits a command into words before it runs it, so the path
    is quoted."""
    script = str(scripts_dir(paths) / JCODE_SCRIPT)
    if "'" in script:
        return '"' + script.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return f"'{script}'"


def _toml_str(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _is_jcode_ours(command: Any) -> bool:
    return isinstance(command, str) and _JCODE_OURS in command.replace("\\", "/")


def _jcode_table(text: str) -> tuple[int, int] | None:
    """(the line after the first [hooks] header, the line of the next table header)."""
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if _HOOKS_HEADER.match(line):
            j = i + 1
            while j < len(lines) and not _ANY_HEADER.match(lines[j]):
                j += 1
            return i + 1, j
    return None


def _jcode_parse(text: str) -> dict[str, Any]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        raise Unreadable("Could not parse jcode config.toml") from None
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        raise Unreadable("Could not parse jcode config.toml [hooks] table")
    return hooks


def _jcode_line(lines: list[str], span: tuple[int, int], event: str) -> int | None:
    pattern = re.compile(rf"^\s*(?:{re.escape(event)}|\"{re.escape(event)}\")\s*=")
    for i in range(span[0], span[1]):
        if pattern.match(lines[i]):
            return i
    return None


def jcode_apply(text: str, events: tuple[str, ...], command: str) -> tuple[str, list[str]]:
    """hook-config.ts:101-164 (applyJcodeManagedHooks): (the new text, events left to the person).
    An event with no entry gets `event = "<command>"`; an array gets pepo's command appended after
    the person's gates (jcode runs every pre_tool command in order); a single command of the
    person's is kept and reported."""
    hooks = _jcode_parse(text)
    value = _toml_str(command)
    lines = text.split("\n")
    span = _jcode_table(text)
    kept: list[str] = []
    missing: list[str] = []
    for event in events:
        current = hooks.get(event)
        if current is None:
            missing.append(event)
            continue
        if span is None:
            kept.append(event)  # set through a dotted key or an inline table: the person's
            continue
        at = _jcode_line(lines, span, event)
        if at is None:
            kept.append(event)
            continue
        if isinstance(current, str):
            if _is_jcode_ours(current):
                lines[at] = f"{event} = {value}"
            else:
                kept.append(event)
            continue
        if not isinstance(current, list) or not all(isinstance(x, str) for x in current):
            kept.append(event)
            continue
        line = lines[at]
        if "]" not in line.split("=", 1)[1]:
            # an array over several lines: edited element by element, so the person's layout
            # and comments stay (hook-command-array.ts)
            if command not in current:
                text_now = "\n".join(lines)
                edited = _jcode_array_put(text_now, at, value)
                if edited is None:
                    kept.append(event)
                else:
                    lines = edited.split("\n")
                    span = _jcode_table(edited) or span
            continue
        others = [x for x in current if not _is_jcode_ours(x)]
        comment = ""
        m = re.search(r"\]\s*(#.*)$", line)
        if m:
            comment = "  " + m.group(1)
        lines[at] = f"{event} = [{', '.join([*map(_toml_str, others), value])}]{comment}"
    if missing:
        fresh = [f"{event} = {value}" for event in missing]
        if span is None:
            if tomllib.loads(text).get("hooks") is not None:
                raise Unreadable(
                    "jcode config.toml sets hooks without a [hooks] table;"
                    " pepo cannot add its entries to it."
                )
            while lines and not lines[-1].strip():
                lines.pop()
            lines += ([""] if lines else []) + ["[hooks]", *fresh, ""]
        else:
            lines[span[0] : span[0]] = fresh
    out = "\n".join(lines)
    try:
        after = tomllib.loads(out).get("hooks", {})
    except tomllib.TOMLDecodeError:
        raise Unreadable("Could not add pepo's hooks to jcode config.toml") from None
    for event in events:
        if event not in kept and command not in _as_list(after.get(event)):
            raise Unreadable("Could not add pepo's hooks to jcode config.toml")
    return out, kept


# hook-command-array.ts: jcode accepts `event = ["a", "b"]` over several lines. The elements are
# found by offset and edited in place.


@dataclass
class _TomlElement:
    start: int
    end: int
    value: str
    comma: int | None = None


@dataclass
class _TomlArray:
    elements: list[_TomlElement]
    close: int
    tail_end: int  # after the last token before `]`: `[`, an element, or its comma


def _toml_trivia(text: str, at: int) -> int:
    """hook-command-array.ts:119-133 (skipTomlArrayTrivia): past blanks, line ends, comments."""
    while at < len(text):
        ch = text[at]
        if ch == "#":
            nl = text.find("\n", at)
            at = len(text) if nl == -1 else nl
        elif ch in " \t\r\n":
            at += 1
        else:
            break
    return at


def _toml_string_at(text: str, at: int) -> _TomlElement | None:
    """One single-line TOML string starting at `at` (basic or literal); None for anything else."""
    quote = text[at : at + 1]
    if quote not in ('"', "'") or text.startswith(quote * 3, at):
        return None
    i = at + 1
    while i < len(text) and text[i] != "\n":
        if quote == '"' and text[i] == "\\":
            i += 2
            continue
        if text[i] == quote:
            try:
                value = tomllib.loads("v = " + text[at : i + 1])["v"]
            except tomllib.TOMLDecodeError:
                return None
            return _TomlElement(at, i + 1, value)
        i += 1
    return None


def _toml_array_at(text: str, value_start: int) -> _TomlArray | None:
    """hook-command-array.ts:18-47 (scanJcodeHookCommandArray): None for anything but an array
    of strings, which jcode would reject."""
    at = value_start
    while text[at : at + 1] in (" ", "\t") and at < len(text):
        at += 1
    if text[at : at + 1] != "[":
        return None
    elements: list[_TomlElement] = []
    tail_end = at + 1
    at = _toml_trivia(text, tail_end)
    while text[at : at + 1] != "]":
        if at >= len(text):
            return None
        parsed = _toml_string_at(text, at)
        if parsed is None:
            return None
        at = _toml_trivia(text, parsed.end)
        parsed.comma = at if text[at : at + 1] == "," else None
        elements.append(parsed)
        tail_end = parsed.end if parsed.comma is None else parsed.comma + 1
        if parsed.comma is None and text[at : at + 1] != "]":
            return None
        at = _toml_trivia(text, tail_end)
    return _TomlArray(elements, at, tail_end)


def _apply_edits(text: str, edits: list[tuple[int, int, str]]) -> str:
    for offset, length, content in sorted(edits, key=lambda e: e[0], reverse=True):
        text = text[:offset] + content + text[offset + length :]
    return text


def _toml_array_append(text: str, array: _TomlArray, element: str) -> list[tuple[int, int, str]]:
    """hook-command-array.ts:49-70 (appendJcodeHookCommand)."""
    last = array.elements[-1] if array.elements else None
    trailing_comma = last is not None and last.comma is not None
    close_line = text.rfind("\n", 0, array.close) + 1
    if last is None or text[close_line : array.close].strip():
        new = element if last is None else f" {element}," if trailing_comma else f", {element}"
        return [(array.tail_end, 0, new)]
    # an array over several lines: a line before `]`, with the last element's indent and commas
    last_line = text.rfind("\n", 0, last.start) + 1
    indent = re.match(r"[ \t]*", text[last_line:]).group(0)  # type: ignore[union-attr]
    eol = "\r\n" if close_line >= 2 and text[close_line - 2] == "\r" else "\n"
    line = f"{indent}{element}{',' if trailing_comma else ''}{eol}"
    edits = [] if trailing_comma else [(last.end, 0, ",")]
    return [*edits, (close_line, 0, line)]


def _toml_array_remove(text: str, array: _TomlArray, index: int) -> list[tuple[int, int, str]]:
    """hook-command-array.ts:72-117 (removeJcodeHookCommand)."""

    def spacing(offset: int) -> int:
        return len(re.match(r"[ \t]*", text[offset:]).group(0))  # type: ignore[union-attr]

    element = array.elements[index]
    previous_comma = array.elements[index - 1].comma if index > 0 else None
    # a comma after a comment or a line end is deleted on its own, so the comments survive
    adjacent = (
        element.comma
        if element.comma is not None and element.end + spacing(element.end) == element.comma
        else None
    )
    stop = element.end if adjacent is None else adjacent + 1
    line_start = text.rfind("\n", 0, element.start) + 1
    line_end = text.find("\n", element.end)
    own_line = (
        line_end >= stop
        and not text[line_start : element.start].strip()
        and not text[stop:line_end].strip()
    )
    start, end = element.start, stop
    drop_previous = element.comma is None and previous_comma is not None
    if own_line:
        start, end = line_start, line_end + 1
    elif previous_comma is not None and previous_comma + 1 + spacing(previous_comma + 1) == start:
        start = previous_comma if element.comma is None else previous_comma + 1
        drop_previous = False
    elif adjacent is not None:
        end += spacing(stop)
    edits = [(start, end - start, "")]
    if element.comma is not None and adjacent is None:
        edits.append((element.comma, 1, ""))
    if drop_previous and previous_comma is not None:
        edits.append((previous_comma, 1, ""))
    return edits


def _jcode_value_start(text: str, line_no: int) -> int:
    lines = text.split("\n")
    offset = sum(len(x) + 1 for x in lines[:line_no])
    return offset + lines[line_no].index("=") + 1


def _jcode_array_put(text: str, line_no: int, value: str) -> str | None:
    """pepo's command into the array that starts on this line: over a stale pepo element, else
    appended after the person's gates (hook-config.ts:127-137). None when it is not an array of
    single-line strings."""
    array = _toml_array_at(text, _jcode_value_start(text, line_no))
    if array is None:
        return None
    stale = next((e for e in array.elements if _is_jcode_ours(e.value)), None)
    if stale is not None:
        return _apply_edits(text, [(stale.start, stale.end - stale.start, value)])
    return _apply_edits(text, _toml_array_append(text, array, value))


def _jcode_array_strip(text: str, event: str) -> str:
    """Every pepo element out of the event's multi-line array, one per pass so the edits never
    overlap (hook-config.ts:180-188); an array left empty goes with its lines."""
    for _ in range(32):
        span = _jcode_table(text)
        if span is None:
            return text
        at = _jcode_line(text.split("\n"), span, event)
        if at is None:
            return text
        start = _jcode_value_start(text, at)
        array = _toml_array_at(text, start)
        if array is None:
            return text
        mine = [i for i, e in enumerate(array.elements) if _is_jcode_ours(e.value)]
        if not mine:
            return text
        if len(array.elements) == 1:
            line_start = text.rfind("\n", 0, start) + 1
            line_end = text.find("\n", array.close)
            line_end = len(text) if line_end == -1 else line_end + 1
            return text[:line_start] + text[line_end:]
        text = _apply_edits(text, _toml_array_remove(text, array, mine[0]))
    return text


def _as_list(value: Any) -> list[Any]:
    return [value] if isinstance(value, str) else list(value) if isinstance(value, list) else []


def jcode_strip(text: str) -> str:
    """hook-config.ts:165-225 (removeJcodeManagedHooks): pepo's single commands go with their
    line, pepo's array elements leave the person's in place."""
    hooks = _jcode_parse(text)
    span = _jcode_table(text)
    if span is None:
        return text
    lines = text.split("\n")
    drop: list[int] = []
    multiline: list[str] = []
    for event, current in hooks.items():
        at = _jcode_line(lines, span, event)
        if at is None:
            continue
        if isinstance(current, str) and _is_jcode_ours(current):
            drop.append(at)
        elif isinstance(current, list) and any(_is_jcode_ours(x) for x in current):
            if "]" not in lines[at].split("=", 1)[1]:
                multiline.append(event)
                continue
            others = [x for x in current if isinstance(x, str) and not _is_jcode_ours(x)]
            if others:
                lines[at] = f"{event} = [{', '.join(map(_toml_str, others))}]"
            else:
                drop.append(at)
    for at in sorted(drop, reverse=True):
        del lines[at]
    out = "\n".join(lines)
    for event in multiline:
        out = _jcode_array_strip(out, event)
    return out


def _jcode_install(spec: HookSpec, paths: PepoPaths) -> None:
    path = _config_path(spec, paths)
    text = _read_text(path, "jcode config.toml") or ""
    edited, _kept = jcode_apply(text, spec.events, jcode_command(paths))
    # the script before the config: an interrupted install must not name a missing file
    _write_script(scripts_dir(paths) / JCODE_SCRIPT, jcode_script())
    if edited != text:
        _write_config(path, edited)


def _jcode_remove(spec: HookSpec, paths: PepoPaths) -> None:
    path = _config_path(spec, paths)
    text = _read_text(path, "jcode config.toml")
    if text is not None:
        stripped = jcode_strip(text)
        if stripped != text:
            _write_config(path, stripped)
    (scripts_dir(paths) / JCODE_SCRIPT).unlink(missing_ok=True)


def _jcode_state(spec: HookSpec, paths: PepoPaths) -> tuple[str, str | None]:
    """hook-service.ts:95-150 (getStatus)."""
    hooks = _jcode_parse(_read_text(_config_path(spec, paths), "jcode config.toml") or "")
    command = jcode_command(paths)
    script = (scripts_dir(paths) / JCODE_SCRIPT).exists()
    ours, stale, missing, theirs = 0, [], [], []
    for event in spec.events:
        commands = _as_list(hooks.get(event))
        mine = [c for c in commands if _is_jcode_ours(c)]
        if command in commands and len(mine) == 1:
            ours += 1
        elif mine:
            stale.append(event)
        elif isinstance(hooks.get(event), str) or commands:
            theirs.append(event)
        else:
            missing.append(event)
    if ours == len(spec.events) and script:
        return "installed", None
    if not ours and not stale and len(missing) + len(theirs) == len(spec.events) and not script:
        return "not_installed", None
    if not ours and not stale and not script:
        return "not_installed", None
    parts = []
    if (ours or stale) and not script:
        parts.append("Managed hook script missing")
    if stale:
        parts.append(f"Managed hook command outdated for events: {', '.join(stale)}")
    if missing:
        parts.append(f"Managed hook missing for events: {', '.join(missing)}")
    if theirs:
        parts.append(f"User-owned hooks kept for events: {', '.join(theirs)}")
    return "partial", "; ".join(parts)


# ---------------------------------------------------------------------------- kiro

# standalone-hook-settings.ts:13-20: the V3 triggers (kiro-cli 2.27+)
KIRO_TRIGGERS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "Stop",
    "SessionEnd",
)
KIRO_TOOL = ("preToolUse", "postToolUse", "PreToolUse", "PostToolUse")


def kiro_list_hook(trigger: str) -> dict[str, Any]:
    """hook-settings.ts:115-123 (buildKiroListHook): the list form of V3 hook files and of agent
    files `kiro-cli agent upgrade` rewrote."""
    out: dict[str, Any] = {"name": f"pepo-agent-status-{trigger}", "trigger": trigger}
    if trigger in KIRO_TOOL:
        out["matcher"] = "*"
    out["action"] = {"type": "command", "command": managed_command("kiro", trigger)}
    out["timeout"] = MANAGED_HOOK_TIMEOUT_S
    return out


def kiro_object_hook(event: str) -> dict[str, Any]:
    """hook-settings.ts:104-112 (buildManagedDefinition): the V2 object form."""
    out: dict[str, Any] = {"matcher": "*"} if event in KIRO_TOOL else {}
    out["command"] = managed_command("kiro", event)
    out["timeout_ms"] = MANAGED_HOOK_TIMEOUT_S * 1000
    return out


def kiro_standalone_file() -> dict[str, Any]:
    """standalone-hook-settings.ts:35-41 (buildKiroStandaloneHooksFile)."""
    return {"version": "v1", "hooks": [kiro_list_hook(t) for t in KIRO_TRIGGERS]}


def _kiro_agents_dir(spec: HookSpec, paths: PepoPaths) -> Path:
    return _config_path(spec, paths).parent.parent / "agents"


def _kiro_agent_files(spec: HookSpec, paths: PepoPaths) -> list[Path]:
    folder = _kiro_agents_dir(spec, paths)
    try:
        return sorted(p for p in folder.iterdir() if p.name.endswith(".json") and p.is_file())
    except OSError:
        return []


def _kiro_supported(config: dict[str, Any], events: tuple[str, ...]) -> bool:
    """hook-settings.ts:34-49 (isKiroHooksConfigSupported)."""
    hooks = config.get("hooks")
    if hooks is None:
        return True
    if isinstance(hooks, list):
        return all(isinstance(h, dict) for h in hooks)
    if not isinstance(hooks, dict):
        return False
    return all(hooks.get(e) is None or isinstance(hooks.get(e), list) for e in events)


def _kiro_uses_list(config: dict[str, Any]) -> bool:
    # hook-settings.ts:146-151: an upgraded agent carries `permissions`
    return isinstance(config.get("hooks"), list) or (
        config.get("hooks") is None and isinstance(config.get("permissions"), dict)
    )


def kiro_agent_apply(config: dict[str, Any], events: tuple[str, ...]) -> dict[str, Any]:
    """hook-settings.ts:198-217 (applyManagedKiroHooks): the person's hooks stay, and there is one
    of pepo's per event."""
    if _kiro_uses_list(config):
        entries = config["hooks"] if isinstance(config.get("hooks"), list) else []
        missing = dict.fromkeys(events)
        kept: list[Any] = []
        for entry in entries:
            event = entry.get("trigger") if isinstance(entry, dict) and _is_ours(entry) else None
            if event is None:
                kept.append(entry)
            elif event in missing:
                del missing[event]
                kept.append(kiro_list_hook(event))
        return {**config, "hooks": [*kept, *[kiro_list_hook(e) for e in missing]]}
    hooks = dict(config["hooks"]) if isinstance(config.get("hooks"), dict) else {}
    for event in events:
        current = hooks.get(event) if isinstance(hooks.get(event), list) else []
        hooks[event] = [*[d for d in current if not _is_ours(d)], kiro_object_hook(event)]
    return {**config, "hooks": hooks}


def kiro_agent_strip(config: dict[str, Any]) -> dict[str, Any]:
    """hook-settings.ts:219-250 (removeManagedKiroHooks)."""
    hooks = config.get("hooks")
    if isinstance(hooks, list):
        kept = [h for h in hooks if not _is_ours(h)]
        if len(kept) == len(hooks):
            return config
        out = dict(config)
        if kept:
            out["hooks"] = kept
        else:
            out.pop("hooks", None)
        return out
    if not isinstance(hooks, dict):
        return config
    cleaned: dict[str, Any] = {}
    changed = False
    for event, value in hooks.items():
        if isinstance(value, list) and any(_is_ours(d) for d in value):
            changed = True
            rest = [d for d in value if not _is_ours(d)]
            if rest:
                cleaned[event] = rest
        else:
            cleaned[event] = value
    if not changed:
        return config
    out = dict(config)
    if cleaned:
        out["hooks"] = cleaned
    else:
        out.pop("hooks", None)
    return out


def _kiro_agent_events(config: dict[str, Any], events: tuple[str, ...]) -> set[str]:
    hooks = config.get("hooks")
    if isinstance(hooks, list):
        return {
            str(h.get("trigger"))
            for h in hooks
            if isinstance(h, dict)
            and h.get("action", {}).get("command") == managed_command("kiro", str(h.get("trigger")))
        }
    if not isinstance(hooks, dict):
        return set()
    return {
        e
        for e in events
        if any(
            isinstance(d, dict) and d.get("command") == managed_command("kiro", e)
            for d in hooks.get(e) or []
        )
    }


def _kiro_install(spec: HookSpec, paths: PepoPaths) -> None:
    path = _config_path(spec, paths)
    current = _read_text(path, path.name)
    if current is not None:
        existing = _read_json(path, path.name)
        hooks = existing.get("hooks")
        # standalone-hook-settings.ts:71-83: only a file that is all pepo's is rewritten
        if (
            set(existing) - {"version", "hooks"}
            or not isinstance(hooks, list)
            or not all(_is_ours(h) for h in hooks)
        ):
            raise Unreadable(
                f"{path.name} has entries pepo did not write; pepo does not replace it"
            )
    _write_json(path, kiro_standalone_file(), own=True)
    for agent_file in _kiro_agent_files(spec, paths):
        try:
            config = _read_json(agent_file, agent_file.name)
        except Unreadable:
            continue  # an agent file pepo cannot read is the person's to fix
        if not _kiro_supported(config, spec.events):
            continue
        edited = kiro_agent_apply(config, spec.events)
        if edited != config:
            _write_json(agent_file, edited)


def _kiro_remove(spec: HookSpec, paths: PepoPaths) -> None:
    path = _config_path(spec, paths)
    try:
        existing = _read_json(path, path.name) if path.exists() else None
    except Unreadable:
        existing = None
    if existing is not None:
        hooks = existing.get("hooks")
        rest = [h for h in hooks if not _is_ours(h)] if isinstance(hooks, list) else []
        if not rest and not (set(existing) - {"version", "hooks"}):
            path.unlink(missing_ok=True)
        elif isinstance(hooks, list) and len(rest) != len(hooks):
            _write_json(path, {**existing, "hooks": rest})
    for agent_file in _kiro_agent_files(spec, paths):
        try:
            config = _read_json(agent_file, agent_file.name)
        except Unreadable:
            continue
        stripped = kiro_agent_strip(config)
        if stripped != config:
            _write_json(agent_file, stripped)


def _kiro_state(spec: HookSpec, paths: PepoPaths) -> tuple[str, str | None]:
    path = _config_path(spec, paths)
    standalone = _read_json(path, path.name)
    have = {
        str(h.get("trigger"))
        for h in standalone.get("hooks") or []
        if isinstance(h, dict) and h == kiro_list_hook(str(h.get("trigger")))
    }
    any_ours = any(_is_ours(h) for h in standalone.get("hooks") or [])
    details: list[str] = []
    missing = [t for t in KIRO_TRIGGERS if t not in have]
    if missing and any_ours:
        details.append(f"Managed hook missing or out of date for triggers: {', '.join(missing)}")
    behind: list[str] = []
    for agent_file in _kiro_agent_files(spec, paths):
        try:
            config = _read_json(agent_file, agent_file.name)
        except Unreadable:
            continue
        if not _kiro_supported(config, spec.events):
            continue
        got = _kiro_agent_events(config, spec.events)
        any_ours = any_ours or bool(got)
        if not set(spec.events) <= got:
            behind.append(agent_file.name)
    if not any_ours:
        return "not_installed", None
    if behind:
        details.append(f"Agent files without pepo's hooks: {', '.join(behind)}")
    if missing and not details:
        details.append(f"Managed hook missing for triggers: {', '.join(missing)}")
    return ("partial", "; ".join(details)) if details else ("installed", None)


# ---------------------------------------------------------------------------- the three verbs

_INSTALL = {
    "antigravity": _agy_install,
    "plugin-file": _plugin_install,
    "hermes": _hermes_install,
    "dsh": _dsh_install,
    "jcode": _jcode_install,
    "kiro": _kiro_install,
}
_REMOVE = {
    "antigravity": _agy_remove,
    "plugin-file": _plugin_remove,
    "hermes": _hermes_remove,
    "dsh": _dsh_remove,
    "jcode": _jcode_remove,
    "kiro": _kiro_remove,
}
_STATE = {
    "antigravity": _agy_state,
    "plugin-file": _plugin_state,
    "hermes": _hermes_state,
    "dsh": _dsh_state,
    "jcode": _jcode_state,
    "kiro": _kiro_state,
}


def state(spec: HookSpec, paths: PepoPaths) -> tuple[str, str | None]:
    """(installed | partial | not_installed, what is missing). Raises Unreadable."""
    return _STATE[str(spec.style)](spec, paths)


def install(spec: HookSpec, paths: PepoPaths) -> None:
    _INSTALL[str(spec.style)](spec, paths)


def remove(spec: HookSpec, paths: PepoPaths) -> None:
    _REMOVE[str(spec.style)](spec, paths)


def needs(spec: HookSpec) -> str | None:
    """What the agent itself must have for the hook to run, in words, for `pepo agent hooks`."""
    if spec.style == "dsh":
        return f"DSH loads the hooks through its package {DSH_PACKAGE}"
    return None
