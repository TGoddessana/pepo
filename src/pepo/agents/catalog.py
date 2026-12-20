"""Agent catalog and launch argv (docs/10-p5.html section 3).

Every terminal agent orca 19f0a42 can launch, with what pepo needs to start one:

- detection and launch command: orca's TUI agent config
  (tmp/orca/src/shared/agent-launch/catalog/tui-agent-config.ts:17-342, types in
  tui-agent-config-types.ts:26-90). `detectCmd` -> command, `detectCmdAliases` -> aliases,
  `detectRequiredCommands` -> requires, `launchCmd` -> launch, `promptInjectionMode` ->
  prompt_mode, `argvPromptSeparator` -> prompt_separator, `argvReservedPrompts` -> reserved_prompts.
- names: tui-agent-display-names.ts:4-52.
- permission flags per choice: tmp/orca/src/shared/agent-launch/permissions/
  tui-agent-permissions.ts:6-56 (AUTO / YOLO args, YOLO env) and
  tui-agent-permission-choice.ts:38-56 (ASK / ACCEPT_EDITS args, ARGS_BY_CHOICE).
- flags that already say how an agent asks ("carriers"): agent-permission-args.ts:71-81.
- prompt building: buildAgentStartupPlan (startup/tui-agent-startup.ts:38-208).
- resume argv: startup/agent-resume-argv.ts:10-96.

pepo spawns argv directly (no shell), so nothing here quotes. Fields orca keeps for its own panes
(draft paste markers, Windows key encodings, expectedProcess) have no use in pepo and are left out.
`claude-agent-teams` is Claude Code with its Agent Teams switched on and a `tmux` stand-in on its
PATH, so its teammates open as pepo terminal tabs (pepo.agents.teams, docs/10 section 3).
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from pepo.contracts.rpc import ErrorCode, RpcError

# promptInjectionMode (tui-agent-config-types.ts:1-7)
PROMPT_MODES = (
    "argv",  # the prompt is the last argv entry (after prompt_separator when set)
    "flag-prompt",  # --prompt <text>
    "flag-prompt-interactive",  # --prompt-interactive <text>
    "flag-interactive",  # -i <text>
    "hermes-query",  # hermes chat --query <text> (hermes-startup-query.ts)
    "stdin-after-start",  # typed into the terminal once the agent is up
)


@dataclass(frozen=True)
class AgentSpec:
    id: str
    name: str
    command: str  # executable looked up on PATH (orca detectCmd)
    aliases: tuple[str, ...] = ()  # other executables that are the same agent
    requires: tuple[str, ...] = ()  # commands that must also be on PATH
    launch: tuple[str, ...] = ()  # words after the command (orca launchCmd minus its first word)
    prompt_mode: str = "argv"
    # orca: argvPromptSeparator (tui-agent-config.ts:22,69). Keeps "- [ ] fix" a prompt.
    prompt_separator: str | None = None
    reserved_prompts: tuple[str, ...] = ()  # whole prompts the CLI would run as subcommands
    hooks: str | None = None  # "claude": inline --settings hooks + --session-id
    session_id_flag: bool = False
    # how pepo runs it as a structured chat: "claude" (Agent SDK), "codex" (app-server),
    # "acp" (Agent Client Protocol, pepo.agents.acp_specs); None = terminal only
    chat: str | None = None
    # a worker of this agent starts as a chat unless a terminal is asked for (Codex: the
    # app-server is the only place pepo can answer its questions and stop its turn)
    worker_chat: bool = False
    # v2.14: variables a start of this agent must not inherit (orca `envToDelete`); they ride in
    # the launch environment's remove list (pepo.contracts.launchenv)
    env_remove: tuple[str, ...] = ()
    # v2.14: Claude Code Agent Teams: the start gets a team (pepo.agents.teams)
    teams: bool = False


def _a(id: str, name: str, command: str, **kw) -> AgentSpec:
    return AgentSpec(id, name, command, **kw)


# tools/fake-agent, tools/fake-acp-agent and tools/fake-codex-app-server: test doubles
FAKE_AGENTS = frozenset({"fake", "fake-acp", "fake-codex"})

# Whole prompts mcode dispatches as subcommands even after `--` (tmp/orca/src/shared/agent-status/
# process/minimax-code-non-interactive-command.ts:2-19): such a prompt gets a trailing space.
MINIMAX_CODE_SUBCOMMANDS = (
    "exec",
    "acp",
    "app-server",
    "app",
    "ppt",
    "login",
    "logout",
    "update",
    "help",
    "provider",
    "plugin",
    "mcp",
    "init",
)

_SPECS = (
    _a(
        "claude",
        "Claude Code",  # pepo's name for it since P1 (orca's short display name is "Claude")
        "claude",
        prompt_separator="--",
        hooks="claude",
        session_id_flag=True,
        chat="claude",
    ),
    # orca launches it as `orca claude-teams`, a wrapper that prepares the team's environment and
    # runs `claude --teammate-mode auto` (tui-agent-config.ts:33-53, claude-agent-teams-shim-env.ts
    # :24-28 with envToDelete TERM_PROGRAM). pepo's daemon prepares the same environment itself.
    _a(
        "claude-agent-teams",
        "Claude Agent Teams",
        "claude",
        launch=("--teammate-mode", "auto"),
        prompt_mode="stdin-after-start",
        hooks="claude",
        session_id_flag=True,
        env_remove=("TERM_PROGRAM",),
        teams=True,
    ),
    _a("codebuddy", "CodeBuddy", "codebuddy", aliases=("cbc",), chat="acp"),
    _a("openclaude", "OpenClaude", "openclaude"),
    _a("codex", "Codex", "codex", prompt_separator="--", chat="codex", worker_chat=True),
    _a("autohand", "Autohand Code", "autohand", prompt_mode="stdin-after-start"),
    # `ante --prompt` is headless, so the bare TUI gets the prompt after it starts
    _a("ante", "Ante", "ante", prompt_mode="stdin-after-start"),
    # TRAE CN's own alias; bytedance/trae-agent also installs trae-cli
    _a("trae", "Trae", "traecli", prompt_separator="--"),
    _a("opencode", "OpenCode", "opencode", prompt_mode="flag-prompt", chat="acp"),
    _a(
        "opencode2",
        "OpenCode 2",
        "opencode2",
        launch=("--standalone",),
        prompt_mode="flag-prompt",
        chat="acp",
    ),
    _a("mimo-code", "MiMo Code", "mimo", prompt_mode="flag-prompt", chat="acp"),
    _a(
        "minimax-code",
        "MiniMax Code",
        "mcode",
        prompt_separator="--",
        reserved_prompts=MINIMAX_CODE_SUBCOMMANDS,
    ),
    _a("pi", "Pi", "pi"),
    _a("omp", "OMP", "omp", chat="acp"),
    _a("prime-agent", "Prime Agent", "prime-agent", prompt_separator="--"),
    _a("qoder", "Qoder CLI", "qodercli", aliases=("qoder",), prompt_mode="flag-prompt-interactive"),
    _a(
        "qoder-cn",
        "Qoder CLI China",
        "qoderclicn",
        aliases=("qodercn",),
        prompt_mode="flag-prompt-interactive",
        chat="acp",
    ),
    _a("gemini", "Gemini", "gemini", prompt_mode="flag-prompt-interactive", chat="acp"),
    _a("antigravity", "Antigravity", "agy", prompt_mode="flag-prompt-interactive", chat="acp"),
    _a("aider", "Aider", "aider", prompt_mode="stdin-after-start"),
    _a("goose", "Goose", "goose", prompt_mode="stdin-after-start", chat="acp"),
    _a("amp", "Amp", "amp", prompt_mode="stdin-after-start"),
    _a("kilo", "Kilocode", "kilo", prompt_mode="stdin-after-start", chat="acp"),
    # the installer ships kiro-cli; its trust flags belong to `chat`, not the top-level command
    _a(
        "kiro",
        "Kiro",
        "kiro-cli",
        launch=("chat", "--tui"),
        prompt_mode="stdin-after-start",
        chat="acp",
    ),
    _a("crush", "Charm", "crush", prompt_mode="stdin-after-start"),
    _a("aug", "Auggie", "auggie", prompt_mode="stdin-after-start", chat="acp"),
    _a("cline", "Cline", "cline", prompt_mode="stdin-after-start", chat="acp"),
    _a("codebuff", "Codebuff", "codebuff", prompt_mode="stdin-after-start"),
    _a("freebuff", "Freebuff", "freebuff", prompt_mode="stdin-after-start"),
    # --trust skips the first-run trust prompt, which would take the task text
    _a("command-code", "Command Code", "command-code", launch=("--trust",)),
    # the real binary is cn; `continue` is a shell keyword
    _a("continue", "Continue", "cn", prompt_mode="stdin-after-start"),
    _a("cursor", "Cursor", "cursor-agent", chat="acp"),
    _a("droid", "Droid", "droid", chat="acp"),
    _a(
        "kimi",
        "Kimi",
        "kimi",
        aliases=("kimi-code",),
        prompt_mode="stdin-after-start",
        chat="acp",
    ),
    _a(
        "mistral-vibe",
        "Mistral Vibe",
        "vibe",
        aliases=("mistral-vibe",),
        prompt_mode="stdin-after-start",
    ),
    _a("qwen-code", "Qwen Code", "qwen", prompt_mode="stdin-after-start", chat="acp"),
    # Rovo is an acli subcommand; an instruction on its argv would run one-shot
    _a("rovo", "Rovo Dev", "acli", launch=("rovodev", "run"), prompt_mode="stdin-after-start"),
    # bare hermes opens the classic REPL; --tui is the full-screen interface
    _a("hermes", "Hermes", "hermes", launch=("--tui",), prompt_mode="hermes-query", chat="acp"),
    _a("openclaw", "OpenClaw", "openclaw", prompt_mode="stdin-after-start"),
    # --prompt exits when done; -i keeps the session interactive
    _a("copilot", "GitHub Copilot", "copilot", prompt_mode="flag-interactive", chat="acp"),
    _a("grok", "Grok", "grok", prompt_separator="--", chat="acp"),
    _a("devin", "Devin", "devin", prompt_separator="--", chat="acp"),
    _a(
        "muse",
        "Muse",
        "muse",
        launch=("--trust-workspace",),
        prompt_mode="stdin-after-start",
    ),
    # a first bare launch opens the session browser instead of the composer
    _a(
        "dsh",
        "DeepSeek Harness",
        "dsh-tui",
        aliases=("dst",),
        requires=("dsh",),
        launch=(".",),
        prompt_mode="stdin-after-start",
        chat="acp",
    ),
    # positional text is a subcommand and -p is headless: the running TUI gets the prompt
    _a("zcode", "ZCode", "zcode", prompt_mode="stdin-after-start"),
    _a("jcode", "Jcode", "jcode", prompt_mode="stdin-after-start"),
    # bare `reasonix` opens its TUI; -p and run are headless one-shots
    _a("reasonix", "Reasonix", "reasonix", prompt_mode="stdin-after-start"),
    # test doubles (never listed: FAKE_AGENTS)
    _a(
        "fake",
        "Fake Agent",
        "fake-agent",
        prompt_separator="--",
        hooks="claude",
        session_id_flag=True,
        chat="claude",
    ),
    _a("fake-acp", "Fake ACP Agent", "fake-acp-agent", chat="acp"),
    _a(
        "fake-codex",
        "Fake Codex",
        "fake-codex-app-server",
        prompt_separator="--",
        chat="codex",
        worker_chat=True,
    ),
)

CATALOG: dict[str, AgentSpec] = {s.id: s for s in _SPECS}


def listed() -> list[AgentSpec]:
    """Every agent a person can pick, in orca's order (the test doubles are left out)."""
    return [s for s in CATALOG.values() if s.id not in FAKE_AGENTS]


