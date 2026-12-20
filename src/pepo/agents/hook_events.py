"""Every agent's hook events in one vocabulary (docs/10-p5.html section 4).

pepo's status rules read Claude Code's events (pepo.contracts.status.claude_hook_state, ported from
orca's compatible-lifecycle-events.ts). Each other agent names its events its own way, so its
payload is first rewritten as the Claude event that means the same: canonical(source, payload)
returns that event, or None when the event says nothing about state. The rules per agent are
orca's normalizers, cited on each function
(tmp/orca/src/shared/agent-hook-listener/providers/<agent>/<agent>-events.ts).

What the rewritten event carries: hook_event_name, and where the agent gave them prompt,
tool_name, tool_input, last_assistant_message, error, session_id, transcript_path. A tool that asks
the person a question becomes AskUserQuestion, so its row reads "waiting" as Claude's does.

orca also keeps subagent rosters, background tasks and per-pane caches for these agents; pepo's
agent row has one state, so those parts are not ported (a subagent's events never move the row).

v2.14: orca's other six hook targets and its two in-agent plugin families are in
pepo.agents.hook_events_r2, whose rules also get a per-session memory.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

ASK = "AskUserQuestion"
Payload = dict[str, Any]
# (payload, previous state of the row) -> canonical event name, or None
Rule = Callable[[Payload, str | None], str | None]

_PROMPT_KEYS = ("prompt", "user_prompt", "userPrompt", "user_message", "initial_prompt")
_TOOL_KEYS = ("tool_name", "toolName", "tool")
_INPUT_KEYS = ("tool_input", "toolInput", "tool_args", "toolArgs", "args", "arguments", "input")
_REPLY_KEYS = (
    "last_assistant_message",
    "lastAssistantMessage",
    "prompt_response",
    "response",
    "text",
    "final_message",
)
_SESSION_KEYS = ("session_id", "sessionId", "conversation_id", "conversationId", "thread_id")
_TRANSCRIPT_KEYS = ("transcript_path", "transcriptPath", "rollout_path")


def _first(p: Payload, keys: tuple[str, ...]) -> Any:
    for k in keys:
        v = p.get(k)
        if v not in (None, ""):
            return v
    return None


def _norm(name: Any) -> str:
    return str(name or "").replace("_", "").replace("-", "").replace(".", "").lower()


def is_ask_tool(tool: Any) -> bool:
    """A tool that asks the person (orca isAskUserQuestionTool and its per-agent variants:
    kimi-events.ts:11-13, droid-tool-fields.ts isDroidAskUserTool, copilot isAskUserTool)."""
    return _norm(tool) in ("askuserquestion", "askuser", "ask", "askquestion", "userinput")


def _interrupted(p: Payload) -> bool:
    return p.get("is_interrupt") is True


# ---------------------------------------------------------------------------- per agent


def _claude_like(p: Payload, prev: str | None) -> str | None:
    name = p.get("hook_event_name")
    if name == "Stop" and _interrupted(p):
        # compatible-lifecycle-events.ts:107 (interrupted: Stop with is_interrupt)
        return "Interrupt"
    return name if isinstance(name, str) else None


def _codebuddy(p: Payload, prev: str | None) -> str | None:
    """compatible-lifecycle-events.ts:62-74: CodeBuddy sends SessionStart after the prompt and
    PermissionRequest before its auto-review allows, so neither says anything; a real prompt
    arrives as a Notification."""
    name = p.get("hook_event_name")
    if name in ("SessionStart", "PermissionRequest"):
        return None
    if name == "PreToolUse":
        p.pop("tool_name", None)  # PreToolUse is always work here, also for its question tool
        return name
    if (
        name == "Notification"
        and p.get("notification_type") == "permission_prompt"
        and p.get("message") == "needs your permission to use AskUserQuestion"
    ):
        p["tool_name"] = ASK
    return _claude_like(p, prev)


def _codex(p: Payload, prev: str | None) -> str | None:
    """codex-events.ts:164-320, without its subagent roster: a subagent's events (agent_id set)
    and SubagentStart / SubagentStop never move the lead's row."""
    name = p.get("hook_event_name")
    if name in ("SubagentStart", "SubagentStop") or p.get("agent_id"):
        return None
    if name == "SessionStart":
        p.setdefault("source", "startup")
    return name if isinstance(name, str) else None


