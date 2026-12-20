"""The rest of orca's status reporters in pepo's one vocabulary (contracts v2.14, docs/10-p5.html
section 4): the six hook targets round 1 left out (antigravity, amp, hermes, dsh, jcode, kiro)
and the two plugin families (OpenCode: opencode, opencode2, mimo-code; Pi: pi, omp, prime-agent).

Like pepo.agents.hook_events, each rule rewrites an agent's own event as the Claude Code event
that means the same, so pepo.contracts.status.claude_hook_state reads every agent. A rule here
also gets `memory`, a dict pepo keeps per agent session: these agents run helpers (subagents,
child conversations, background threads) whose events arrive on the lead's terminal, and telling
them apart needs what was seen before. orca keeps the same facts in its listener state
(tmp/orca/src/shared/agent-hook-listener/listener-state.ts); pepo keeps only what decides the
row's one state, not orca's rosters.

Rules are orca's normalizers, cited on each function
(tmp/orca/src/shared/agent-hook-listener/providers/<agent>/).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

ASK = "AskUserQuestion"
Payload = dict[str, Any]
Memory = dict[str, Any]
# (payload, previous state of the row, per-session memory) -> canonical event name, or None
RuleWithMemory = Callable[[Payload, str | None, Memory], str | None]

MAX_REMEMBERED = 256  # dsh-events.ts:15 MAX_HISTORICAL_CHILD_IDS_PER_PANE; amp listener-limits


def _str(p: Payload, *keys: str) -> str | None:
    for k in keys:
        v = p.get(k)
        if isinstance(v, str) and v:
            return v
    return None


def _remember(memory: Memory, key: str, value: str) -> None:
    """An insertion-ordered set with a cap, the oldest dropped first."""
    seen: dict[str, None] = memory.setdefault(key, {})
    seen.pop(value, None)
    seen[value] = None
    while len(seen) > MAX_REMEMBERED:
        seen.pop(next(iter(seen)))


def _knows(memory: Memory, key: str, value: str | None) -> bool:
    return bool(value) and value in memory.get(key, {})


def _forget(memory: Memory, key: str, value: str | None) -> None:
    if value:
        memory.get(key, {}).pop(value, None)


# ---------------------------------------------------------------------------- amp


def _amp(p: Payload, prev: str | None, memory: Memory) -> str | None:
    """amp-events.ts:12-88. The plugin's events are session.start, agent.start, tool.call,
    tool.result and agent.end, each with the thread it belongs to. A tool post that lands after
    its thread ended is dropped ("fire-and-forget tool posts arriving after thread completion")."""
    name = p.get("hook_event_name")
    thread = _str(p, "threadId", "threadID", "thread_id") or ""
    if name == "session.start":
        memory.pop("amp_done", None)
        return None
    if name == "agent.start":
        _forget(memory, "amp_done", thread)
        message = _str(p, "prompt", "user_prompt", "userPrompt", "message")
        if message:
            p["prompt"] = message
        return "UserPromptSubmit"
    if name in ("tool.call", "tool.result"):
        if _knows(memory, "amp_done", thread):
            return None
        tool = _str(p, "tool", "toolName", "name")
        if tool:
            p["tool_name"] = tool
        if isinstance(p.get("input"), dict):
            p["tool_input"] = p["input"]
        if name == "tool.call":
            return "PreToolUse"
        return "PostToolUseFailure" if p.get("status") == "error" else "PostToolUse"
    if name == "agent.end":
        if thread:
            _remember(memory, "amp_done", thread)
        message = _str(p, "message")
        if message:
            p["last_assistant_message"] = message
        p.pop("prompt", None)
        return "Interrupt" if p.get("status") == "cancelled" else "Stop"
    return None


# ---------------------------------------------------------------------------- jcode


def _jcode(p: Payload, prev: str | None, memory: Memory) -> str | None:
    """jcode-events.ts:17-78 and jcode-tool-fields.ts. jcode names its events in snake case and
    hands the tool's arguments over as a JSON string. Only its request_permission tool waits on a
    person; a failed turn says so in status and error."""
    name = p.get("hook_event_name")
    if name == "session_start":
        return None  # "Idle open/attach/resume must not assert working before input"
    raw = p.get("tool_input")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {"input": raw}
        p["tool_input"] = parsed if isinstance(parsed, dict) else {"input": parsed}
    if name == "turn_start":
        return "UserPromptSubmit"
    if name == "pre_tool":
        return "PermissionRequest" if p.get("tool_name") == "request_permission" else "PreToolUse"
    if name == "post_tool":
        if p.get("status") == "error":
            return "PostToolUseFailure"
        return "PostToolUse"
    if name == "turn_end":
        text = _str(p, "last_assistant_text", "last_assistant_message")
        if p.get("status") == "error":
            p["last_assistant_message"] = _str(p, "error") or text or ""
            memory["jcode_failed"] = True
            return "StopFailure"
        memory.pop("jcode_failed", None)
        if text:
            p["last_assistant_message"] = text
        return "Stop"
    if name == "session_end":
        # "session_end has no status, so it must keep an errored turn_end's verdict"
        return None if prev == "done" else "SessionEnd"
    return None


# ---------------------------------------------------------------------------- kiro

# kiro-tool-fields.ts:6-17: V2's camelCase names; V3 already sends Claude's
_KIRO = {
    "agentSpawn": "SessionStart",
    "userPromptSubmit": "UserPromptSubmit",
    "preToolUse": "PreToolUse",
    "postToolUse": "PostToolUse",
    "stop": "Stop",
    "UserPromptSubmit": "UserPromptSubmit",
    "PreToolUse": "PreToolUse",
    "PostToolUse": "PostToolUse",
    "Stop": "Stop",
    "SessionEnd": "SessionEnd",
}


def _kiro(p: Payload, prev: str | None, memory: Memory) -> str | None:
    """kiro-events.ts:10-59. Kiro has no permission or notification event, so a pause for an
    approval stays "working". V3 fires SessionStart just before the first prompt; calling that
    idle would flash the row mid-turn, so it says nothing."""
    name = _KIRO.get(str(p.get("hook_event_name")))
    if name is None:
        return None
    if name == "SessionStart":
        p["source"] = "startup"
    if name == "Stop":
        reply = _str(p, "assistant_response")
        if reply:
            p["last_assistant_message"] = reply
    return name


# ---------------------------------------------------------------------------- hermes

_HERMES_LIFECYCLE = frozenset(
    {
        "on_session_start",
        "on_session_end",
        "on_session_finalize",
        "on_session_reset",
        "pre_llm_call",
        "post_llm_call",
    }
)


def _hermes_child(p: Payload, memory: Memory) -> bool:
    """hermes-events.ts:42-52: a delegate_task child runs as platform "subagent"; a hook that
    names no platform is matched by its session id."""
    platform = p.get("platform")
    if isinstance(platform, str) and platform:
        return platform == "subagent"
    return _knows(memory, "hermes_children", _str(p, "session_id"))


def _hermes(p: Payload, prev: str | None, memory: Memory) -> str | None:
    """hermes-events.ts:11-134. A "smart" approval is decided by Hermes's own reviewer and says
    nothing; a child's turn never starts or ends the lead's; tool hooks after the turn ended
    (Hermes's memory and skill review) do not reopen it."""
    name = p.get("hook_event_name")
    if p.get("surface") == "smart":
        return None
    session = _str(p, "session_id")
    if name in _HERMES_LIFECYCLE and _hermes_child(p, memory):
        if session:
            _remember(memory, "hermes_children", session)
        return None
    if name == "pre_llm_call":
        _forget(memory, "hermes_children", session)
        memory["hermes_ended"] = False
        return "UserPromptSubmit"
    if name in ("post_llm_call", "on_session_end"):
        memory["hermes_ended"] = True
    if name in ("pre_tool_call", "post_tool_call"):
        if memory.get("hermes_ended"):
            return None
        tool = _str(p, "tool_name", "name")
        if tool:
            p["tool_name"] = tool
        return "PreToolUse" if name == "pre_tool_call" else "PostToolUse"
    if name == "pre_approval_request":
        p["tool_name"] = _str(p, "tool_name") or "approval"
        if not isinstance(p.get("tool_input"), dict):
            p["tool_input"] = {
                "command": p.get("command") or "",
                "description": p.get("description") or "",
            }
        return "PermissionRequest"
    if name == "post_approval_response":
        return "PostToolUse"
    if name == "post_llm_call":
        reply = _str(p, "last_assistant_message", "assistant_response", "response_text")
        if reply:
            p["last_assistant_message"] = reply
        return "Stop"
    if name == "on_session_start":
        p["source"] = "startup"
        return "SessionStart"
    if name == "on_session_reset":
        p["source"] = "clear"
        return "SessionStart"
    if name in ("on_session_end", "on_session_finalize"):
        return None if prev == "done" else "SessionEnd"
    return None


# ---------------------------------------------------------------------------- dsh


def _dsh(p: Payload, prev: str | None, memory: Memory) -> str | None:
    """dsh-events.ts:137-264. DSH's bridge sends Claude's events but no Notification or
    PermissionRequest. Subagents report on the lead's terminal with their own session id: a child
    is named by SubagentStart (agent_id), or announces itself with SessionStart or
    UserPromptSubmit while the lead's turn is open."""
    name = p.get("hook_event_name")
    session = _str(p, "session_id")
    if name == "SubagentStart":
        child = _str(p, "agent_id", "session_id")
        if child:
            _remember(memory, "dsh_children", child)
        return None
    if name == "SubagentStop":
        _forget(memory, "dsh_running", _str(p, "agent_id", "session_id"))
        return None
    if session and _knows(memory, "dsh_children", session):
        return None
    lead = memory.get("dsh_lead")
    if (
        name in ("SessionStart", "UserPromptSubmit")
        and session
        and lead
        and lead != session
        and prev in ("working", "waiting")
    ):
        _remember(memory, "dsh_children", session)  # announced inside the lead's open turn
        return None
    if name not in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"):
        return None
    if session:
        if name == "SessionStart" and lead != session:
            memory.pop("dsh_children", None)  # a replacement, not a compact of the same lead
        memory["dsh_lead"] = session
    if name == "SessionStart":
        p["source"] = "startup"
    if name == "PreToolUse":
        from .hook_events import is_ask_tool

        if is_ask_tool(p.get("tool_name")):
            p["tool_name"] = ASK
    return str(name)


# ---------------------------------------------------------------------------- antigravity

TUI_CONVERSATION = "TuiConversationChanged"  # antigravity-event-rules.ts:6
_AGY_SUBAGENT_TOOLS = frozenset(  # antigravity-event-rules.ts:95-106
    {
        "invoke_subagent",
        "send_message",
        "manage_subagents",
        "swarm",
        "swarm_wait",
        "post_message",
        "read_board",
        "run_workflow",
    }
)


def _agy_tool(p: Payload) -> tuple[str | None, Any]:
    """antigravity-tool-fields.ts:16-29 (readAntigravityToolCall)."""
    call = p.get("toolCall")
    if not isinstance(call, dict):
        return None, None
    return _str(call, "name", "toolName", "tool_name"), call.get("args")


def _agy_child(p: Payload, conversation: str | None, memory: Memory) -> bool:
    """antigravity-event-rules.ts:26-60 (isAntigravityChildConversationHook), without the
    transcript origin orca reads from disk."""
    parent = _str(p, "parentConversationId", "parent_conversation_id")
    if parent and parent != conversation:
        return True
    root = _str(p, "rootConversationId", "root_conversation_id")
    if root and conversation and root != conversation:
        return True
    if _knows(memory, "agy_open", conversation):
        return True
    known = memory.get("agy_root")
    if known and conversation and conversation == known:
        return False
    return bool(
        known and conversation and conversation != known and not _str(p, "lastUserInput")
    ) and bool(memory.get("agy_has_helpers"))


def _antigravity(p: Payload, prev: str | None, memory: Memory) -> str | None:
    """antigravity-events.ts:71-322. agy's hooks are PreInvocation, PostInvocation, Stop,
    PreToolUse and PostToolUse. A Stop with fullyIdle false is between tools, not the end; a Stop
    after swarm_wait is the coordinator parking for its swarm. Child conversations report on the
    same terminal and never move the row. The idle "conversation changed" report (/resume, /clear)
    names the conversation the terminal now shows."""
    name = p.get("hook_event_name")
    conversation = _str(p, "conversationId", "conversation_id")
    if conversation:
        p["session_id"] = conversation
    transcript = _str(p, "transcriptPath", "transcript_path")
    if name == TUI_CONVERSATION:
        if _str(p, "agent_state", "agentState") != "idle" or not conversation:
            return None
        if memory.get("agy_root") == conversation:
            return None
        for key in ("agy_open", "agy_parked", "agy_done_transcript", "agy_has_helpers"):
            memory.pop(key, None)
        memory["agy_root"] = conversation
        p["source"] = "resume"
        return "SessionStart"
    if name not in ("PreInvocation", "PostInvocation", "Stop", "PreToolUse", "PostToolUse"):
        return None
    tool, tool_input = _agy_tool(p)
    still_busy = p.get("fullyIdle") is False or p.get("fully_idle") is False
    reason = (_str(p, "terminationReason", "termination_reason") or "").lower()
    if _agy_child(p, conversation, memory):
        if conversation:
            if name == "Stop" and not still_busy:
                _forget(memory, "agy_open", conversation)
            else:
                _remember(memory, "agy_open", conversation)
        return None
    if conversation and memory.get("agy_root") != conversation:
        memory["agy_root"] = conversation
        memory.pop("agy_open", None)
        memory.pop("agy_parked", None)
    if name == "PreInvocation":
        memory.pop("agy_done_transcript", None)
        memory.pop("agy_parked", None)
    elif transcript and name != "Stop" and memory.get("agy_done_transcript") == transcript:
        return None  # "Ignore bookkeeping PostToolUse after Stop so finished rows do not resurrect"
    if tool in _AGY_SUBAGENT_TOOLS and name in ("PreToolUse", "PostToolUse"):
        memory["agy_has_helpers"] = True
    if tool == "swarm_wait":
        if name == "PreToolUse" or (name == "PostToolUse" and not _str(p, "error")):
            memory["agy_parked"] = True
        elif name == "PostToolUse":
            memory.pop("agy_parked", None)
    if tool:
        p["tool_name"] = tool
    if isinstance(tool_input, dict):
        p["tool_input"] = tool_input
    if name == "PreInvocation":
        prompt = _str(p, "lastUserInput", "prompt")
        if prompt:
            p["prompt"] = prompt
        return "UserPromptSubmit"
    if name == "PostInvocation":
        return "PostToolUse"
    if name == "PreToolUse":
        if tool == "ask_question":
            p["tool_name"] = ASK
            return "PreToolUse"
        return "PermissionRequest" if tool == "ask_permission" else "PreToolUse"
    if name == "PostToolUse":
        return "PostToolUse"
    # Stop
    failed, canceled = reason == "error", reason == "user_canceled"
    parked = bool(memory.get("agy_parked")) and not failed and not canceled
    if still_busy or parked:
        return "PostToolUse"  # the run goes on: helpers, a backgrounded command, or the swarm
    for key in ("agy_open", "agy_parked", "agy_has_helpers"):
        memory.pop(key, None)
    if transcript:
        memory["agy_done_transcript"] = transcript
    if failed:
        p["last_assistant_message"] = _str(p, "error", "last_assistant_message") or ""
        return "StopFailure"
    return "Interrupt" if canceled else "Stop"


# ---------------------------------------------------------------------------- OpenCode family


def _opencode_family(agent: str) -> RuleWithMemory:
    """opencode-family-events.ts:16-87. The in-agent plugin (pepo.agents.plugin_assets) posts
    SessionStart, SessionBusy, SessionIdle, MessagePart, PermissionRequest and AskUserQuestion.
    For OpenCode and OpenCode 2 the root session's own state rides along (root_state,
    root_turn_error_name): an aborted turn is a stop by the person, any other error a failure."""
    reads_root = agent in ("opencode", "opencode2")

    def rule(p: Payload, prev: str | None, memory: Memory) -> str | None:
        name = p.get("hook_event_name")
        session = _str(p, "sessionID", "session_id")
        if session:
            p["session_id"] = session
        if name == "SessionStart":
            if not reads_root:
                return None  # MiMo's plugin posts none (mimo/hook-service.ts: emitSessionStart off)
            p["source"] = "startup"
            return "SessionStart"
        if name == "SessionBusy":
            return "PostToolUse"
        if name == "MessagePart":
            text = _str(p, "text")
            if p.get("role") == "user":
                if text:
                    p["prompt"] = text
                return "UserPromptSubmit"
            if text:
                memory["oc_reply"] = text[:4000]
            return "PostToolUse"
        if name == "PermissionRequest":
            tool = _str(p, "permission") or "permission"
            p["tool_name"] = tool
            meta = p.get("metadata")
            target = (
                _str(meta, "command", "filepath", "file_path", "path", "url")
                if isinstance(meta, dict)
                else None
            )
            patterns = [x for x in p.get("patterns") or [] if isinstance(x, str) and x]
            p["tool_input"] = {"command": target or ", ".join(patterns)}
            return "PermissionRequest"
        if name == "AskUserQuestion":
            p["tool_name"] = ASK
            if not isinstance(p.get("tool_input"), dict):
                p["tool_input"] = {
                    k: v for k, v in p.items() if k in ("questions", "question", "options")
                }
            return "PreToolUse"
        if name == "SessionIdle":
            reply = memory.pop("oc_reply", None)
            if reply:
                p["last_assistant_message"] = reply
            error = p.get("root_turn_error_name")
            if reads_root and p.get("root_state") == "done" and isinstance(error, str) and error:
                return "Interrupt" if error == "MessageAbortedError" else "StopFailure"
            return "Stop"
        return None

    return rule


# ---------------------------------------------------------------------------- Pi family

_OMP_RELEASE = frozenset(  # pi-family-events.ts:118-123 OMP_APPROVAL_RELEASE_EVENTS
    {"tool_approval_resolved", "plan_review_resolved", "before_agent_start", "agent_start"}
)
_PI_WORKING = frozenset(
    {
        "compaction_start",
        "before_agent_start",
        "agent_start",
        "tool_call",
        "tool_execution_start",
        "tool_execution_end",
        "message_end",
    }
)


def _pi_family(agent: str) -> RuleWithMemory:
    """pi-family-events.ts:20-161. The in-agent extension (pepo.agents.plugin_assets) posts Pi's
    own event names. A session opening is idle and says nothing. OMP posts an approval only once
    its policy chose to ask a person, and its tool_execution_start may come before the answer, so
    while an approval is open only its resolution or a new turn moves the row."""

    def rule(p: Payload, prev: str | None, memory: Memory) -> str | None:
        from .hook_events import is_ask_tool

        name = str(p.get("hook_event_name") or "")
        session_file = _str(p, "session_file")
        if session_file:
            p["transcript_path"] = session_file  # what `pi --session <file>` resumes by
        if name == "agent_start" and p.get("subagent_started") is True:
            name = "agent_start:subagent"  # pi-subagent-start-event.ts: a child's start
        if agent != "omp" and name == "session_start":
            if agent != "pi" or p.get("ui_prompt_active") is not True:
                return None
        if name in ("model_select", "subagents_update", "agent_start:subagent"):
            return None  # they restate the model or the helpers of a row; pepo's row has neither
        tool = _str(p, "tool_name")
        asks = name in ("tool_call", "tool_execution_start") and (
            (agent == "pi" and is_ask_tool(tool)) or (agent == "omp" and tool == "ask")
        )
        if agent == "omp":
            if name in ("tool_approval_requested", "plan_review_requested"):
                memory["omp_open"] = "plan" if name == "plan_review_requested" else "approval"
                p["tool_name"] = tool or ("ExitPlanMode" if memory["omp_open"] == "plan" else "")
                reason = _str(p, "reason", "plan")
                if reason and not isinstance(p.get("tool_input"), dict):
                    p["tool_input"] = {"command": reason[:2000]}
                return "PermissionRequest"
            if name in ("tool_approval_resolved", "plan_review_resolved"):
                memory.pop("omp_open", None)
                return "Stop" if p.get("is_idle") is True else "PostToolUse"
            if memory.get("omp_open") == "approval" and name not in _OMP_RELEASE and not asks:
                if name in _PI_WORKING:
                    return None  # holdsOmpApproval
            if (
                memory.get("omp_open") == "plan"
                and name == "agent_end"
                and p.get("session_boundary") is not True
            ):
                return None  # holdsOmpPlanReview: an earlier child's end under the open plan
            if name in _OMP_RELEASE:
                memory.pop("omp_open", None)
        if agent == "pi":
            if name == "ui_prompt_start" or p.get("ui_prompt_active") is True:
                p["notification_type"] = "elicitation_dialog"
                return "Notification"
            if name == "ui_prompt_end":
                return "Stop" if p.get("is_idle") is True else "PostToolUse"
        if asks:
            p["tool_name"] = ASK
            return "PreToolUse"
        if name == "before_agent_start":
            return "UserPromptSubmit"
        if name in ("tool_call", "tool_execution_start"):
            return "PreToolUse"
        if name == "message_end":
            if p.get("role") == "assistant" and _str(p, "text"):
                memory["pi_reply"] = str(p["text"])[:4000]
            return "PostToolUse"
        if name in _PI_WORKING:
            return "PostToolUse"
        if name == "agent_end":
            reply = memory.pop("pi_reply", None)
            if reply and not _str(p, "last_assistant_message"):
                p["last_assistant_message"] = reply
            if p.get("session_boundary") is True:
                p["source"] = "new"  # the run's session was replaced: idle, not a finished turn
                return "SessionStart"
            return "Interrupt" if p.get("interrupted") is True else "Stop"
        return None

    return rule


RULES: dict[str, RuleWithMemory] = {
    "amp": _amp,
    "jcode": _jcode,
    "kiro": _kiro,
    "hermes": _hermes,
    "dsh": _dsh,
    "antigravity": _antigravity,
    "opencode": _opencode_family("opencode"),
    "opencode2": _opencode_family("opencode2"),
    "mimo-code": _opencode_family("mimo-code"),
    "pi": _pi_family("pi"),
    "omp": _pi_family("omp"),
    "prime-agent": _pi_family("prime-agent"),
}
