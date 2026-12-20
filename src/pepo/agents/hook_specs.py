"""Which agents report their status through hooks, and how pepo gets its hook to them
(docs/10-p5.html section 4).

orca keeps a hook in every agent's own config file, for 23 agents
(AGENT_HOOK_TARGETS, tmp/orca/src/shared/agent-hook-listener/configuration/agent-hook-types.ts:3-27;
installers in tmp/orca/src/main/agent-hooks/installation/managed-agent-hook-registry.ts:58-82).
pepo does it in two ways:

- "per-run": the hook rides on the command line of each start and nothing is written to the
  agent's config. Claude takes `--settings <json>` (pepo.agents.hooks) and Codex takes `-c hooks.*`
  with a trust entry for exactly that hook (pepo.agents.hook_inject).
- "managed": the agent reads hooks only from its own config, so pepo writes them there the way orca
  does, but only for the agents the person names (settings managed_agent_hooks, default none).
  Outside a pepo terminal the installed command does nothing.

The events and the file of each agent are orca's, cited per row. v2.14: all 23 of orca's hook
targets are here, and so are its two in-agent plugin families (OpenCode and Pi). What a "hook" is
differs per agent, which the style says:

- a command in a config file (most agents, and antigravity, dsh, jcode, kiro since v2.14);
- a plugin file pepo keeps in the agent's own plugin folder (amp, hermes, prime-agent);
- a plugin pepo hands over at each start and writes nowhere in the agent's folders: OpenCode,
  OpenCode 2 and MiMo through a config layer of their own (OPENCODE_CONFIG_DIR,
  MIMOCODE_CONFIG_DIR), Pi and OMP through `--extension` (pepo.agents.plugin_inject).

The plugin files are orca's, ported by tools/orca-plugin-port (pepo/agents/plugin_assets).
"""

from __future__ import annotations

import shlex
import sys
from dataclasses import dataclass
from typing import Literal

# orca: tmp/orca/src/main/agent-hooks/installation/configuration/hook-config-schema.ts:26-28
MANAGED_HOOK_TIMEOUT_S = 10
# In a managed command, so pepo can tell its own entries from the person's
# (orca marks its commands the same way: ": orca-agent-hook-form=2;").
MARKER = ": pepo-agent-hook=1;"

Style = Literal[
    "claude",  # {"hooks": {Event: [{matcher?, hooks: [{type, command, timeout}]}]}}
    "gemini",  # the same with timeouts in milliseconds
    "zcode",  # the same map under hooks.events
    "cursor",  # {"version": 1, "hooks": {event: [{command, timeout}]}}
    "copilot",  # pepo's own file: {"version": 1, "hooks": {Event: [{type, bash, timeoutSec}]}}
    "own-file",  # pepo's own file in the claude shape (grok)
    "pointer",  # pepo's own file in the claude shape, named by a key of the agent's settings
    "kimi-toml",  # [[hooks]] tables in a marked block of config.toml
    # v2.14 (pepo.agents.hook_install_r2)
    "antigravity",  # a named bundle in ~/.gemini/config/hooks.json, and agy's title slot
    "dsh",  # a marked block in cordis.patch.yml that names pepo's own hooks file
    "jcode",  # [hooks] entries of config.toml that run pepo's script
    "kiro",  # pepo's own hooks file (V3) and the hooks of each agent file (V2)
    "plugin-file",  # one plugin file in the agent's own plugin folder
    "hermes",  # a plugin folder, enabled in config.yaml
    "opencode-overlay",  # per-run: a config layer with the plugin (OPENCODE_CONFIG_DIR)
    "pi-extension",  # per-run: `--extension <pepo's file>`
]


@dataclass(frozen=True)
class HookSpec:
    agent: str  # catalog id, and the `source` of its hook events
    events: tuple[str, ...]
    mode: Literal["per-run", "managed"]
    style: Style | None = None
    # the config file under the person's home (PepoPaths.agent_home), or under home_env when set
    path: tuple[str, ...] = ()
    home_env: str | None = None  # an env var that moves the agent's config directory
    home_env_path: tuple[str, ...] = ()  # the file under that directory
    matcher: tuple[str, ...] = ()  # events whose entry needs matcher "*"
    pointer_key: str | None = None  # style "pointer": the settings key naming pepo's file
    orca: str = ""  # where orca defines these events and this file
    # v2.14: the plugin pepo ships for it, under pepo/agents/plugin_assets
    plugin: str | None = None
    # style "opencode-overlay": the variable that names the extra config folder
    config_dir_env: str | None = None