def _gemini(p: Payload, prev: str | None) -> str | None:
    """gemini-events.ts:20-31."""
    return {
        "BeforeAgent": "UserPromptSubmit",
        "BeforeTool": "PreToolUse",
        "PreToolUse": "PreToolUse",
        "AfterTool": "PostToolUse",
        "PostToolUse": "PostToolUse",
        "AfterAgent": "Stop",
    }.get(str(p.get("hook_event_name")))


def _cursor(p: Payload, prev: str | None) -> str | None:
    """cursor-events.ts:22-75. stop carries a status: completed, error, or anything else for a
    turn the person stopped."""
    name = p.get("hook_event_name")
    if name == "beforeSubmitPrompt":
        return "UserPromptSubmit"
    if name in ("preToolUse", "beforeShellExecution", "beforeMCPExecution"):
        if name == "beforeShellExecution" and not p.get("tool_name"):
            p["tool_name"] = "Shell"
            p.setdefault("tool_input", {"command": p.get("command")})
        return "PreToolUse"
    if name in ("sessionStart", "postToolUse"):
        return "PostToolUse"  # cursor's sessionStart comes with the first prompt: work
    if name == "postToolUseFailure":
        return "PostToolUseFailure"
    if name == "afterAgentResponse":
        return None if prev == "done" else "PostToolUse"
    if name == "stop":
        status = p.get("status")
        if status == "error":
            return "StopFailure"
        if isinstance(status, str) and status != "completed":
            return "Interrupt"
        return "Stop"
    return "SessionEnd" if name == "sessionEnd" else None


def _command_code(p: Payload, prev: str | None) -> str | None:
    """command-code-events.ts:14-21."""
    name = p.get("hook_event_name")
    return name if name in ("PreToolUse", "PostToolUse", "Stop") else None


_COPILOT_NAMES = {
    "sessionstart": "SessionStart",
    "sessionend": "SessionEnd",
    "userpromptsubmit": "UserPromptSubmit",
    "userpromptsubmitted": "UserPromptSubmit",
    "pretooluse": "PreToolUse",
    "posttooluse": "PostToolUse",
    "posttoolusefailure": "PostToolUseFailure",
    "stop": "Stop",
    "agentstop": "Stop",
    "erroroccurred": "ErrorOccurred",
    "permissionrequest": "PermissionRequest",
    "notification": "Notification",
}


def _copilot(p: Payload, prev: str | None) -> str | None:
    """copilot-events.ts:18-52. orca calls a Copilot prompt "blocked"; in pepo blocked means a
    sign-in or trust screen, so it is "waiting" like every other agent's prompt."""
    name = _COPILOT_NAMES.get(_norm(p.get("hook_event_name")))
    kind = _first(p, ("notification_type", "notificationType"))
    if name == "Notification":
        if kind in ("permission_prompt", "elicitation_dialog"):
            p["notification_type"] = kind
            return name
        return None
    if name in ("PreToolUse", "PermissionRequest"):
        if is_ask_tool(p.get("tool_name")):
            p["tool_name"] = ASK
            return "PreToolUse"
        return "PreToolUse"  # Copilot's PermissionRequest fires for calls it then allows itself
    if name == "SessionStart":
        return "PostToolUse"  # sent with the first prompt: work
    if name == "ErrorOccurred":
        return "PostToolUse" if p.get("recoverable") is True else "StopFailure"
    return name


def _devin(p: Payload, prev: str | None) -> str | None:
    """devin-events.ts:19-41."""
    name = p.get("hook_event_name")
    if name == "PostCompaction":
        return "PostToolUse"
    if name == "Stop" and _interrupted(p):
        return "Interrupt"
    if name in ("UserPromptSubmit", "PreToolUse", "PostToolUse", "PermissionRequest", "Stop"):
        return name
    return "SessionEnd" if name == "SessionEnd" else None


