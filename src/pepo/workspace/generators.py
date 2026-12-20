"""The agents that can write a commit message, a pull request or a branch name, and how each
one is started for a single answer with no session and no write access.

Ported from orca's generator table (MIT, see THIRD_PARTY_NOTICES.md):
  tmp/orca/src/shared/source-control/ai/generation/commit-message-agent-spec.ts:117-142 (omp)
  tmp/orca/src/shared/source-control/ai/generation/commit-message-agent-specs-primary.ts:35-247
  tmp/orca/src/shared/source-control/ai/generation/commit-message-agent-specs-secondary.ts:25-318
  tmp/orca/src/shared/source-control/ai/generation/commit-message-plan.ts:81-170 (extra args,
  custom command), commit-message-prompt.ts:225-272 (planCustomCommand),
  commit-message-model-parsers.ts (model listings), commit-message-agent-output.ts:18-60.

Kept from pepo's first P4 pass: Claude and Codex keep the arguments already verified here
(`-p --tools "" --no-session-persistence`, `exec --sandbox read-only --ephemeral`), and a blank
model means "let the agent use its own default" rather than orca's pinned default model.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import signal
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pepo.agents.launch_policy import default_agent
from pepo.contracts.rpc import ErrorCode, RpcError

from .masking import mask

TIMEOUT = 120.0
DISCOVERY_TIMEOUT = 20.0
DISCOVERY_TTL = 600.0
CUSTOM = "custom"
PROMPT = "{prompt}"
OPERATIONS = ("commit", "pr", "branch")

BASIC = ("low", "medium", "high")
OPENAI = ("low", "medium", "high", "xhigh")
CLAUDE = ("low", "medium", "high", "xhigh", "max")
PI = ("off", "low", "medium", "high", "xhigh")


@dataclass(frozen=True)
class Model:
    id: str
    label: str
    thinking: tuple[str, ...] = ()
    default: bool = False

    def view(self) -> dict[str, Any]:
        return dict(
            id=self.id, label=self.label, thinking=list(self.thinking), default=self.default
        )


Build = Callable[[str, str, str, str], list[str]]  # model, thinking, prompt, answer file


@dataclass(frozen=True)
class Spec:
    id: str
    label: str
    binary: str
    delivery: str  # "stdin" | "argv" | "file"
    build: Build
    models: tuple[Model, ...]
    default_model: str = ""
    # option groups a user's extra arguments replace instead of repeating
    singleton: tuple[tuple[str, ...], ...] = (("--model",),)
    discover: tuple[str, ...] | None = None  # arguments that list models
    discover_stdin: str = ""
    parse_models: Callable[[str], list[Model]] | None = None
    output: str = "text"
    needs_model: bool = False  # the CLI has no "use your default" form
    naming_only: bool = False
    stdin_payload: Callable[[str], str] = field(default=lambda prompt: prompt)


def _opt(flag: str, value: str, skip: str = "default") -> list[str]:
    return [flag, value] if value and value != skip else []


def label_from_id(model_id: str) -> str:
    """tmp/orca/src/shared/agent-session/options/model-catalog/model-id-label.ts:1-25"""
    text = re.sub(
        r"(^|[/-])([a-z]+-)((?:[1-9]\d|\d)(?:-(?:[1-9]\d|\d))+)(?=$|[-/\[])",
        lambda m: (
            m[0] if re.fullmatch(r"\d\d(?:-\d\d)+", m[3]) else m[1] + m[2] + m[3].replace("-", ".")
        ),
        model_id,
        flags=re.I,
    )
    text = re.sub(r"\[(\d+[km])\]$", lambda m: f" ({m[1].upper()} context)", text, flags=re.I)
    parts = [p for p in re.split(r"[/-]", text) if p]
    return " ".join(
        "GPT"
        if p.lower() == "gpt"
        else (p.upper() if len(p) <= 3 and p[:1].isdigit() else p[:1].upper() + p[1:])
        for p in parts
    )


def _openai_thinking(model_id: str) -> tuple[str, ...]:
    return OPENAI if re.search(r"gpt-5|codex", model_id, re.I) else ()


def _unique(models: list[Model]) -> list[Model]:
    seen: set[str] = set()
    out = []
    for m in models:
        if m.id and m.id not in seen:
            seen.add(m.id)
            out.append(m)
    return out


def parse_line_models(stdout: str) -> list[Model]:
    return _unique(
        [
            Model(line.strip(), label_from_id(line.strip()), _openai_thinking(line))
            for line in stdout.splitlines()
            if line.strip() and " " not in line.strip()
        ]
    )


def parse_pi_models(stdout: str) -> list[Model]:
    out = []
    for line in stdout.splitlines():
        parts = line.split()
        if len(parts) < 6 or parts[0] == "provider":
            continue
        provider, model, thinking = parts[0], parts[1], parts[4]
        out.append(
            Model(
                f"{provider}/{model}",
                f"{label_from_id(provider)} {label_from_id(model)}",
                PI if thinking == "yes" else (),
            )
        )
    return _unique(out)


def parse_cursor_models(stdout: str) -> list[Model]:
    out = []
    pattern = re.compile(
        r"^(\S+)(?:\s+-\s+(.+?))?(?:\s+\(((?:current|default)(?:,\s*(?:current|default))?)\))?$",
        re.I,
    )
    for raw in stdout.splitlines():
        m = pattern.match(raw.strip())
        if not m or (
            not m[2] and not re.fullmatch(r"[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?", m[1], re.I)
        ):
            continue
        out.append(
            Model(m[1], m[2] or m[1], _openai_thinking(m[1]), "default" in (m[3] or "").lower())
        )
    return _unique(out)


def parse_antigravity_models(stdout: str) -> list[Model]:
    out = []
    for raw in stdout.splitlines():
        line = raw.strip()
        ident, tab, label = line.partition("\t")
        ident, label = ident.strip(), (label.strip() if tab else ident.strip())
        if not ident or not label:
            continue
        if not tab and not re.fullmatch(r".+ \((?:low|medium|high|thinking)\)", ident, re.I):
            continue
        if tab and (re.search(r"\s", ident) or ident.lower() in ("id", "model")):
            continue
        out.append(Model(ident, label))
    return _unique(out)


def _json_object(stdout: str) -> Any:
    text = stdout.strip()
    try:
        return json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            return None
        try:
            return json.loads(text[start : end + 1])
        except ValueError:
            return None


def parse_omp_models(stdout: str) -> list[Model]:
    """tmp/orca/src/shared/agent-session/options/model-catalog/omp-model-list-probe.ts:34-70"""
    parsed = _json_object(stdout)
    rows = parsed.get("models") if isinstance(parsed, dict) else None
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        provider = str(row.get("provider") or "").strip()
        bare = str(row.get("id") or "").strip()
        ident = str(row.get("selector") or "").strip() or (
            f"{provider}/{bare}" if provider and bare else ""
        )
        if ident:
            out.append(Model(ident, str(row.get("name") or "").strip() or label_from_id(ident)))
    return _unique(out)


# tmp/orca/src/shared/agent-session/options/model-catalog/claude-model-list-probe.ts:5-23
CLAUDE_LIST_STDIN = (
    json.dumps(
        {
            "type": "control_request",
            "request_id": "pepo-model-discovery",
            "request": {"subtype": "list_models"},
        }
    )
    + "\n"
)
CLAUDE_LIST_ARGS = (
    "-p",
    "--input-format",
    "stream-json",
    "--output-format",
    "stream-json",
    "--verbose",
    "--strict-mcp-config",
    "--settings",
    '{"disableAllHooks":true}',
    "--no-session-persistence",
)


def parse_claude_models(stdout: str) -> list[Model]:
    """The `list_models` control response of `claude -p --input-format stream-json`
    (claude-model-list-probe.ts:150-200). Rows the CLI marks disabled are left out."""
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line.startswith("{") or "control_response" not in line:
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        response = parsed.get("response") if isinstance(parsed, dict) else None
        if not isinstance(response, dict) or response.get("subtype") != "success":
            continue
        rows = (response.get("response") or {}).get("models")
        if not isinstance(rows, list):
            continue
        default_runs = next(
            (
                r.get("resolvedModel")
                for r in rows
                if isinstance(r, dict) and r.get("value") == "default"
            ),
            None,
        )
        out = []
        for row in rows:
            if not isinstance(row, dict) or row.get("disabled") is True:
                continue
            ident = str(row.get("value") or "").strip()
            if not ident or ident == "default":
                continue
            name = str(row.get("displayName") or "").strip() or ident
            levels = row.get("supportedEffortLevels") if row.get("supportsEffort") is True else []
            thinking = tuple(x for x in CLAUDE if x in (levels or []))
            out.append(
                Model(
                    ident,
                    re.sub(r"^Claude (?=[a-z]+ \d)", "", name, flags=re.I),
                    thinking,
                    bool(default_runs) and row.get("resolvedModel") == default_runs,
                )
            )
        return _unique(out)
    return []


def antigravity_input(prompt: str) -> str:
    # tmp/orca/src/shared/text-generation/output/antigravity-generation-stream.ts:6-11
    event = {
        "event": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": prompt}]},
    }
    return json.dumps(event) + "\n"


def _claude(model: str, thinking: str, prompt: str, answer: str) -> list[str]:
    return [
        "-p",
        "--tools",
        "",
        "--no-session-persistence",
        *_opt("--model", model),
        *_opt("--effort", thinking),
    ]


def _codex(model: str, thinking: str, prompt: str, answer: str) -> list[str]:
    return [
        "exec",
        "--sandbox",
        "read-only",
        "--ephemeral",
        "--output-last-message",
        answer,
        *_opt("--model", model),
        *(["-c", f"model_reasoning_effort={thinking}"] if thinking else []),
        "-",
    ]


def _models(*rows: tuple[str, str] | tuple[str, str, tuple[str, ...]]) -> tuple[Model, ...]:
    return tuple(Model(*row) for row in rows)


_DEFAULT = _models(("default", "Config default"))
_COPILOT_GPT = ("low", "medium", "high")

SPECS: dict[str, Spec] = {
    spec.id: spec
    for spec in (
        Spec(
            "claude",
            "Claude",
            "claude",
            "stdin",
            _claude,
            _models(("haiku", "Haiku"), ("sonnet", "Sonnet", CLAUDE), ("opus", "Opus", CLAUDE)),
            "sonnet",
            discover=CLAUDE_LIST_ARGS,
            discover_stdin=CLAUDE_LIST_STDIN,
            parse_models=parse_claude_models,
        ),
        Spec(
            "codex",
            "Codex",
            "codex",
            "stdin",
            _codex,
            _models(
                ("gpt-5.6-terra", "GPT-5.6 Terra", OPENAI),
                ("gpt-5.5", "GPT-5.5", OPENAI),
                ("gpt-5.4", "GPT-5.4", OPENAI),
                ("gpt-5.4-mini", "GPT-5.4 Mini", OPENAI),
                ("gpt-5.3-codex", "GPT-5.3 Codex", OPENAI),
                ("gpt-5.3-codex-spark", "GPT-5.3 Codex Spark", OPENAI),
                ("gpt-5.2", "GPT-5.2", OPENAI),
            ),
            "gpt-5.6-terra",
            singleton=(("--model", "-m"),),
            discover=("app-server",),  # model/list over the app-server, see discover_codex
            output="file",
        ),
        Spec(
            "opencode",
            "OpenCode",
            "opencode",
            "stdin",
            lambda model, thinking, prompt, answer: [
                "run",
                *_opt("--model", model),
                "--agent",
                "build",
                "--format",
                "json",
                *_opt("--variant", thinking),
            ],
            _models(
                ("default", "Config default"),
                ("opencode/gpt-5.4-mini", "OpenCode GPT 5.4 Mini", OPENAI),
            ),
            "default",
            singleton=(("--model", "-m"), ("--agent",), ("--format",), ("--variant",)),
            discover=("models",),
            parse_models=parse_line_models,
            output="opencode-json",
        ),
        Spec(
            "opencode2",
            "OpenCode 2",
            "opencode2",
            "stdin",
            lambda model, thinking, prompt, answer: [
                "run",
                *(
                    ["--model", f"{model}#{thinking}" if thinking else model]
                    if model and model != "default"
                    else []
                ),
                "--agent",
                "build",
                "--format",
                "json",
            ],
            _models(
                ("default", "Config default"),
                ("opencode/gpt-5.4-mini", "OpenCode GPT 5.4 Mini", OPENAI),
            ),
            "default",
            singleton=(("--model", "-m"), ("--agent",), ("--format",)),
            discover=("models",),
            parse_models=parse_line_models,
            output="opencode-json",
        ),
        Spec(
            "pi",
            "Pi",
            "pi",
            "stdin",
            lambda model, thinking, prompt, answer: [
                "--print",
                "--no-session",
                "--no-tools",
                "--no-skills",
                "--no-context-files",
                "--mode",
                "text",
                *_opt("--model", model),
                *_opt("--thinking", thinking),
            ],
            _DEFAULT,
            "default",
            discover=("--list-models",),
            parse_models=parse_pi_models,
        ),
        Spec(
            "omp",
            "OMP",
            "omp",
            "file",
            lambda model, thinking, prompt, answer: [
                "--print",
                "--no-session",
                "--no-tools",
                "--no-extensions",
                "--no-skills",
                "--no-rules",
                "--mode",
                "text",
                *_opt("--model", model),
                *_opt("--thinking", thinking),
                prompt,
            ],
            _DEFAULT,
            "default",
            singleton=(("--model",), ("--thinking",)),
            discover=("models", "--json"),
            parse_models=parse_omp_models,
        ),
        Spec(
            "amp",
            "Amp",
            "amp",
            "stdin",
            lambda model, thinking, prompt, answer: [
                "--execute",
                "--no-notifications",
                "--no-ide",
                "--no-jetbrains",
                "--mode",
                model,
                *_opt("--effort", thinking),
            ],
            _models(
                ("smart", "Smart"),
                ("rush", "Rush"),
                ("large", "Large", BASIC),
                ("deep", "Deep", BASIC),
            ),
            "smart",
            singleton=(("--mode",),),
            needs_model=True,
            naming_only=True,
        ),
        Spec(
            "cursor",
            "Cursor",
            "cursor-agent",
            "stdin",
            lambda model, thinking, prompt, answer: [
                "--print",
                "--mode",
                "ask",
                "--trust",
                "--output-format",
                "text",
                "--model",
                model,
            ],
            _models(("auto", "Auto")),
            "auto",
            discover=("--list-models",),
            parse_models=parse_cursor_models,
            needs_model=True,
        ),
        Spec(
            "kimi",
            "Kimi",
            "kimi",
            "argv",
            lambda model, thinking, prompt, answer: [
                "--prompt",
                prompt,
                "--output-format",
                "stream-json",
                *_opt("--model", model),
            ],
            _models(
                ("default", "Config default"),
                ("kimi-code/kimi-for-coding", "Kimi for Coding"),
                ("kimi-code/k3", "Kimi K3"),
            ),
            "default",
            singleton=(("--model", "-m"), ("--output-format",)),
            output="kimi-stream-json",
        ),
        Spec(
            "muse",
            "Muse",
            "muse",
            "argv",
            lambda model, thinking, prompt, answer: [
                "exec",
                "--no-session-log",
                "--approval-mode",
                "on-request",
                "--approval-judge",
                "off",
                "--disable-shell",
                "--disable-write",
                "--disable-web-tools",
                *_opt("--model", model),
                *_opt("--reasoning-effort", thinking),
                "--",
                prompt,
            ],
            _DEFAULT,
            "default",
            singleton=(("--model",), ("--reasoning-effort",)),
            naming_only=True,
        ),
        Spec(
            "dsh",
            "DeepSeek Harness",
            "dsh",
            "stdin",
            lambda model, thinking, prompt, answer: ["--profile", "headless", "-"],
            _DEFAULT,
            "default",
            singleton=(("--profile",),),
        ),
        Spec(
            "copilot",
            "GitHub Copilot",
            "copilot",
            "argv",
            lambda model, thinking, prompt, answer: [
                "--prompt",
                prompt,
                "--silent",
                "--stream",
                "off",
                "--no-custom-instructions",
                "--model",
                model,
                *_opt("--effort", thinking),
                "--available-tools=view,glob,grep",
                "--allow-tool=read",
                "--deny-tool=write",
                "--deny-tool=shell",
                "--deny-tool=memory",
                "--disable-builtin-mcps",
                "--allow-all-paths",
            ],
            _models(
                ("auto", "Auto"),
                ("claude-haiku-4.5", "Claude Haiku 4.5"),
                ("claude-sonnet-4.5", "Claude Sonnet 4.5"),
                ("claude-sonnet-4.6", "Claude Sonnet 4.6", _COPILOT_GPT),
                ("claude-opus-4.5", "Claude Opus 4.5"),
                ("claude-opus-4.6", "Claude Opus 4.6", _COPILOT_GPT),
                ("claude-opus-4.6-fast", "Claude Opus 4.6 Fast", _COPILOT_GPT),
                ("claude-opus-4.7", "Claude Opus 4.7", _COPILOT_GPT),
                ("gpt-4.1", "GPT-4.1"),
                ("gpt-5-mini", "GPT-5 Mini", _COPILOT_GPT),
                ("gpt-5.2", "GPT-5.2", _COPILOT_GPT),
                ("gpt-5.2-codex", "GPT-5.2 Codex", _COPILOT_GPT),
                ("gpt-5.3-codex", "GPT-5.3 Codex", _COPILOT_GPT),
                ("gpt-5.4", "GPT-5.4", _COPILOT_GPT),
                ("gpt-5.4-mini", "GPT-5.4 Mini", _COPILOT_GPT),
                ("gpt-5.5", "GPT-5.5", _COPILOT_GPT),
            ),
            "auto",
            needs_model=True,
        ),
        Spec(
            "antigravity",
            "Antigravity",
            "agy",
            "stdin",
            lambda model, thinking, prompt, answer: [
                "--print=",
                "--input-format=stream-json",
                "--output-format=stream-json",
                "--sandbox",
                *_opt("--model", model),
                *_opt("--effort", thinking),
            ],
            _DEFAULT,
            "default",
            singleton=(("--model", "-m"), ("--effort",)),
            discover=("models",),
            parse_models=parse_antigravity_models,
            output="antigravity-stream-json",
            stdin_payload=antigravity_input,
        ),
        Spec(
            "jcode",
            "Jcode",
            "jcode",
            "argv",
            lambda model, thinking, prompt, answer: [
                "--no-update",
                "--quiet",
                "--no-selfdev",
                "--tool-profile",
                "none",
                "--tools=",
                *_opt("--model", model),
                "run",
                "--json",
                prompt,
            ],
            _DEFAULT,
            "default",
            discover=("--no-update", "--quiet", "model", "list"),
            parse_models=parse_line_models,
        ),
    )
}


# ---------------------------------------------------------------- choosing


@dataclass
class Choice:
    agent: str
    model: str = ""
    thinking: str = ""
    args: list[str] = field(default_factory=list)
    command: str = ""  # the agent's command (agent_cmd_overrides) or the custom template


def _unavailable(message: str) -> RpcError:
    return RpcError(ErrorCode.UNAVAILABLE, message)


def resolve(settings: Any, operation: str) -> Choice:
    """Which generator writes this text. A per action choice wins, then the Git setting, then
    the default agent, then Claude (orca resolveCommitMessageAgentChoice,
    commit-message-agent-spec.ts:181-200)."""
    assert operation in OPERATIONS
    agent = getattr(settings, f"{operation}_agent", None) or settings.source_agent
    disabled = set(settings.disabled_agents or [])
    if agent in (None, "", "auto"):
        preferred = default_agent(settings)
        agent = preferred if preferred in SPECS and preferred not in disabled else "claude"
    try:
        args = shlex.split(settings.source_args or "")
    except ValueError:
        raise _unavailable("Extra arguments have an unclosed quote. Check Git settings.") from None
    model = (getattr(settings, f"{operation}_model", None) or settings.source_model or "").strip()
    thinking = (settings.source_thinking or "").strip()
    if agent == CUSTOM:
        command = (settings.source_custom_command or "").strip()
        if not command:
            raise _unavailable("Custom command is empty. Set it in Git settings.")
        return Choice(CUSTOM, model, thinking, args, command)
    spec = SPECS.get(agent)
    if spec is None or agent in disabled:
        raise _unavailable("Choose an enabled generation agent in Git settings.")
    if spec.naming_only and operation != "branch":
        # tmp/orca/.../commit-message-agent-spec.ts:147-152: no read-only tool policy
        raise _unavailable(f"{spec.label} can only name branches. Choose another agent.")
    return Choice(agent, model, thinking, args, settings.agent_cmd_overrides.get(agent) or "")


def _drop_singletons(base: list[str], user: list[str], groups: tuple[tuple[str, ...], ...]):
    """A user's `--model x` replaces the generated one instead of following it: a repeated
    option makes some CLIs parse a list and fail (commit-message-plan.ts singletonOptions)."""

    def names(arg: str) -> str:
        return arg.split("=", 1)[0]

    taken = {alias for group in groups if any(names(a) in group for a in user) for alias in group}
    out: list[str] = []
    skip = False
    for i, arg in enumerate(base):
        if skip:
            skip = False
            continue
        if names(arg) in taken and arg.startswith("-"):
            skip = "=" not in arg and i + 1 < len(base) and not base[i + 1].startswith("-")
            continue
        out.append(arg)
    return out


def _insert(base: list[str], user: list[str], prompt: str, delivery: str) -> list[str]:
    """commit-message-plan.ts:81-113: before a trailing prompt (and its `--`), else at the end."""
    if not user:
        return base
    if base and base[-1] == "-":
        return [*base[:-1], *user, "-"]
    if delivery in ("argv", "file") and base and base[-1] == prompt:
        at = -2 if len(base) > 1 and base[-2] == "--" else -1
        return [*base[:at], *user, *base[at:]]
    return [*base, *user]


def command_of(override: str, spec: Spec) -> list[str]:
    """The agent's command from Settings > Agents: a path as it is (it may hold spaces), else
    words split like a shell would."""
    if not override:
        return [spec.binary]
    if os.path.exists(override):
        return [override]
    try:
        return shlex.split(override) or [spec.binary]
    except ValueError:
        raise _unavailable(f"The {spec.label} command has an unclosed quote.") from None


@dataclass
class Plan:
    argv: list[str]
    stdin: str | None
    label: str
    output: str = "text"
    env: dict[str, str] = field(default_factory=dict)
    custom: bool = False


def plan(choice: Choice, prompt: str, folder: Path) -> Plan:
    answer = str(folder / "answer")
    if choice.agent == CUSTOM:
        # commit-message-prompt.ts:225-272: words are grouped, never run through a shell
        try:
            tokens = shlex.split(choice.command)
        except ValueError:
            raise _unavailable("Custom command has an unclosed quote.") from None
        env: dict[str, str] = {}
        while tokens and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tokens[0]):
            name, _, value = tokens.pop(0).partition("=")
            env[name] = value
        if not tokens:
            raise _unavailable("Custom command must start with a program name.")
        uses = any(PROMPT in token for token in tokens)
        argv = [token.replace(PROMPT, prompt) for token in tokens]
        trailing = uses and tokens[-1] == PROMPT
        if choice.args:
            argv = [*argv[:-1], *choice.args, argv[-1]] if trailing else [*argv, *choice.args]
        return Plan(argv, None if uses else prompt, tokens[0], env=env, custom=True)
    spec = SPECS[choice.agent]
    model = choice.model or (spec.default_model if spec.needs_model else "")
    shown = prompt
    if spec.delivery == "file":
        file = folder / "prompt.txt"
        file.write_text(prompt)
        shown = f"@{file}"
    base = spec.build(model, choice.thinking, shown, answer)
    base = _drop_singletons(base, choice.args, spec.singleton)
    argv = [*command_of(choice.command, spec), *_insert(base, choice.args, shown, spec.delivery)]
    stdin = spec.stdin_payload(prompt) if spec.delivery == "stdin" else None
    return Plan(argv, stdin, spec.label, spec.output)


# ---------------------------------------------------------------- output


def _json_lines(stdout: str) -> list[Any]:
    events = []
    for line in stdout.splitlines():
        if line.strip():
            events.append(json.loads(line))
    return events


def parse_output(kind: str, stdout: str, answer: Path) -> str:
    """The answer text out of each CLI's own output shape."""
    if kind == "file":
        return answer.read_text() if answer.exists() else stdout
    if kind == "text":
        return stdout
    if kind == "antigravity-stream-json":
        # v2.14: orca's reader, which recovers events that are spread over several lines or sit
        # between log lines (pepo.workspace.antigravity_stream)
        from . import antigravity_stream

        try:
            return antigravity_stream.parse_output(stdout)
        except antigravity_stream.AntigravityOutputError as e:
            raise _unavailable(mask(str(e))) from None
    try:
        events = _json_lines(stdout)
    except ValueError:
        raise RpcError(ErrorCode.BAD_STATE, "The agent's output could not be read.") from None
    if kind == "opencode-json":
        # tmp/orca/src/shared/text-generation/output/opencode-generation-output.ts:24-60
        parts: dict[str, str] = {}
        for n, event in enumerate(e for e in events if isinstance(e, dict)):
            if event.get("type") == "step_start":
                parts.clear()
            elif event.get("type") == "error":
                err = event.get("error") or {}
                detail = (err.get("data") or {}).get("message") or err.get("message")
                raise _unavailable(mask(detail or err.get("name") or "OpenCode reported an error."))
            elif event.get("type") == "text" and isinstance(event.get("part"), dict):
                part = event["part"]
                if "text" in part:
                    parts[part.get("id") or f"anonymous-{n}"] = part["text"]
        return "\n".join(parts.values())
    if kind == "kimi-stream-json":
        # .../output/kimi-generation-output.ts:31-55: the last assistant message without tools
        text = ""
        for event in events:
            if isinstance(event, dict) and event.get("role") == "assistant":
                text = "" if event.get("tool_calls") else (event.get("content") or "")
        return text
    return stdout