_TOOLS = ("PreToolUse", "PostToolUse", "PostToolUseFailure")

_CLAUDE_COMPATIBLE = (
    "SessionStart",
    "SessionEnd",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "PermissionRequest",
    "Stop",
    "StopFailure",
    "Notification",
)

# what the OpenCode family's plugin posts (opencode-family-events.ts:28-40)
_OPENCODE_EVENTS = (
    "SessionStart",
    "SessionBusy",
    "SessionIdle",
    "MessagePart",
    "PermissionRequest",
    "AskUserQuestion",
)
# what the Pi family's extension posts (pi-family-events.ts:60-80)
_PI_EVENTS = (
    "session_start",
    "before_agent_start",
    "agent_start",
    "tool_call",
    "tool_execution_start",
    "tool_execution_end",
    "message_end",
    "agent_end",
    "ui_prompt_start",
    "ui_prompt_end",
    "compaction_start",
    "model_select",
    "subagents_update",
)
_OMP_EVENTS = (
    "tool_approval_requested",
    "tool_approval_resolved",
    "plan_review_requested",
    "plan_review_resolved",
)

_SPECS = (
    HookSpec(
        "claude",
        (),  # pepo.agents.hooks.HOOK_EVENTS
        "per-run",
        orca="main/claude/hooks/claude-managed-hook-events.ts:13",
    ),
    HookSpec(
        "codex",
        (
            "SessionStart",
            "UserPromptSubmit",
            "PreToolUse",
            "PermissionRequest",
            "PostToolUse",
            "Stop",
            "Interrupt",
        ),
        "per-run",
        matcher=("PreToolUse", "PostToolUse", "PermissionRequest"),
        orca="main/codex/hooks/definitions/codex-hook-definition.ts:31",
    ),
    HookSpec(
        "openclaude",
        (*_CLAUDE_COMPATIBLE, "PostCompact"),
        "managed",
        "claude",
        (".openclaude", "settings.json"),
        matcher=_TOOLS,
        orca="main/openclaude/hook-service.ts:4",
    ),
    HookSpec(
        "qoder",
        (*_CLAUDE_COMPATIBLE, "PostCompact"),
        "managed",
        "claude",
        (".qoder", "settings.json"),
        matcher=_TOOLS,
        orca="main/qoder/hook-service.ts:5-31",
    ),
    HookSpec(
        "qoder-cn",
        (*_CLAUDE_COMPATIBLE, "PostCompact"),
        "managed",
        "claude",
        (".qoder-cn", "settings.json"),
        home_env="QODERCN_CONFIG_DIR",
        home_env_path=("settings.json",),
        matcher=_TOOLS,
        orca="main/qoder/hook-service.ts:40-44",
    ),
    HookSpec(
        "qwen-code",
        _CLAUDE_COMPATIBLE,
        "managed",
        "claude",
        (".qwen", "settings.json"),
        home_env="QWEN_HOME",
        home_env_path=("settings.json",),
        matcher=_TOOLS,
        orca="main/qwen-code/hook-service.ts:8-34",
    ),
    HookSpec(
        "codebuddy",
        _CLAUDE_COMPATIBLE,
        "managed",
        "claude",
        (".codebuddy", "settings.json"),
        matcher=_TOOLS,
        orca="main/codebuddy/hook-service.ts:4-28",
    ),
    HookSpec(
        "gemini",
        ("BeforeAgent", "AfterAgent", "AfterTool", "BeforeTool"),
        "managed",
        "gemini",
        (".gemini", "settings.json"),
        orca="main/gemini/hook-service.ts:41-44",
    ),
    HookSpec(
        "cursor",
        (
            "beforeSubmitPrompt",
            "stop",
            "preToolUse",
            "postToolUse",
            "postToolUseFailure",
            "beforeShellExecution",
            "beforeMCPExecution",
            "afterAgentResponse",
        ),
        "managed",
        "cursor",
        (".cursor", "hooks.json"),
        orca="main/cursor/hook-events.ts:2, main/cursor/hook-service.ts:45",
    ),
    HookSpec(
        "droid",
        (
            "SessionStart",
            "UserPromptSubmit",
            "Stop",
            "PreToolUse",
            "PostToolUse",
            "Notification",
        ),
        "managed",
        "claude",
        (".factory", "settings.json"),
        home_env="FACTORY_HOME_OVERRIDE",
        home_env_path=(".factory", "settings.json"),
        matcher=("PreToolUse", "PostToolUse"),
        orca="main/droid/droid-hook-config-files.ts:19, main/droid/hook-service.ts:44,115",
    ),
    HookSpec(
        "command-code",
        ("PreToolUse", "PostToolUse", "Stop"),
        "managed",
        "claude",
        (".commandcode", "settings.json"),
        matcher=("PreToolUse", "PostToolUse"),
        orca="main/command-code/hook-service.ts:30-43",
    ),
    HookSpec(
        "grok",
        (
            "SessionStart",
            "UserPromptSubmit",
            "Stop",
            "StopCancelled",
            "StopFailure",
            "SessionEnd",
            "PreToolUse",
            "PostToolUse",
            "PostToolUseFailure",
            "Notification",
        ),
        "managed",
        "own-file",
        (".grok", "hooks", "pepo-status.json"),
        home_env="GROK_HOME",
        home_env_path=("hooks", "pepo-status.json"),
        matcher=_TOOLS,
        orca="main/grok/grok-hook-config.ts:13, main/grok/hook-service.ts:49",
    ),
    HookSpec(
        "copilot",
        (
            "SessionStart",
            "SessionEnd",
            "UserPromptSubmit",
            "PreToolUse",
            "PostToolUse",
            "PostToolUseFailure",
            "Stop",
            "ErrorOccurred",
            "PermissionRequest",
            "Notification",
        ),
        "managed",
        "copilot",
        (".copilot", "hooks", "pepo.json"),
        home_env="COPILOT_HOME",
        home_env_path=("hooks", "pepo.json"),
        orca="main/copilot/copilot-managed-hook-definitions.ts:8, main/copilot/hook-service.ts:34-38",
    ),
    HookSpec(
        "devin",
        (
            "SessionStart",
            "UserPromptSubmit",
            "Stop",
            "PostCompaction",
            "SessionEnd",
            "PreToolUse",
            "PostToolUse",
            "PermissionRequest",
        ),
        "managed",
        "claude",
        (".config", "devin", "config.json"),
        orca="main/devin/hook-settings.ts:18-35",
    ),
    HookSpec(
        "kimi",
        (
            "SessionStart",
            "UserPromptSubmit",
            "PreToolUse",
            "PostToolUse",
            "PostToolUseFailure",
            "PermissionRequest",
            "Stop",
            "StopFailure",
            "Interrupt",
        ),
        "managed",
        "kimi-toml",
        (".kimi-code", "config.toml"),
        home_env="KIMI_CODE_HOME",
        home_env_path=("config.toml",),
        orca="main/kimi/kimi-hook-config-toml.ts:15-121, main/kimi/hook-service.ts:49-53",
    ),
    HookSpec(
        "muse",
        (
            "SessionStart",
            "SessionEnd",
            "Notification",
            "UserPromptSubmit",
            "PreToolUse",
            "PostToolUse",
            "PostToolUseFailure",
            "PermissionRequest",
            "Stop",
            "StopFailure",
            "Interrupt",
        ),
        "managed",
        "pointer",
        (".config", "muse", "settings.json"),
        pointer_key="managed_hooks_path",
        orca="main/muse/hook-settings.ts:19-80",
    ),
    HookSpec(
        "zcode",
        (
            "SessionStart",
            "UserPromptSubmit",
            "PreToolUse",
            "PermissionRequest",
            "PostToolUse",
            "PostToolUseFailure",
            "Stop",
        ),
        "managed",
        "zcode",
        (".zcode", "cli", "config.json"),
        orca="main/zcode/hook-settings.ts:20-120",
    ),
    # ------------------------------------------------------------------ v2.14: orca's other six
    HookSpec(
        "antigravity",
        ("PreInvocation", "PostInvocation", "Stop", "PreToolUse", "PostToolUse"),
        "managed",
        "antigravity",
        (".gemini", "config", "hooks.json"),
        matcher=("PreToolUse", "PostToolUse"),
        orca="main/antigravity/hook-events.ts:2-24, main/antigravity/hook-command.ts:13-15",
    ),
    HookSpec(
        "amp",
        ("session.start", "agent.start", "tool.call", "tool.result", "agent.end"),
        "managed",
        "plugin-file",
        (".config", "amp", "plugins", "pepo-agent-status.ts"),
        plugin="amp/pepo-agent-status.ts",
        orca="main/amp/agent-status-plugin-source.ts:1-199, managed-plugin-install-status.ts:14-16",
    ),
    HookSpec(
        "hermes",
        (
            "on_session_start",
            "pre_llm_call",
            "post_llm_call",
            "pre_tool_call",
            "post_tool_call",
            "pre_approval_request",
            "post_approval_response",
            "on_session_end",
            "on_session_finalize",
            "on_session_reset",
        ),
        "managed",
        "hermes",
        (".hermes", "config.yaml"),
        home_env="HERMES_HOME",
        home_env_path=("config.yaml",),
        plugin="hermes",
        orca="main/hermes/hermes-managed-plugin-source.ts:15-26, main/hermes/hook-service.ts",
    ),
    HookSpec(
        "dsh",
        (
            "SessionStart",
            "UserPromptSubmit",
            "PreToolUse",
            "PostToolUse",
            "Stop",
            "SubagentStart",
            "SubagentStop",
        ),
        "managed",
        "dsh",
        (".dsh", "cordis.patch.yml"),
        home_env="DSH_HOME",
        home_env_path=("cordis.patch.yml",),
        orca="main/dsh/hook-settings.ts:16-35, main/dsh/dsh-home-patch.ts",
    ),
    HookSpec(
        "jcode",
        ("session_start", "turn_start", "pre_tool", "post_tool", "turn_end", "session_end"),
        "managed",
        "jcode",
        (".jcode", "config.toml"),
        home_env="JCODE_HOME",
        home_env_path=("config.toml",),
        orca="main/jcode/hook-settings.ts:9-21, main/jcode/hook-config.ts",
    ),
    HookSpec(
        "kiro",
        # the V2 agent-file events; the V3 hooks file has its own triggers (hook_install_r2)
        ("agentSpawn", "userPromptSubmit", "preToolUse", "postToolUse", "stop"),
        "managed",
        "kiro",
        (".kiro", "hooks", "pepo-agent-status.json"),
        home_env="KIRO_HOME",
        home_env_path=("hooks", "pepo-agent-status.json"),
        matcher=("preToolUse", "postToolUse"),
        orca="main/kiro/hook-settings.ts:24-31, main/kiro/standalone-hook-settings.ts:13-26",
    ),
    # ------------------------------------------------------------------ v2.14: in-agent plugins
    HookSpec(
        "opencode",
        _OPENCODE_EVENTS,
        "per-run",
        "opencode-overlay",
        plugin="opencode/pepo-opencode-status.js",
        config_dir_env="OPENCODE_CONFIG_DIR",
        orca="main/opencode/status-hooks/hook-service.ts:113-158 (buildPtyEnv, the overlay branch)",
    ),
    HookSpec(
        "opencode2",
        _OPENCODE_EVENTS,
        "per-run",
        "opencode-overlay",
        plugin="opencode2/pepo-opencode2-status.js",
        config_dir_env="OPENCODE_CONFIG_DIR",
        orca="main/opencode/status-hooks/hook-service.ts:318-324",
    ),
    HookSpec(
        "mimo-code",
        _OPENCODE_EVENTS[1:],  # MiMo's plugin posts no SessionStart
        "per-run",
        "opencode-overlay",
        plugin="mimo-code/pepo-mimocode-status.js",
        config_dir_env="MIMOCODE_CONFIG_DIR",
        orca="main/mimo/hook-service.ts:89-121 (MIMOCODE_CONFIG_DIR adds a config layer)",
    ),
    HookSpec(
        "pi",
        _PI_EVENTS,
        "per-run",
        "pi-extension",
        plugin="pi/pepo-agent-status.ts",
        orca="main/pi/managed-extensions/agent-status/agent-status-extension-source.ts",
    ),
    HookSpec(
        "omp",
        (*_PI_EVENTS, *_OMP_EVENTS),
        "per-run",
        "pi-extension",
        plugin="omp/pepo-agent-status.ts",
        orca="main/pty/shell-startup/omp-shell-wrapper.ts:64-69 (omp --extension <file>)",
    ),
    HookSpec(
        "prime-agent",
        _PI_EVENTS,
        "managed",
        "plugin-file",
        (".prime", "agent", "extensions", "pepo-agent-status.ts"),
        plugin="prime-agent/pepo-agent-status.ts",
        orca="main/pi/managed-extensions/titlebar-extension-service.ts:39-52,127-153",
    ),
)