def _droid_permission(message: Any) -> bool:
    # droid-tool-fields.ts:11-18 ("confirm" is left out: "task confirmed" is not a prompt)
    low = str(message or "").lower()
    return "permission" in low or "approve" in low or "approval" in low


def _droid_idle(message: Any) -> bool:
    low = str(message or "").lower()  # droid-tool-fields.ts:20-26
    return "waiting for your input" in low or "waiting for input" in low


def _droid(p: Payload, prev: str | None) -> str | None:
    """droid-events.ts:36-61. Droid shows AskUser and high-risk approvals as PreToolUse, and sends
    no Stop when the person interrupts, only an idle notification."""
    name = p.get("hook_event_name")
    tool = p.get("tool_name") or p.get("name")
    if name == "PreToolUse":
        if is_ask_tool(tool):
            p["tool_name"] = ASK
        elif _droid_high_risk(p):
            return "PermissionRequest"
        return name
    if name in ("UserPromptSubmit", "PostToolUse", "Stop"):
        return name
    if name == "Notification":
        if _droid_permission(p.get("message")):
            p["notification_type"] = "permission_prompt"
            return name
        if _droid_idle(p.get("message")):
            return "Interrupt" if p.get("notification_type") == "idle_prompt" else "Stop"
    return None


def _droid_high_risk(p: Payload) -> bool:
    """droid-tool-fields.ts:35-57 (readDroidToolRiskLevel, isDroidHighRiskToolUse)."""
    level = p.get("riskLevel") or p.get("risk_level")
    for key in ("tool_input", "input", "arguments"):
        inner = p.get(key)
        if not level and isinstance(inner, dict):
            level = inner.get("riskLevel") or inner.get("risk_level")
    if isinstance(level, dict):
        level = level.get("value")
    return str(level or "").strip().lower() == "high"


def _kimi(p: Payload, prev: str | None) -> str | None:
    """kimi-events.ts:25-60."""
    name = p.get("hook_event_name")
    if name == "SessionStart":
        return name if p.get("source") == "resume" else None
    if name == "PreToolUse" and is_ask_tool(p.get("tool_name")):
        p["tool_name"] = ASK
    allowed = (
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "PostToolUseFailure",
        "PermissionRequest",
        "Stop",
        "StopFailure",
        "Interrupt",
    )
    return name if name in allowed else None


_ZCODE_IDLE_SOURCES = ("startup", "resume", "clear", "new")


def _zcode(p: Payload, prev: str | None) -> str | None:
    """zcode-events.ts:28-56."""
    name = p.get("hook_event_name")
    if name == "SessionStart":
        return name if p.get("source") in _ZCODE_IDLE_SOURCES else None
    if name == "PreToolUse" and is_ask_tool(p.get("tool_name")):
        p["tool_name"] = ASK
    if name == "Stop" and _interrupted(p):
        return "Interrupt"
    allowed = (
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "PostToolUseFailure",
        "PermissionRequest",
        "Stop",
    )
    return name if name in allowed else None


def _muse(p: Payload, prev: str | None) -> str | None:
    """muse-events.ts:102-146. Muse's PermissionRequest comes before its own review; the prompt
    the person sees is the permission_prompt Notification."""
    name = p.get("hook_event_name")
    if name in ("SubagentStart", "SubagentStop", "PermissionRequest"):
        return None
    if name == "Notification":
        return name if p.get("notification_type") == "permission_prompt" else None
    if name == "PreToolUse" and is_ask_tool(p.get("tool_name")):
        p["tool_name"] = ASK
    if name == "Stop" and _interrupted(p):
        return "Interrupt"
    if name == "SessionStart":
        p.setdefault("source", "startup")
    allowed = (
        "SessionStart",
        "SessionEnd",
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "PostToolUseFailure",
        "Stop",
        "StopFailure",
        "Interrupt",
    )
    return name if name in allowed else None


