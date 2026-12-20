"""Claude Agent SDK glue: options, SDK message -> ChatEvent data, permission / question replies.

Kept free of daemon state so it can be unit tested on its own. The rules for replies are ported
from orca's structured Claude sessions (cited per function).
"""

from __future__ import annotations

import dataclasses
import shutil
import warnings
from collections.abc import Callable
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    CanUseToolShadowedWarning,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    PermissionResultAllow,
    PermissionResultDeny,
    PermissionUpdate,
    RateLimitEvent,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from pepo.contracts.models import PermissionDecision, Question, QuestionOption
from pepo.contracts.status import TurnOutcome

from .fake import FakeClaudeTransport, wants_fake
from .provider import TurnEnd

# pepo always passes can_use_tool (AskUserQuestion still goes through it); the SDK warns that
# bypassPermissions skips the callback for other tools, which is what the user chose.
warnings.filterwarnings("ignore", category=CanUseToolShadowedWarning)

SUMMARY_MAX = 120
RESULT_TEXT_MAX = 8000

# Tool input field that best says what a call does, in order of preference.
_SUMMARY_KEYS = ("command", "file_path", "path", "pattern", "url", "query", "description", "prompt")


def cli_path() -> str | None:
    """The user's own `claude` when installed (same version as terminal sessions), else None so
    the SDK uses its bundled CLI (integrator decision, P0 S4 decision 7)."""
    return shutil.which("claude")


def build_options(
    *,
    cwd: str,
    permission_mode: str,
    model: str | None,
    system_prompt: str | None,
    resume: str | None,
    env: dict[str, str],
    can_use_tool: Callable[..., Any],
    tools: list[str] | None = None,
    pre_tool_use: Callable[..., Any] | None = None,
) -> ClaudeAgentOptions:
    preset: dict[str, Any] = {"type": "preset", "preset": "claude_code"}
    if system_prompt:
        preset["append"] = system_prompt
    extra: dict[str, Any] = {}
    if tools is not None:
        extra["tools"] = tools  # contracts v2.3 tool policies (pepo.chat.tool_policy)
    if pre_tool_use is not None:
        # runs before the user's allow rules, which skip can_use_tool (pepo.chat.tool_policy);
        # "block": a hook that fails denies instead of letting the call through
        extra["hooks"] = {
            "PreToolUse": [HookMatcher(matcher=None, hooks=[pre_tool_use], on_failure="block")]
        }
    return ClaudeAgentOptions(
        **extra,
        cwd=cwd,
        model=model,
        # Always explicit: unset follows the user's defaultMode, which may be "auto" (P0 S4).
        permission_mode=permission_mode,  # type: ignore[arg-type]
        system_prompt=preset,  # type: ignore[arg-type]
        resume=resume,
        env=env,
        can_use_tool=can_use_tool,
        cli_path=cli_path(),
    )


def make_client(
    *,
    agent: str,
    cwd: str,
    permission_mode: str,
    model: str | None,
    system_prompt: str | None,
    resume: str | None,
    env: dict[str, str],
    can_use_tool: Callable[..., Any],
    tools: list[str] | None = None,
    pre_tool_use: Callable[..., Any] | None = None,
) -> ClaudeSDKClient:
    """One ClaudeSDKClient per chat session, kept alive across turns."""
    env = _launch_env(env)
    options = build_options(
        cwd=cwd,
        permission_mode=permission_mode,
        model=model,
        system_prompt=system_prompt,
        resume=resume,
        env=env,
        can_use_tool=can_use_tool,
        tools=tools,
        pre_tool_use=pre_tool_use,
    )
    if wants_fake(agent, env):
        transport = FakeClaudeTransport(
            cwd=cwd, env=env, permission_mode=permission_mode, model=model, session_id=resume
        )
        return ClaudeSDKClient(options, transport=transport)
    return ClaudeSDKClient(options)


def _launch_env(env: dict[str, str]) -> dict[str, str]:
    """The chat's env after every registered applier (pepo.agents.launch_env: the selected
    account). The SDK merges this over the daemon's env and cannot drop a key, so a variable an
    applier removes is blanked instead."""
    import os

    from pepo.agents.launch_env import chat_env
    from pepo.contracts.launchenv import blank_removed

    out = chat_env("claude", env)
    for key in env:
        if key not in out and key in os.environ:
            out[key] = ""
    # v2.14: a variable the launch asked to be left out is blanked for the same reason
    return blank_removed(out)


# ---------------------------------------------------------------------------- summaries