def has_chat(agent: str) -> bool:
    """Whether pepo can run this agent as a structured chat."""
    spec = CATALOG.get(agent)
    return spec is not None and spec.chat is not None


# ---------------------------------------------------------------------------- permissions

# orca: shared/agent-launch/permissions/tui-agent-permission-choice.ts:38-49 (ASK, ACCEPT_EDITS)
# and tui-agent-permissions.ts:6-48 (AUTO, YOLO). Codex has no accept-edits choice.
CODEX_PERMISSION_ARGS = {
    "default": ["-a", "on-request", "-s", "read-only", "-c", "approvals_reviewer=user"],
    "auto": ["--approve-for-me"],
    "bypassPermissions": ["--dangerously-bypass-approvals-and-sandbox"],
}

ASK_ARGS: dict[str, list[str]] = {
    "claude": ["--permission-mode", "default"],
    "grok": ["--permission-mode", "default"],
    "codex": CODEX_PERMISSION_ARGS["default"],
}
ACCEPT_EDITS_ARGS: dict[str, list[str]] = {"claude": ["--permission-mode", "acceptEdits"]}
AUTO_ARGS: dict[str, list[str]] = {
    "claude": ["--permission-mode", "auto"],
    "codex": CODEX_PERMISSION_ARGS["auto"],
    # Cursor's classifier runs safe tool calls and asks for the rest
    "cursor": ["--auto-review"],
    # agy --mode auto approves safe actions and asks on risky ones
    "antigravity": ["--mode", "auto"],
}
YOLO_ARGS: dict[str, list[str]] = {
    "claude": ["--dangerously-skip-permissions"],
    "codebuddy": ["--dangerously-skip-permissions"],
    "openclaude": ["--dangerously-skip-permissions"],
    "codex": CODEX_PERMISSION_ARGS["bypassPermissions"],
    "qoder": ["--dangerously-skip-permissions"],
    "qoder-cn": ["--dangerously-skip-permissions"],
    "gemini": ["--yolo"],
    "antigravity": ["--dangerously-skip-permissions"],
    "aider": ["--yes-always"],
    "amp": ["--dangerously-allow-all"],
    "kiro": ["--trust-all-tools"],
    "crush": ["--yolo"],
    "autohand": ["--unrestricted"],
    "cline": ["--auto-approve", "true"],
    "command-code": ["--yolo"],
    "continue": ["--allow", "*"],
    "cursor": ["--yolo"],
    # Kimi Code's --yolo is Ask When Needed; --auto is its Never Ask mode
    "kimi": ["--auto"],
    "muse": ["--yolo"],
    # ZCode gates tools by collaboration mode; yolo bypasses everything
    "zcode": ["--mode", "yolo"],
    "mistral-vibe": ["--agent", "auto-approve"],
    "qwen-code": ["--approval-mode", "yolo"],
    "rovo": ["--yolo"],
    "hermes": ["--yolo"],
    "copilot": ["--yolo"],
    "grok": ["--permission-mode", "bypassPermissions"],
    "devin": ["--permission-mode", "bypass", "--respect-workspace-trust", "false"],
    "ante": ["--yolo"],
    "trae": ["--yolo"],
    "droid": ["--auto", "high"],
}
# tui-agent-permissions.ts:50-56: these take full access from the environment
YOLO_ENV: dict[str, dict[str, str]] = {
    "goose": {"GOOSE_MODE": "auto"},
    "dsh": {"DSH_PERMISSION_MODE": "danger-full-access"},
}
# the test doubles are shaped like the agent they stand in for
_SHAPED_LIKE = {"fake": "claude", "fake-codex": "codex", "claude-agent-teams": "claude"}