_GROK_NAMES = {
    "sessionstart": "SessionStart",
    "userpromptsubmit": "UserPromptSubmit",
    "pretooluse": "PreToolUse",
    "posttooluse": "PostToolUse",
    "posttoolusefailure": "PostToolUseFailure",
    "stop": "Stop",
    "stopcancelled": "Interrupt",
    "stopfailure": "StopFailure",
    "sessionend": "SessionEnd",
    "notification": "Notification",
}


def _grok(p: Payload, prev: str | None) -> str | None:
    """grok-events.ts:180-222, without its background task inventory. Grok names events in snake
    case or Pascal case depending on the release; only its own cancel and failure events carry a
    verdict."""
    name = _GROK_NAMES.get(_norm(p.get("hook_event_name")))
    if name == "Notification":
        kind = _norm(_first(p, ("notification_type", "notificationType")))
        if kind == "idleprompt":
            return "Stop"
        if _droid_permission(p.get("message")) and kind != "taskcomplete":
            p["notification_type"] = "permission_prompt"
            return name
        return None
    if name == "PreToolUse" and is_ask_tool(p.get("tool_name")):
        p["tool_name"] = ASK
    if name == "SessionStart":
        p.setdefault("source", "startup")
    return name


RULES: dict[str, Rule] = {
    "claude": _claude_like,
    "fake": _claude_like,
    "openclaude": _claude_like,
    "qoder": _claude_like,
    "qoder-cn": _claude_like,
    "qwen-code": _claude_like,
    "codebuddy": _codebuddy,
    "codex": _codex,
    "fake-codex": _codex,
    "gemini": _gemini,
    "cursor": _cursor,
    "command-code": _command_code,
    "copilot": _copilot,
    "devin": _devin,
    "droid": _droid,
    "kimi": _kimi,
    "zcode": _zcode,
    "muse": _muse,
    "grok": _grok,
}
# Sources whose payload is Claude's own and is applied as it is (every Claude event, also the
# ones only Claude has).
VERBATIM = frozenset({"claude", "fake"})


def canonical(
    source: str,
    payload: Payload,
    prev_state: str | None = None,
    memory: dict[str, Any] | None = None,
) -> Payload | None:
    """`payload` as the Claude event that means the same, or None when it says nothing.
    Unknown sources say nothing: their events are stored, never applied.

    memory (v2.14): what earlier events of the same agent session left behind, for the agents
    whose helpers report on the lead's terminal (pepo.agents.hook_events_r2). A caller that keeps
    none gets a fresh one per event, which only loses that telling apart."""
    if source in VERBATIM:
        return payload
    from .hook_events_r2 import RULES as RULES_WITH_MEMORY

    rule = RULES.get(source)
    rule2 = RULES_WITH_MEMORY.get(source)
    if rule is None and rule2 is None:
        return None
    ev: Payload = dict(payload)
    tool = _first(ev, _TOOL_KEYS)
    if isinstance(tool, str):
        ev["tool_name"] = tool
    inp = _first(ev, _INPUT_KEYS)
    if isinstance(inp, dict):
        ev["tool_input"] = inp
    if rule2 is not None:
        name = rule2(ev, prev_state, memory if memory is not None else {})
    else:
        assert rule is not None
        name = rule(ev, prev_state)
    if not name:
        return None
    ev["hook_event_name"] = name
    for key, keys in (
        ("prompt", _PROMPT_KEYS),
        ("last_assistant_message", _REPLY_KEYS),
        ("session_id", _SESSION_KEYS),
        ("transcript_path", _TRANSCRIPT_KEYS),
    ):
        v = _first(ev, keys)
        if isinstance(v, str):
            ev[key] = v
        else:
            ev.pop(key, None)
    if name != "UserPromptSubmit":
        ev.pop("prompt", None)  # only a new turn names the prompt
    if name not in ("Stop", "StopFailure"):
        ev.pop("last_assistant_message", None)
    return ev