_THINK = (("<think>", "</think>"), ("◁think▷", "◁/think▷"))


def clean(raw: str, *, custom: bool = False) -> str:
    """tmp/orca/src/shared/source-control/ai/generation/commit-message-agent-output.ts:18-60,
    78-88: no progress preamble, reasoning block, enclosing fence or leading bullet."""
    text = raw.strip()
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("text"), str):  # jcode --json
            text = parsed["text"]
    text = text.replace("\r\n", "\n").strip()
    tokens = re.search(r"\n\[Tokens\]\s", text)
    if tokens:
        text = text[: tokens.start()].rstrip()
    first, newline, rest = text.partition("\n")
    if newline and (
        re.match(r"(generating|thinking)\b", first, re.I) or re.fullmatch(r"[.…]+", first.strip())
    ):
        text = rest.strip()
    for opening, closing in _THINK:
        if text.startswith(opening):
            end = text.find(closing, len(opening))
            text = text if end == -1 else text[end + len(closing) :].strip()
        elif custom and closing in text and opening not in text[: text.find(closing)]:
            text = text[text.find(closing) + len(closing) :].strip()
    fenced = re.fullmatch(r"```[ \t]*[A-Za-z0-9_-]*[ \t]*\n(.*)\n[ \t]*```", text, re.S)
    if fenced:
        text = fenced[1].strip()
    return re.sub(r"^(\s*)(?:[-*•●]\s+|\d+[.)]\s+)", r"\1", text).strip()