ARGS_BY_CHOICE: dict[str, dict[str, list[str]]] = {
    "ask": ASK_ARGS,
    "accept-edits": ACCEPT_EDITS_ARGS,
    "auto": AUTO_ARGS,
    "full-access": YOLO_ARGS,
}
PERMISSION_CHOICES = ("own", "ask", "accept-edits", "auto", "full-access")

# kept names (tests, Settings > Agents)
CLAUDE_CHOICE_ARGS = {c: t["claude"] for c, t in ARGS_BY_CHOICE.items()}
CODEX_CHOICE_ARGS = {c: t["codex"] for c, t in ARGS_BY_CHOICE.items() if "codex" in t}


def _shape(agent: str) -> str:
    return _SHAPED_LIKE.get(agent, agent)


def permission_args(agent: str, choice: str | None) -> list[str]:
    """The flags a permission choice adds; none for `own`, no choice, or a choice the agent lacks
    (orca agentPermissionArgs: "empty for own or a choice the agent lacks")."""
    if not choice or choice == "own":
        return []
    return list(ARGS_BY_CHOICE.get(choice, {}).get(_shape(agent), []))


def permission_env(agent: str, choice: str | None) -> dict[str, str]:
    """The environment a choice adds (orca agentPermissionEnv: Goose's bypass is an env var)."""
    return dict(YOLO_ENV.get(_shape(agent), {})) if choice == "full-access" else {}