HOOK_SPECS: dict[str, HookSpec] = {s.agent: s for s in _SPECS}
MANAGED = tuple(s.agent for s in _SPECS if s.mode == "managed")
# every `source` `pepo hook` accepts (the test doubles report as the agent they stand in for)
SOURCES = (*HOOK_SPECS, "fake", "fake-codex")

# v2.14: every one of orca's hook targets has a row above. Kept so callers written against
# v2.12 still import it; it is empty.
NOT_PORTED: dict[str, str] = {}


# v2.14: agents whose PermissionRequest hook takes an answer on its stdout, in Claude's shape
# ({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {"behavior": ...}}}),
# so pepo can answer a supervised worker's prompt (pepo.orchestration.approval_holds). The value
# says whether the agent shows its own dialog while the hook waits: Claude does; Codex asks its
# hooks first and shows its prompt only when none decides. Codex's contract is read from the
# schema inside codex-cli 0.178.0 (PermissionRequestDecisionWire: behavior allow | deny, message;
# it fails closed on updatedInput, updatedPermissions and interrupt, none of which pepo sends).
# Other agents with a PermissionRequest event are not here: what they do with a hook's answer is
# not something pepo could check, and a hook that waits for nothing would only delay their prompt.
HOOK_ANSWERS: dict[str, bool] = {
    "claude": True,
    "claude-agent-teams": True,
    "fake": True,
    "codex": False,
    "fake-codex": False,
}
# A held PermissionRequest hook waits for pepo's answer: 130 s as orca
# (tmp/orca/src/main/agent-hooks/server/claude-permission-hook-hold.ts:8, pepo.agents.hooks)
PERMISSION_HOOK_TIMEOUT_S = 130