def failure_excerpt(stdout: bytes, stderr: bytes) -> str:
    """A short, masked look at what the agent printed when it failed (orca
    excerptAgentFailureOutput + sanitizeAgentFailureDetail)."""
    source = stderr if stderr.strip() else stdout
    lines = [ln.strip() for ln in source.decode(errors="replace").splitlines() if ln.strip()]
    if not lines:
        return ""
    picked = lines if len(lines) <= 3 else [*lines[:2], lines[-1]]
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", " ".join(picked))
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    return mask(text)[:240]


async def _communicate(proc, payload: bytes | None, timeout: float) -> tuple[bytes, bytes]:
    try:
        return await asyncio.wait_for(proc.communicate(payload), timeout)
    except (TimeoutError, asyncio.CancelledError):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        await proc.wait()
        raise


def _child_env(own: dict[str, str] | None) -> dict[str, str] | None:
    """The daemon's environment with `own` on top, minus what `own` asks to be left out (the
    sign-in variables a managed account takes away: pepo.contracts.launchenv)."""
    if not own:
        return None
    from pepo.contracts.launchenv import apply_removed

    return apply_removed({**os.environ, **own})


async def run(choice: Choice, prompt: str, cwd: str, env: dict[str, str] | None = None) -> str:
    """One answer from the chosen generator. Cancelling kills its whole process group.
    `env` is added to the daemon's own: the selected account's folder (orca prepares the same
    account env for generation as for a launch, text-generation/execution/
    commit-message-agent-environment.ts:112-160)."""
    extra = dict(env or {})
    with tempfile.TemporaryDirectory(prefix="pepo-generation-") as folder:
        planned = plan(choice, prompt, Path(folder))
        try:
            proc = await asyncio.create_subprocess_exec(
                *planned.argv,
                cwd=cwd,
                start_new_session=True,
                stdin=asyncio.subprocess.PIPE
                if planned.stdin is not None
                else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_child_env({**extra, **planned.env}),
            )
        except OSError as e:
            raise _unavailable(
                f"{planned.label} could not start: {e.strerror or 'not found'}"
            ) from None
        payload = planned.stdin.encode() if planned.stdin is not None else None
        stdout, stderr = await _communicate(proc, payload, TIMEOUT)
        if proc.returncode:
            detail = failure_excerpt(stdout, stderr)
            raise _unavailable(
                f"{planned.label} exited with status {proc.returncode}"
                + (f": {detail}" if detail else "")
            )
        raw = parse_output(planned.output, stdout.decode(errors="replace"), Path(folder) / "answer")
        answer = clean(raw, custom=planned.custom)
        if not answer:
            raise RpcError(ErrorCode.BAD_STATE, "Empty response from agent")
        return answer