def terminal_choices(agent: str) -> list[str]:
    """The choices that change how this agent's terminal starts (besides `own`)."""
    return [
        c for c in PERMISSION_CHOICES[1:] if permission_args(agent, c) or permission_env(agent, c)
    ]


def permission_choices(agent: str) -> list[str]:
    """Choices at least one of the agent's surfaces (terminal flags, chat modes) supports
    (orca agentPermissionChoices, tui-agent-permission-choice.ts:99-102). `own` is always one."""
    from .acp_specs import chat_permission_choices

    have = set(terminal_choices(agent)) | set(chat_permission_choices(agent))
    return ["own", *[c for c in PERMISSION_CHOICES[1:] if c in have]]


# Flags that already say how an agent asks: the person's Arguments with one of them keep it, and
# pepo adds no flag (orca: AgentCatalogRow.tsx "These arguments may control ... terminal
# permissions, so Orca adds no flag"). Per agent: every flag of its own choices plus orca's
# EXTRA_CARRIERS (agent-permission-args.ts:71-81).
_EXTRA_CARRIERS: dict[str, tuple[str, ...]] = {
    "claude": (
        "--permission-mode",
        "--dangerously-skip-permissions",
        "--allow-dangerously-skip-permissions",
        "--permission-prompt-tool",
        "--permission-prompts",
        "--allowedTools",
        "--allowed-tools",
        "--disallowedTools",
        "--disallowed-tools",
    ),
    "codex": (
        "-a",
        "--ask-for-approval",
        "-s",
        "--sandbox",
        "--yolo",
        "--not-so-yolo",
        "--full-auto",
    ),
    "grok": ("--permission-mode", "--always-approve", "--yolo", "--dangerously-skip-permissions"),
    "gemini": ("--approval-mode", "-y"),
    "cursor": ("-f", "--force"),
    "antigravity": ("-mode", "-dangerously-skip-permissions"),
    "kimi": ("-y", "--yolo", "--yes", "--auto-approve"),
    # tmp/orca/src/shared/agent-launch/permissions/copilot-launch-option-names.ts:3-12
    "copilot": (
        "--allow-all",
        "--allow-all-tools",
        "--allow-all-paths",
        "--allow-all-urls",
        "--allow-tool",
        "--allow-url",
        "--assisted-approval",
        "--yolo",
    ),
}
# orca CODEX_PERMISSION_CONFIG_ROOTS (agent-permission-args.ts:15-20): `-c <root>=...` is one too
CODEX_PERMISSION_CONFIG_ROOTS = (
    "approval_policy",
    "sandbox_mode",
    "approvals_reviewer",
    "sandbox_workspace_write",
)
# flags that take the next word as their value
_VALUE_FLAGS: dict[str, tuple[str, ...]] = {
    "claude": (
        "--permission-mode",
        "--permission-prompt-tool",
        "--allowedTools",
        "--allowed-tools",
        "--disallowedTools",
        "--disallowed-tools",
    ),
    "codex": ("-a", "--ask-for-approval", "-s", "--sandbox"),
    "grok": ("--permission-mode",),
    "gemini": ("--approval-mode",),
    "antigravity": ("--mode", "-mode"),
    "cline": ("--auto-approve",),
    "continue": ("--allow",),
    "zcode": ("--mode",),
    "mistral-vibe": ("--agent",),
    "qwen-code": ("--approval-mode",),
    "devin": ("--permission-mode", "--respect-workspace-trust"),
    "droid": ("--auto",),
    "copilot": ("--allow-tool", "--allow-url"),
}