def one_line(text: str, limit: int = SUMMARY_MAX) -> str:
    s = " ".join(str(text).split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def tool_summary(name: str, inp: dict[str, Any] | None) -> str:
    inp = inp or {}
    if name == "AskUserQuestion":
        qs = inp.get("questions") or []
        if qs and isinstance(qs[0], dict):
            return one_line(str(qs[0].get("question", "")))
    for k in _SUMMARY_KEYS:
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            return one_line(v)
    for v in inp.values():
        if isinstance(v, str) and v.strip():
            return one_line(v)
    return ""


def result_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        text = content
    else:
        parts = []
        for b in content:
            if isinstance(b, dict):
                if b.get("type") == "text":
                    parts.append(str(b.get("text", "")))
                elif b.get("type") == "image":
                    parts.append("[image]")
            else:
                parts.append(str(b))
        text = "\n".join(parts)
    return text if len(text) <= RESULT_TEXT_MAX else text[:RESULT_TEXT_MAX] + "\n…"


# ---------------------------------------------------------------------------- message mapping


def message_events(msg: Any) -> list[tuple[str, dict[str, Any]]]:
    """ChatEvent (kind, data) pairs for one SDK message. Init / result are handled by the caller."""
    out: list[tuple[str, dict[str, Any]]] = []
    if isinstance(msg, AssistantMessage):
        parent = msg.parent_tool_use_id
        for b in msg.content:
            data: dict[str, Any]
            if isinstance(b, TextBlock):
                if not b.text:
                    continue
                kind, data = "assistant_text", {"text": b.text}
            elif isinstance(b, ThinkingBlock):
                if not b.thinking:
                    continue  # redacted thinking arrives empty (S4 trace)
                kind, data = "thinking", {"text": b.thinking}
            elif isinstance(b, ToolUseBlock):
                kind = "tool_use"
                data = {
                    "tool_use_id": b.id,
                    "name": b.name,
                    "input": b.input,
                    "summary": tool_summary(b.name, b.input),
                }
            else:
                name = getattr(b, "name", None)
                bid = getattr(b, "id", None)
                if not (name and bid):
                    continue
                inp = getattr(b, "input", None) or {}
                kind = "tool_use"
                data = {
                    "tool_use_id": bid,
                    "name": name,
                    "input": inp,
                    "summary": tool_summary(name, inp),
                    "server": True,
                }
            if parent:
                data["parent_tool_use_id"] = parent
            out.append((kind, data))
        if msg.error:
            out.append(("system", {"text": f"error: {msg.error}", "level": "error"}))
    elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
        for b in msg.content:
            if isinstance(b, ToolResultBlock):
                data = {
                    "tool_use_id": b.tool_use_id,
                    "is_error": bool(b.is_error),
                    "text": result_text(b.content),
                }
                if msg.parent_tool_use_id:
                    data["parent_tool_use_id"] = msg.parent_tool_use_id
                out.append(("tool_result", data))
    elif isinstance(msg, RateLimitEvent):
        info = getattr(msg, "rate_limit_info", None)
        status = getattr(info, "status", None) if info is not None else None
        if status == "rejected":
            out.append(("system", {"text": "rate limited", "level": "error"}))
    elif isinstance(msg, SystemMessage):
        if msg.subtype == "compact_boundary":
            out.append(("system", {"text": "conversation compacted"}))
    return out


# orca: tmp/orca/src/main/claude/structured/turns/claude-result-outcome.ts:4
ABORTED_TERMINAL_REASONS = frozenset({"aborted_streaming", "aborted_tools"})


def result_outcome(msg: ResultMessage) -> TurnOutcome:
    """User stops are error results too; abort reasons tell cancellation from failure."""
    # orca: tmp/orca/src/main/claude/structured/turns/claude-result-outcome.ts:14
    if msg.terminal_reason in ABORTED_TERMINAL_REASONS:
        return TurnOutcome.CANCELLATION
    if not msg.is_error:
        return TurnOutcome.SUCCESS
    return TurnOutcome.FAILURE


def init_session_id(msg: Any) -> str | None:
    """The Claude session id a turn's init message names (the adapter surface pepo.chat.service
    reads; pepo.chat.provider has the same three functions for Codex and ACP)."""
    if isinstance(msg, SystemMessage) and msg.subtype == "init":
        sid = msg.data.get("session_id")
        return sid if isinstance(sid, str) else None
    return None


def turn_end(msg: Any) -> TurnEnd | None:
    if not isinstance(msg, ResultMessage):
        return None
    outcome = result_outcome(msg)
    return TurnEnd(
        outcome,
        error=result_error(msg) if outcome == TurnOutcome.FAILURE else None,
        session_id=msg.session_id,
        duration_ms=msg.duration_ms,
        cost_usd=msg.total_cost_usd,
    )


def result_error(msg: ResultMessage) -> str:
    if msg.errors:
        return "; ".join(str(e) for e in msg.errors)
    if msg.result:
        return msg.result
    if msg.api_error_status:
        return f"API error (HTTP {msg.api_error_status})"
    return msg.subtype


# ---------------------------------------------------------------------------- requests


def suggestion_dicts(suggestions: list[PermissionUpdate]) -> list[dict[str, Any]]:
    out = []
    for s in suggestions:
        try:
            out.append(s.to_dict())
        except ValueError:
            continue
    return out


def permission_data(
    request_id: str, tool_name: str, inp: dict[str, Any], ctx: Any
) -> dict[str, Any]:
    """permission_request data (models.ChatEventKind comment)."""
    data: dict[str, Any] = {
        "request_id": request_id,
        "tool_name": tool_name,
        "input": inp,
        "summary": tool_summary(tool_name, inp),
    }
    for key in ("display_name", "description", "blocked_path", "decision_reason", "title"):
        v = getattr(ctx, key, None)
        if v:
            data[key] = v
    sugg = suggestion_dicts(list(getattr(ctx, "suggestions", None) or []))
    if sugg:
        data["suggestions"] = sugg
    return data


def question_id(q: dict[str, Any], index: int) -> str:
    """The key Claude expects in `answers`: the question text (orca falls back to the header)."""
    # orca: tmp/orca/src/main/claude/structured/permissions/claude-prompt-registry.ts:62
    for k in ("question", "header"):
        v = q.get(k)
        if isinstance(v, str) and v.strip():
            return v
    return f"question-{index + 1}"


def sdk_questions(inp: dict[str, Any]) -> list[dict[str, Any]]:
    return [q for q in (inp.get("questions") or []) if isinstance(q, dict)]


def to_questions(inp: dict[str, Any]) -> list[Question]:
    out = []
    for i, q in enumerate(sdk_questions(inp)):
        opts = []
        for o in q.get("options") or []:
            if isinstance(o, dict) and o.get("label"):
                opts.append(
                    QuestionOption(label=str(o["label"]), description=o.get("description") or None)
                )
        out.append(
            Question(
                text=question_id(q, i),
                header=q.get("header") or None,
                options=opts,
                multi=bool(q.get("multiSelect")),
            )
        )
    return out


class ReplyError(ValueError):
    pass


def is_plan(tool_name: str | None, inp: dict[str, Any] | None) -> bool:
    """ExitPlanMode with a plan text: orca answers it as a plan, not a tool approval."""
    # orca: tmp/orca/src/main/claude/structured/permissions/claude-permission-presentation.ts:54
    plan = (inp or {}).get("plan")
    return tool_name == "ExitPlanMode" and isinstance(plan, str) and bool(plan.strip())


def permission_reply(
    decision: PermissionDecision,
    suggestions: list[PermissionUpdate],
    *,
    plan: bool = False,
    by: str | None = None,
) -> PermissionResultAllow | PermissionResultDeny:
    """by "coordinator": the worker is told who denied it. orca has no words for that: it mails the
    reason from the coordinator instead (worker-approval-answer.ts:203-246)."""
    # orca: tmp/orca/src/main/claude/structured/journal/claude-structured-prompt-replies.ts:97
    if decision.decision in ("allow_once", "allow_session"):
        perms = None
        if decision.decision == "allow_session" and suggestions and not plan:
            # Claude suggests rules saved to settings files; "this session" must not persist them.
            perms = [dataclasses.replace(s, destination="session") for s in suggestions]
        return PermissionResultAllow(
            updated_input=decision.updated_input, updated_permissions=perms
        )
    if decision.message:
        what = "asked you to keep planning" if plan else "denied this action"
        who = "Your coordinator" if by == "coordinator" else "The user"
        msg = f"{who} {what} and said:\n{decision.message}"
    elif plan:
        msg = "The user asked you to keep planning. Revise the plan and call ExitPlanMode again."
    else:
        msg = f"{'Coordinator' if by == 'coordinator' else 'User'} denied this action."
    return PermissionResultDeny(message=msg)


def question_reply(
    inp: dict[str, Any], answers: dict[str, str | list[str]]
) -> tuple[PermissionResultAllow, dict[str, str | list[str]]]:
    """AskUserQuestion is answered by allowing it with updated_input.answers (P0 S4). Keys are
    the question text; multiSelect answers are lists (orca sends arrays), others strings."""
    # orca: tmp/orca/src/main/claude/structured/journal/claude-structured-prompt-replies.ts:133
    questions = sdk_questions(inp)
    out: dict[str, str | list[str]] = {}
    for i, q in enumerate(questions):
        qid = question_id(q, i)
        raw = answers.get(qid)
        if raw is None and isinstance(q.get("header"), str):
            raw = answers.get(q["header"])
        if raw is None:
            raw = answers.get(f"q{i + 1}")
        if raw is None:
            continue  # Claude's own card leaves a skipped question out
        values = [raw] if isinstance(raw, str) else [str(v) for v in raw]
        values = [v.strip() for v in values if v and v.strip()]
        if not values:
            continue
        out[qid] = values if q.get("multiSelect") else ", ".join(values)
    if not out:
        raise ReplyError("no answer for any question")
    return PermissionResultAllow(updated_input={**inp, "answers": out}), out


CANCELED_MESSAGE = "The user interrupted. End your turn and wait for them."


def canceled_reply() -> PermissionResultDeny:
    return PermissionResultDeny(message=CANCELED_MESSAGE, interrupt=True)
