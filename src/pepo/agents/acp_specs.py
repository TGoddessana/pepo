"""How each ACP-speaking agent is started as a structured chat (docs/10-p5.html section 2).

One row per agent orca 19f0a42 runs over the Agent Client Protocol: orca's ACP_LAUNCH_SPECS
(tmp/orca/src/main/acp/launch/acp-launch-registry.ts:192-215) and the per-agent files it lists
(tmp/orca/src/main/<agent>/<agent>-acp-launch-spec.ts; the line is cited on each row). pepo keeps
what a launch needs: the command, its ACP arguments, the environment it must have, the session
modes that are orca's permission choices, the oldest CLI that serves ACP, and the sign-in command
to show when the agent says it is signed out.

v2.14: the version floor is checked before a start (pepo.agents.acp_preflight), the models an
agent offers can be asked for (pepo.agents.acp_models), chats of an agent can share one process
(pepo.chat.acp_pool), and instructions are delivered per agent (pepo.agents.acp_instructions).
Not here, because they belong to other parts: account homes (the accounts lane applies the
selected account's environment), skill roots and transcript import (session history lane).
"""

from __future__ import annotations

from dataclasses import dataclass, field

# pepo's chat permission modes are Claude's names (contracts.models.PermissionMode); orca's chat
# modes are the Settings choices (agent-chat-permission-mode.ts). plan and dontAsk have no ACP
# counterpart and ask.
CHOICE_OF_CHAT_MODE = {
    "default": "ask",
    "plan": "ask",
    "dontAsk": "ask",
    "acceptEdits": "accept-edits",
    "auto": "auto",
    "bypassPermissions": "full-access",
}


@dataclass(frozen=True)
class AcpSpec:
    agent: str
    command: str
    args: tuple[str, ...]
    env: dict[str, str] = field(default_factory=dict)
    # arguments a full-access launch adds (orca args({fullAccess: true}))
    full_access_args: tuple[str, ...] = ()
    # orca permissionModeConfig.values: the choice -> the agent's own session mode / config value
    modes: dict[str, str] = field(default_factory=dict)
    # the modes govern only some requests: under full access pepo answers the rest itself
    full_access_answers: bool = False
    # env the launch must not inherit (orca scrubEnvironment)
    scrub_env: tuple[str, ...] = ()
    min_version: str | None = None
    # v2.14: one floor per release line, oldest first, for a CLI whose lines differ
    # (acp-minimum-versions.ts:4-6). Empty: min_version alone.
    min_versions: tuple[str, ...] = ()
    version_args: tuple[str, ...] = ("--version",)
    login: tuple[str, ...] = ()
    # the terminal agent's Command setting does not start this (orca ignoreAgentCommandSetting)
    ignore_command_setting: bool = False


def _s(agent: str, command: str, *args: str, **kw) -> AcpSpec:
    return AcpSpec(agent, command, tuple(args), **kw)