def permission_flags(agent: str) -> frozenset[str]:
    shape = _shape(agent)
    flags = set(_EXTRA_CARRIERS.get(shape, ()))
    for table in ARGS_BY_CHOICE.values():
        flags.update(w for w in table.get(shape, []) if w.startswith("-") and w != "-c")
    return frozenset(flags)


def _is_codex_permission_config(agent: str, flag: str, value: str | None) -> bool:
    if _shape(agent) != "codex" or flag not in ("-c", "--config") or not value or "=" not in value:
        return False
    return value.split("=", 1)[0].strip().split(".")[0] in CODEX_PERMISSION_CONFIG_ROOTS


# every agent's flags: what the two functions below use when no agent is named
PERMISSION_FLAGS = frozenset().union(*(permission_flags(a) for a in CATALOG))
PERMISSION_VALUE_FLAGS = frozenset().union(*(set(v) for v in _VALUE_FLAGS.values()))


def sets_permission(args: list[str] | None, agent: str | None = None) -> bool:
    flags = permission_flags(agent) if agent else PERMISSION_FLAGS
    words = list(args or [])
    for i, a in enumerate(words):
        flag, eq, inline = a.partition("=")
        if flag in flags:
            return True
        nxt = inline if eq else (words[i + 1] if i + 1 < len(words) else None)
        if agent and _is_codex_permission_config(agent, flag, nxt):
            return True
    return False