# ---------------------------------------------------------------- model discovery

_cache: dict[tuple[str, str], tuple[float, list[Model]]] = {}


async def discover_codex(command: list[str], env: dict[str, str] | None = None) -> list[Model]:
    """`model/list` over `codex app-server` (newline-delimited JSON-RPC on stdio).
    tmp/orca/src/main/text-generation/models/codex-model-list-discovery.ts:34-110,
    tmp/orca/src/main/codex/structured/catalog/codex-structured-model-catalog.ts:57-90."""
    proc = await asyncio.create_subprocess_exec(
        *command,
        "app-server",
        start_new_session=True,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=_child_env(env),
    )
    assert proc.stdin and proc.stdout
    next_id = 0

    async def request(method: str, params: dict[str, Any] | None = None) -> Any:
        nonlocal next_id
        next_id += 1
        message: dict[str, Any] = {"method": method, "id": next_id}
        if params is not None:
            message["params"] = params
        proc.stdin.write((json.dumps(message) + "\n").encode())
        await proc.stdin.drain()
        while line := await proc.stdout.readline():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get("id") == next_id:
                if "error" in record:
                    raise _unavailable("Codex could not list its models.")
                return record.get("result")
        raise _unavailable("Codex closed before listing its models.")

    models: list[Model] = []
    try:
        async with asyncio.timeout(DISCOVERY_TIMEOUT):
            await request(
                "initialize", {"clientInfo": {"name": "pepo", "title": "pepo", "version": "0"}}
            )
            proc.stdin.write(b'{"method":"initialized"}\n')
            cursor = None
            for _ in range(20):
                params: dict[str, Any] = {"limit": 100}
                if cursor:
                    params["cursor"] = cursor
                page = await request("model/list", params) or {}
                for row in page.get("data") or []:
                    if not isinstance(row, dict) or row.get("hidden") is True:
                        continue
                    ident = row.get("model") or row.get("id")
                    if not ident:
                        continue
                    efforts = tuple(
                        e["reasoningEffort"]
                        for e in row.get("supportedReasoningEfforts") or []
                        if isinstance(e, dict) and e.get("reasoningEffort")
                    )
                    models.append(
                        Model(
                            ident,
                            row.get("displayName") or ident,
                            efforts,
                            row.get("isDefault") is True,
                        )
                    )
                cursor = page.get("nextCursor")
                if not cursor:
                    break
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        await proc.wait()
    return _unique(models)