def answers_permission_hook(agent: str) -> bool:
    return agent in HOOK_ANSWERS


def shows_own_dialog(agent: str) -> bool:
    """Whether the agent's own permission dialog is up while its hook waits."""
    return HOOK_ANSWERS.get(agent, True)


def hook_mode(agent: str) -> str | None:
    """ "per-run", "managed", or None when pepo has no hook for this agent."""
    if agent in ("fake", "fake-codex"):
        return "per-run"
    spec = HOOK_SPECS.get(agent)
    return spec.mode if spec is not None else None


def reports_state(agent: str, paths: object | None = None) -> bool:
    """Whether a terminal of this agent tells pepo its state: Claude and Codex always (their
    hooks ride on each start), an agent with managed hooks once they are installed."""
    mode = hook_mode(agent)
    if mode == "per-run":
        return True
    if mode != "managed" or paths is None:
        return False
    from . import hook_install

    return hook_install.status(HOOK_SPECS[agent], paths).state == "installed"  # type: ignore[arg-type]


def hook_argv(source: str, event: str | None = None, python: str | None = None) -> list[str]:
    """The command that forwards one event: `<python> -m pepo.cli.hook <source> [<Event>]`. The
    interpreter is the daemon's own, by absolute path (pepo.agents.hooks)."""
    argv = [python or sys.executable, "-m", "pepo.cli.hook", source]
    return [*argv, event] if event else argv


def per_run_command(source: str, event: str, python: str | None = None) -> str:
    return shlex.join(hook_argv(source, event, python))


def managed_command(source: str, event: str, python: str | None = None) -> str:
    """A command that is safe to leave in an agent's own config. Inside a pepo terminal
    (PEPO_AGENT_SESSION_ID is set) it forwards the event and never fails the agent; anywhere else
    it only drains stdin, without starting Python. The guard is orca's
    (tmp/orca/src/main/agent-hooks/installation/commands/posix-hook-command.ts: run the script
    inside an Orca pane, else `{ command -p cat || cat; } >/dev/null`)."""
    run = shlex.join(hook_argv(source, event, python))
    return (
        f'{MARKER} if [ -n "${{PEPO_AGENT_SESSION_ID-}}" ]; then {run} || :; '
        "else { command -p cat 2>/dev/null || cat; } >/dev/null 2>&1 || :; fi"
    )


def is_managed_command(command: object) -> bool:
    return isinstance(command, str) and MARKER in command