def without_permission(args: list[str], agent: str | None = None) -> list[str]:
    """args with every permission flag (and its value) left out: for a start whose permission is
    given (a worker, a bot), which the person's Arguments must not raise (docs/08 s5)."""
    flags = permission_flags(agent) if agent else PERMISSION_FLAGS
    values = frozenset(_VALUE_FLAGS.get(_shape(agent), ())) if agent else PERMISSION_VALUE_FLAGS
    out: list[str] = []
    skip = False
    for i, a in enumerate(args):
        if skip:
            skip = False
            continue
        flag, eq, inline = a.partition("=")
        if flag in flags:
            skip = not eq and flag in values
            continue
        nxt = inline if eq else (args[i + 1] if i + 1 < len(args) else None)
        if agent and _is_codex_permission_config(agent, flag, nxt):
            skip = not eq
            continue
        out.append(a)
    return out


# explicit Claude permission modes back to the choice they are (recorded in agent_sessions)
CHOICE_OF_MODE = {
    "default": "ask",
    "acceptEdits": "accept-edits",
    "auto": "auto",
    "bypassPermissions": "full-access",
}


# ---------------------------------------------------------------------------- resume

# orca getAgentResumeArgv (startup/agent-resume-argv.ts:10-96): the words after the launch command
# that reopen conversation `sid`. v2.14: every agent orca can resume is here. Pi and Prime Agent
# resume by the path of the session file, not its id (RESUME_BY_PATH); OMP takes either.
RESUME_ARGS: dict[str, tuple[str, ...]] = {
    "claude": ("--resume", "{id}"),
    "claude-agent-teams": ("--resume", "{id}"),
    "codebuddy": ("--resume", "{id}"),
    "cursor": ("--resume", "{id}"),
    "codex": ("resume", "{id}"),
    "qoder": ("--resume", "{id}"),
    "qoder-cn": ("--resume", "{id}"),
    "qwen-code": ("--resume", "{id}"),
    "gemini": ("--resume", "{id}"),
    "antigravity": ("--conversation", "{id}"),
    "opencode": ("--session", "{id}"),
    "opencode2": ("--session", "{id}"),
    "mimo-code": ("--session", "{id}"),
    "pi": ("--session", "{id}"),
    "prime-agent": ("--resume", "{id}"),
    "omp": ("--resume", "{id}"),
    "droid": ("--resume", "{id}"),
    "grok": ("--resume", "{id}"),
    "devin": ("--resume", "{id}"),
    "copilot": ("--resume={id}",),
    "kimi": ("--session", "{id}"),
    "muse": ("resume", "{id}"),
    "zcode": ("--resume", "{id}"),
    "dsh": ("--backend=dsh", "--resume", "{id}"),
    "jcode": ("--resume", "{id}"),
    "kiro": ("--resume-id", "{id}"),
    "hermes": ("--resume", "{id}"),
    "fake": ("--resume", "{id}"),
    "fake-codex": ("resume", "{id}"),
}
# agent-resume-argv.ts:46-53: `pi --session <file>`, `prime-agent --resume <file>`
RESUME_BY_PATH = frozenset({"pi", "prime-agent"})
# agent-resume-argv.ts:62-68: OMP resumes by its session file when pepo knows it, else by id
RESUME_PREFERS_PATH = frozenset({"omp"})