async def discover(
    agent: str, settings: Any, *, refresh: bool = False, env: dict[str, str] | None = None
) -> dict[str, Any]:
    """The models an agent offers. A dynamic agent is asked (its own listing command, cached ten
    minutes); when it cannot answer, the built-in list stands and `discovered` is false."""
    spec = SPECS.get(agent)
    if spec is None:
        raise RpcError(ErrorCode.NOT_FOUND, "Unknown generation agent")
    try:
        command = command_of(settings.agent_cmd_overrides.get(agent) or "", spec)
    except RpcError:
        command = [spec.binary]
    # the account is part of the key: another account may be offered other models
    key = (agent, " ".join([*command, *sorted((env or {}).values())]))
    found: list[Model] = []
    error = ""
    cached = _cache.get(key)
    if cached and not refresh and time.monotonic() - cached[0] < DISCOVERY_TTL:
        found = cached[1]
    elif spec.discover:
        try:
            if agent == "codex":
                found = await discover_codex(command, env)
            else:
                proc = await asyncio.create_subprocess_exec(
                    *command,
                    *spec.discover,
                    start_new_session=True,
                    stdin=asyncio.subprocess.PIPE
                    if spec.discover_stdin
                    else asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=_child_env(env),
                )
                payload = spec.discover_stdin.encode() if spec.discover_stdin else None
                stdout, _ = await _communicate(proc, payload, DISCOVERY_TIMEOUT)
                assert spec.parse_models
                found = spec.parse_models(stdout.decode(errors="replace"))
        except RpcError as e:
            error = e.message
        except TimeoutError:
            error = f"{spec.label} did not answer in time."
        except OSError as e:
            error = f"{spec.label} could not start: {e.strerror or 'not found'}"
        if found:
            _cache[key] = (time.monotonic(), found)
    static = list(spec.models)
    merged = (
        _unique([*(m for m in static if m.id in ("default", "auto")), *found]) if found else static
    )
    return dict(
        agent=agent,
        label=spec.label,
        dynamic=bool(spec.discover),
        discovered=bool(found),
        error=mask(error),
        default_model=spec.default_model,
        models=[m.view() for m in merged],
    )


def catalog(settings: Any) -> list[dict[str, Any]]:
    disabled = set(settings.disabled_agents or [])
    rows = [
        dict(
            id=spec.id,
            label=spec.label,
            binary=settings.agent_cmd_overrides.get(spec.id) or spec.binary,
            dynamic=bool(spec.discover),
            naming_only=spec.naming_only,
            disabled=spec.id in disabled,
            default_model=spec.default_model,
            models=[m.view() for m in spec.models],
        )
        for spec in SPECS.values()
    ]
    rows.append(
        dict(
            id=CUSTOM,
            label="Custom command",
            binary=settings.source_custom_command or "",
            dynamic=False,
            naming_only=False,
            disabled=False,
            default_model="",
            models=[],
        )
    )
    return rows