_SPECS = (
    # acp-launch-registry.ts:55-91
    _s(
        "grok",
        "grok",
        "agent",
        "stdio",
        full_access_args=("--always-approve",),
        login=("grok", "login"),
    ),
    # acp-launch-registry.ts:94-143. 1.x cannot answer ACP questions.
    _s(
        "opencode",
        "opencode",
        "acp",
        env={"OPENCODE_CLIENT": "acp", "OPENCODE_ENABLE_QUESTION_TOOL": "false"},
        min_version="1.18.31",  # acp-minimum-versions.ts:4
        min_versions=("1.18.31", "2.0.14"),  # the same program may be a 2.x release
        login=("opencode", "auth", "login"),
    ),
    _s(
        "opencode2",
        "opencode2",
        "acp",
        env={"OPENCODE_CLIENT": "acp", "OPENCODE_ENABLE_QUESTION_TOOL": "false"},
        min_version="2.0.14",  # acp-minimum-versions.ts:6
        login=("opencode2", "auth", "login"),
    ),
    # acp-launch-registry.ts:145-190. PI_NO_PTY: `pty: true` bash would open an overlay ACP
    # cannot draw.
    _s("omp", "omp", "acp", env={"PI_NO_PTY": "1"}, min_version="17.0.5", login=("omp",)),
    # antigravity/antigravity-acp-launch-spec.ts:112-196 (agy acp; its flag skips most checks and
    # the rest are answered in full access)
    _s(
        "antigravity",
        "agy",
        "acp",
        env={"AGY_CLI_DISABLE_AUTO_UPDATE": "true"},
        full_access_args=("--dangerously-skip-permissions",),
        modes={"ask": "default", "accept-edits": "accept-edits", "auto": "auto"},
        full_access_answers=True,
        min_version="1.5.5",  # antigravity-host-acp.ts:32: older agy has no `acp` command
        ignore_command_setting=True,
    ),
    # copilot/copilot-acp-launch-spec.ts:31-58: allow_all config option off / auto / on
    _s(
        "copilot",
        "copilot",
        "--acp",
        modes={"ask": "off", "auto": "auto", "full-access": "on"},
        scrub_env=("COPILOT_ALLOW_ALL", "COPILOT_ASSISTED_APPROVAL"),
        min_version="1.0.88",
        login=("copilot", "login"),
    ),
    # kimi/kimi-acp-launch-spec.ts:25-41: its ACP descriptions swap these, `auto` never asks
    _s(
        "kimi",
        "kimi",
        "acp",
        env={"KIMI_CODE_NO_AUTO_UPDATE": "1"},
        modes={"ask": "default", "auto": "yolo", "full-access": "auto"},
        min_version="2.5.0",
        login=("kimi", "login"),
    ),
    # cursor/cursor-acp-launch-spec.ts:25-36
    _s("cursor", "cursor-agent", "--disable-auto-update", "acp", login=("cursor-agent", "login")),
    # hermes/hermes-acp-launch-spec.ts:82-105: modes only gate edits
    _s(
        "hermes",
        "hermes",
        "acp",
        modes={"ask": "ask", "accept-edits": "workspace_session", "full-access": "session"},
        full_access_answers=True,
        min_version="0.23.0",
        version_args=("acp", "--version"),
        login=("hermes", "model"),
    ),
    # kiro/kiro-acp-launch-spec.ts:26-43 and catalog/acp-chat-command-display.ts:9-13
    _s(
        "kiro",
        "kiro-cli",
        "acp",
        "--agent-engine",
        "v3",
        "--auth-method",
        "cli",
        min_version="3.1.0",
        login=("kiro-cli", "login"),
        ignore_command_setting=True,
    ),
    # goose/goose-acp-launch-spec.ts:39-53
    _s(
        "goose",
        "goose",
        "acp",
        modes={"ask": "approve", "auto": "smart_approve", "full-access": "auto"},
        min_version="1.42.0",
        login=("goose", "configure"),
    ),
    # auggie/auggie-acp-launch-spec.ts:18-29
    _s("aug", "auggie", "--acp", min_version="1.2.0", login=("auggie", "auth", "login")),
    # kilo/kilo-acp-launch-spec.ts:24-31: its ACP cannot answer the question tool
    _s(
        "kilo",
        "kilo",
        "acp",
        env={"KILO_ENABLE_QUESTION_TOOL": "false"},
        login=("kilo", "auth", "login"),
    ),
    # mimo/mimo-acp-launch-spec.ts:25-31
    _s(
        "mimo-code",
        "mimo",
        "acp",
        env={"MIMOCODE_ENABLE_QUESTION_TOOL": "false"},
        login=("mimo", "auth", "login"),
    ),
    # gemini/gemini-acp-launch-spec.ts:40-55: the flag overrides a saved defaultApprovalMode;
    # NO_BROWSER keeps a signed-out Gemini from opening a browser and waiting
    _s(
        "gemini",
        "gemini",
        "--acp",
        "--approval-mode",
        "default",
        env={"NO_BROWSER": "true"},
        min_version="0.68.0",
        login=("gemini",),
    ),
    # droid/droid-acp-launch-spec.ts:25-42
    _s(
        "droid",
        "droid",
        "exec",
        "--output-format",
        "acp",
        env={"DROID_DISABLE_AUTO_UPDATE": "true", "FACTORY_DROID_AUTO_UPDATE_ENABLED": "false"},
        modes={"ask": "normal", "auto": "auto-medium", "full-access": "auto-high"},
        min_version="0.236.0",
        login=("droid",),
    ),
    # qwen-code/qwen-code-acp-launch-spec.ts:31-47
    _s(
        "qwen-code",
        "qwen",
        "--acp",
        modes={
            "ask": "default",
            "accept-edits": "auto-edit",
            "auto": "auto",
            "full-access": "yolo",
        },
        min_version="0.16.0",
        login=("qwen",),
    ),
    # cline/cline-acp-launch-spec.ts:21-34: otherwise sessions move into Cline's background hub
    _s(
        "cline",
        "cline",
        "--acp",
        env={"CLINE_SESSION_BACKEND_MODE": "local"},
        min_version="3.0.66",
        login=("cline", "auth"),
    ),
    # devin/devin-acp-launch-spec.ts:24-46: a configured daemon would own the session
    _s(
        "devin",
        "devin",
        "acp",
        "--process-model",
        "in-process",
        modes={
            "ask": "ask",
            "accept-edits": "accept-edits",
            "auto": "smart",
            "full-access": "bypass",
        },
        min_version="3000.14.30821",
        login=("devin", "auth", "login"),
    ),
    # codebuddy/codebuddy-acp-launch-spec.ts:37-56
    _s(
        "codebuddy",
        "codebuddy",
        "--acp",
        modes={
            "ask": "default",
            "accept-edits": "acceptEdits",
            "auto": "auto",
            "full-access": "fullAccess",
        },
        min_version="2.121.0",
        login=("codebuddy",),
    ),
    # dsh/dsh-acp-launch-spec.ts:109-120 and acp-chat-command-display.ts:10
    _s(
        "dsh",
        "dsh",
        "--profile",
        "acp",
        scrub_env=("DSH_PERMISSION_MODE",),
        min_version="0.2.0",
        login=("dsh", "web"),
        ignore_command_setting=True,
    ),
    # qoder-cn/qoder-cn-acp-launch-spec.ts:100-106
    _s("qoder-cn", "qoderclicn", "--acp", login=("qoderclicn",)),
    # tools/fake-acp-agent (resolved by catalog.resolve_executable)
    _s(
        "fake-acp",
        "fake-acp-agent",
        modes={"ask": "ask", "accept-edits": "edits", "full-access": "yolo"},
    ),
)

ACP_SPECS: dict[str, AcpSpec] = {s.agent: s for s in _SPECS}


def acp_spec(agent: str) -> AcpSpec | None:
    return ACP_SPECS.get(agent)


def chat_permission_choices(agent: str) -> list[str]:
    """The choices a chat of this agent takes (orca agentChatPermissionModes). Ask and full access
    always: an agent with no mode for them is asked each time, or answered by pepo."""
    from .catalog import CATALOG

    spec = CATALOG.get(agent)
    if spec is None or spec.chat is None:
        return []
    if spec.chat == "claude":
        return ["ask", "accept-edits", "auto", "full-access"]
    if spec.chat == "codex":
        # tmp/orca/src/shared/agent-launch/permissions/codex-permission-policy.ts:42-47:
        # "Codex has no edits-only mode"
        return ["ask", "auto", "full-access"]
    acp = ACP_SPECS.get(agent)
    extra = [c for c in ("accept-edits", "auto") if acp is not None and c in acp.modes]
    return ["ask", *extra, "full-access"]