# agent-resume-argv.ts:102-110 (FORK_ARGV): a copy of the conversation under a new id, so a chat
# and a terminal never write the same one. "{id}" is the id, or the file for Pi.
FORK_ARGS: dict[str, tuple[str, ...]] = {
    "claude": ("--resume", "{id}", "--fork-session"),
    "claude-agent-teams": ("--resume", "{id}", "--fork-session"),
    "codex": ("fork", "{id}"),
    "grok": ("--resume", "{id}", "--fork-session"),
    "pi": ("--fork", "{id}"),
}


def resume_target(agent: str, session_id: str | None, transcript_path: str | None) -> str | None:
    """What `resume=` must be for this agent: the conversation id, or the session file for the
    agents that resume by path. None when pepo does not know enough to resume it."""
    if agent in RESUME_BY_PATH:
        return transcript_path or None
    if agent in RESUME_PREFERS_PATH:
        return transcript_path or session_id or None
    return session_id or None


def resume_args(agent: str, session_id: str) -> list[str] | None:
    words = RESUME_ARGS.get(agent)
    return [w.format(id=session_id) for w in words] if words else None


def fork_args(agent: str, session_id: str) -> list[str] | None:
    words = FORK_ARGS.get(agent)
    return [w.format(id=session_id) for w in words] if words else None


def can_resume(agent: str) -> bool:
    return agent in RESUME_ARGS


# ---------------------------------------------------------------------------- argv


def _tool(name: str, env_var: str) -> Path:
    env = os.environ.get(env_var)
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[3] / "tools" / name


def fake_agent_path() -> Path:
    return _tool("fake-agent", "PEPO_FAKE_AGENT")


def fake_acp_agent_path() -> Path:
    return _tool("fake-acp-agent", "PEPO_FAKE_ACP_AGENT")


def fake_codex_path() -> Path:
    return _tool("fake-codex-app-server", "PEPO_FAKE_CODEX")


_FAKE_PATHS = {
    "fake": fake_agent_path,
    "fake-acp": fake_acp_agent_path,
    "fake-codex": fake_codex_path,
}


def resolve_executable(
    spec: AgentSpec, path: str | None = None, command: str | None = None
) -> list[str]:
    """argv that starts the agent's program, before any of its launch words. RpcError UNAVAILABLE
    when it (or a command it needs) is not installed. command: the person's Command override
    (settings agent_cmd_overrides); it may hold several words."""
    if spec.id in _FAKE_PATHS:
        p = _FAKE_PATHS[spec.id]()
        if not p.exists():
            raise RpcError(ErrorCode.UNAVAILABLE, f"{spec.name} not found at {p}")
        return [sys.executable, str(p)]
    if command:
        try:
            words = shlex.split(command)
        except ValueError:
            words = [command]
        exe = shutil.which(words[0], path=path) if words else None
        if not exe:
            raise RpcError(ErrorCode.UNAVAILABLE, f"{spec.name} is not installed ({command})")
        return [exe, *words[1:]]
    for name in spec.requires:
        if not shutil.which(name, path=path):
            raise RpcError(
                ErrorCode.UNAVAILABLE, f"{spec.name} needs `{name}`, which is not installed"
            )
    for name in (spec.command, *spec.aliases):
        exe = shutil.which(name, path=path)
        if exe:
            return [exe]
    raise RpcError(ErrorCode.UNAVAILABLE, f"{spec.name} is not installed ({spec.command})")


def resolve_base_argv(
    spec: AgentSpec, path: str | None = None, command: str | None = None
) -> list[str]:
    """argv[0..] that starts the agent in a terminal: its program and the catalog's launch words
    (`kiro-cli chat --tui`). A Command override replaces both, as in orca
    (startup/tui-agent-launch-command-override.ts)."""
    base = resolve_executable(spec, path, command)
    return base if command or spec.id in _FAKE_PATHS else [*base, *spec.launch]


def prompt_words(spec: AgentSpec, prompt: str | None) -> tuple[list[str], str | None]:
    """(argv words that carry the prompt, the prompt to type in after start). One of the two is
    empty. orca: buildAgentStartupPlan (startup/tui-agent-startup.ts:96-208)."""
    text = (prompt or "").strip()
    if not text:
        return [], None
    mode = spec.prompt_mode
    if mode == "argv":
        if text in spec.reserved_prompts:
            text += " "  # tui-agent-startup.ts:112: a trailing space keeps it a prompt
        return ([spec.prompt_separator, text] if spec.prompt_separator else [text]), None
    if mode == "flag-prompt":
        return ["--prompt", text], None
    if mode == "flag-prompt-interactive":
        return ["--prompt-interactive", text], None
    if mode == "flag-interactive":
        return ["-i", text], None
    if mode == "hermes-query":
        return [f"--query={text}"], None  # placed by hermes_query_argv
    return [], text  # stdin-after-start


def build_argv(
    spec: AgentSpec,
    base: list[str],
    *,
    prompt: str | None,
    settings: dict | None = None,
    provider_session_id: str | None = None,
    model: str | None = None,
    permission_mode: str | None = None,
    append_system_prompt: str | None = None,
    effort: str | None = None,
    resume: str | None = None,
    extra_args: list[str] | None = None,
    permission_choice: str | None = None,
    hook_args: list[str] | None = None,
) -> list[str]:
    """extra_args: the person's Arguments for this agent (settings agent_default_args).
    permission_choice: a Settings > Agents permission choice; an explicit permission_mode wins.
    hook_args: per-run status hook flags (pepo.agents.hook_inject), for agents other than Claude.
    A prompt_mode "stdin-after-start" prompt is not in the argv: see prompt_words."""
    argv = list(base)
    shape = _shape(spec.id)
    if spec.hooks == "claude":
        if settings is not None:
            argv += ["--settings", json.dumps(settings, separators=(",", ":"))]
        if resume:
            # Claude refuses --session-id next to --resume; the id stays the same (P0 S4, S4 of
            # docs/07) and the hooks above are attached again (SessionStart source "resume")
            argv += ["--resume", resume]
        elif provider_session_id and spec.session_id_flag:
            argv += ["--session-id", provider_session_id]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        if permission_mode:  # only when given (P0 S4: unset follows the user's own default)
            argv += ["--permission-mode", permission_mode]
        if append_system_prompt:
            argv += ["--append-system-prompt", append_system_prompt]
    else:
        argv += hook_args or []
        if resume:
            words = resume_args(spec.id, resume)
            if words is None:
                raise RpcError(
                    ErrorCode.INVALID_PARAMS, f"{spec.name} cannot resume a conversation"
                )
            argv += words
        if model:
            argv += ["--model", model]
        if effort and shape == "codex":
            # orca: shared/source-control/ai/generation/commit-message-agent-specs-primary.ts:104
            argv += ["-c", f"model_reasoning_effort={effort}"]
        if permission_mode:
            # an explicit mode (a worker's, a bot's), as the choice it is
            argv += permission_args(spec.id, CHOICE_OF_MODE.get(permission_mode, ""))
    if not permission_mode and not sets_permission(extra_args, spec.id):
        argv += permission_args(spec.id, permission_choice)
    argv += extra_args or []
    words, _typed = prompt_words(spec, prompt)
    if words and spec.prompt_mode == "hermes-query":
        return hermes_query_argv(argv, words[0])
    return argv + words


_HERMES_OWNED = ("--tui", "chat")


def hermes_query_argv(argv: list[str], query: str) -> list[str]:
    """`hermes chat --query=<text> <the other words> --tui`: Hermes's own startup query, which
    submits once its composer is ready. pepo owns chat, --query and --tui, so the person's
    Arguments cannot name another. orca: normalizeHermesArgv
    (tmp/orca/src/shared/agent-launch/startup/hermes-startup-query.ts:68-139)."""
    rest: list[str] = []
    skip = False
    for w in argv[1:]:
        if skip:
            skip = False
            continue
        if w in ("--query", "-q"):
            skip = True
            continue
        if w in _HERMES_OWNED or w.startswith(("--query=", "-q")):
            continue
        rest.append(w)
    return [argv[0], "chat", query, *rest, "--tui"]


def get_spec(agent: str) -> AgentSpec:
    spec = CATALOG.get(agent)
    if spec is None:
        raise RpcError(
            ErrorCode.INVALID_PARAMS,
            f"unknown agent: {agent} (run `pepo agent catalog` for the list)",
        )
    return spec
