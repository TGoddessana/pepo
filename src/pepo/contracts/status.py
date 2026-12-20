"""State tables shared by daemon, CLI and TUI. Names follow orca exactly; only the presentation
(glyph, color token, word) is pepo's own (docs/05-tui-design.html, status table).

Ported from stablyai/orca @ 19f0a42 (MIT, see THIRD_PARTY_NOTICES.md):
- agent states:      tmp/orca/src/shared/agent-status/contracts/agent-status-types.ts:31
- list status/rank:  tmp/orca/src/shared/agent-status/presentation/agent-list-status.ts:2-36
- phases/transitions tmp/orca/src/shared/agent-status/lifecycle/agent-transitions.ts:12,145-212
- turn outcomes:     tmp/orca/src/shared/agent-status/lifecycle/agent-turn-outcome.ts:4-18
- hook -> state:     tmp/orca/src/shared/agent-hook-listener/providers/compatible-lifecycle-events.ts:16-49
- item statuses:     tmp/orca/src/shared/bots/bot-items.ts:8-32,216-227
- item groups:       tmp/orca/src/shared/bots/bot-item-groups.ts:40-57,89-101
- item rules:        tmp/orca/src/main/bots/bot-items-edits.ts:111-117,225-260, bot-items-owner.ts:137-145
- task/dispatch/msg: tmp/orca/src/main/runtime/orchestration/db/schema/create-core-tables-sql.ts:33-38,158-161
                     tmp/orca/src/main/runtime/orchestration/db/schema/create-graph-tables-sql.ts:163-167
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

# ---------------------------------------------------------------------------------------------
# Agents (terminal agents driven by hooks, and structured chat sessions)
# ---------------------------------------------------------------------------------------------


class AgentState(StrEnum):
    """A hook row's state (agent-status-types.ts:31)."""

    WORKING = "working"
    BLOCKED = "blocked"  # needs login or similar
    WAITING = "waiting"  # waiting on the user: permission prompt, question tool
    DONE = "done"


class AgentListStatus(StrEnum):
    """A row's status in the Agents list / sidebar (agent-list-status.ts:2-15)."""

    WORKING = "working"
    MONITORING = "monitoring"
    BLOCKED = "blocked"
    WAITING = "waiting"
    INTERRUPTED = "interrupted"
    FAILED = "failed"
    DONE = "done"
    IDLE = "idle"
    UNVERIFIABLE = "unverifiable"
    UNCONFIRMED = "unconfirmed"
    PERMISSION = "permission"


# Attention order, lower first (agent-list-status.ts:18-31).
AGENT_LIST_STATUS_RANK: dict[AgentListStatus, int] = {
    AgentListStatus.WAITING: 0,
    AgentListStatus.BLOCKED: 1,
    AgentListStatus.PERMISSION: 2,
    AgentListStatus.FAILED: 3,
    AgentListStatus.UNCONFIRMED: 4,
    AgentListStatus.WORKING: 5,
    AgentListStatus.MONITORING: 6,
    AgentListStatus.INTERRUPTED: 7,
    AgentListStatus.UNVERIFIABLE: 8,
    AgentListStatus.DONE: 9,
    AgentListStatus.IDLE: 10,
}


def agent_list_status_needs_you(status: AgentListStatus) -> bool:
    """agent-list-status.ts:34-36."""
    return status in (AgentListStatus.WAITING, AgentListStatus.BLOCKED, AgentListStatus.PERMISSION)


class AgentPhase(StrEnum):
    """agent-transitions.ts:145."""

    NEEDS_YOU = "needs-you"
    DONE = "done"
    WORKING = "working"
    REST = "rest"


class AgentTransition(StrEnum):
    """agent-transitions.ts:148. Only these are news (notifications)."""

    PROMPT_SUBMITTED = "prompt-submitted"
    TURN_FINISHED = "turn-finished"
    ERRORED = "errored"
    NEEDS_INPUT = "needs-input"


# Wait out brief done->working milestones before announcing a finish (agent-transitions.ts:13).
AGENT_DONE_QUIET_MS = 1_500


def hook_state_phase(state: AgentState, ended_on_purpose: bool = False) -> AgentPhase:
    """agent-transitions.ts:151-161. A turn the user stopped is not news, so it rests."""
    if state in (AgentState.BLOCKED, AgentState.WAITING):
        return AgentPhase.NEEDS_YOU
    if state == AgentState.WORKING:
        return AgentPhase.WORKING
    return AgentPhase.REST if ended_on_purpose else AgentPhase.DONE


def next_agent_phase(previous: AgentPhase, observed: AgentPhase) -> AgentPhase:
    """agent-transitions.ts:178-180. Done only follows a turn."""
    if observed == AgentPhase.DONE and previous == AgentPhase.REST:
        return AgentPhase.REST
    return observed


def agent_phase_transition(frm: AgentPhase, to: AgentPhase) -> AgentTransition | None:
    """agent-transitions.ts:183-197."""
    if frm == to:
        return None
    if to == AgentPhase.NEEDS_YOU:
        return AgentTransition.NEEDS_INPUT
    if to == AgentPhase.DONE:
        return AgentTransition.TURN_FINISHED
    if to == AgentPhase.WORKING:
        return None if frm == AgentPhase.NEEDS_YOU else AgentTransition.PROMPT_SUBMITTED
    return None


def hook_row_transition(
    frm: AgentPhase, to: AgentPhase, *, failed: bool = False, session_boundary: bool = False
) -> AgentTransition | None:
    """agent-transitions.ts:200-212. Session boundaries settle without news."""
    if to == AgentPhase.DONE and session_boundary:
        return None
    t = agent_phase_transition(frm, to)
    if t == AgentTransition.TURN_FINISHED and failed:
        return AgentTransition.ERRORED
    return t


# Claude-compatible hook events -> state (compatible-lifecycle-events.ts:16-49).
CLAUDE_HOOK_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "PermissionRequest",
    "Notification",
    "Stop",
    "StopFailure",
    "SessionEnd",
    "PostCompact",
    # Seen in Claude Code 2.1.341 (P0 S4): Esc stop or a permission "No". No Stop follows.
    # payload: {"source": "user", "reason": "stop" | "permission_denied", "via": "terminal"}
    "Interrupt",
)

ASK_USER_QUESTION_TOOLS = frozenset({"AskUserQuestion"})


def claude_hook_state(event_name: str, payload: dict[str, Any]) -> AgentState | None:
    """Map one Claude Code hook event to an agent state, or None when it says nothing."""
    match event_name:
        case "SessionStart":
            src = str(payload.get("source"))
            return AgentState.DONE if src in ("startup", "resume", "clear", "new") else None
        case "UserPromptSubmit" | "PostToolUse" | "PostToolUseFailure":
            return AgentState.WORKING
        case "PreToolUse":
            tool = payload.get("tool_name")
            return AgentState.WAITING if tool in ASK_USER_QUESTION_TOOLS else AgentState.WORKING
        case "PermissionRequest":
            return AgentState.WAITING
        case "Stop" | "StopFailure" | "SessionEnd" | "Interrupt":
            return AgentState.DONE
        case "PostCompact":
            return AgentState.DONE if payload.get("trigger") == "manual" else None
        case "Notification":
            kind = payload.get("notification_type")
            if kind in ("permission_prompt", "elicitation_dialog"):
                return AgentState.WAITING
            return AgentState.DONE if kind == "idle_prompt" else None
    return None


def claude_hook_ended_on_purpose(event_name: str, payload: dict[str, Any]) -> bool:
    """A turn the user stopped is not news (agent-transitions.ts:150): Interrupt rests, no alert."""
    return event_name == "Interrupt"


def claude_hook_failed(event_name: str, payload: dict[str, Any]) -> bool:
    return event_name == "StopFailure"


def permission_request_kind(tool_name: str | None) -> str:
    """AskUserQuestion also raises PermissionRequest (P0 S4): show it as a question, not a permission."""
    return "question" if tool_name in ASK_USER_QUESTION_TOOLS else "permission"


class TurnOutcome(StrEnum):
    """agent-turn-outcome.ts:4-18. interruption/unconfirmed are derived, never journaled."""

    SUCCESS = "success"
    FAILURE = "failure"
    CANCELLATION = "cancellation"
    SUPERSEDED = "superseded"
    INTERRUPTION = "interruption"
    UNCONFIRMED = "unconfirmed"


class ChatTurnStatus(StrEnum):
    """A structured chat session's turn state (docs/02-bots.html section 9, bot chat diagram)."""

    IDLE = "idle"
    WORKING = "working"
    WAITING = "waiting"  # permission request or question tool open
    BLOCKED = "blocked"
    DONE = "done"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


# ---------------------------------------------------------------------------------------------
# Bot items
# ---------------------------------------------------------------------------------------------


class ItemStatus(StrEnum):
    PLANNED = "planned"
    WORKING = "working"
    WAITING = "waiting"
    NEEDS_YOU = "needs_you"
    DONE = "done"
    CANCELED = "canceled"


ITEM_OPEN_STATUSES = frozenset(
    {ItemStatus.PLANNED, ItemStatus.WORKING, ItemStatus.WAITING, ItemStatus.NEEDS_YOU}
)


def is_open_item_status(s: ItemStatus) -> bool:
    return s in ITEM_OPEN_STATUSES


# Allowed status changes. orca has no full transition table: an open item may move to any status,
# except that Needs you never hides behind Waiting (tmp/orca/src/main/bots/bot-items-edits.ts:111-117),
# and closed items refuse writes ('item_closed'). Other rules live with the writes:
# waiting needs a note, canceled needs a reason, done with open work needs force
# (bot-items-edits.ts:225-260), and an owner answer moves needs_you -> working
# (bot-items-owner.ts:137-145).
_ALL_ITEM = frozenset(ItemStatus)
ITEM_TRANSITIONS: dict[ItemStatus, frozenset[ItemStatus]] = {
    ItemStatus.PLANNED: _ALL_ITEM,
    ItemStatus.WORKING: _ALL_ITEM,
    ItemStatus.WAITING: _ALL_ITEM,
    ItemStatus.NEEDS_YOU: _ALL_ITEM - {ItemStatus.WAITING},
    # orca: tmp/orca/src/main/bots/bot-items-tables.ts:342-353 (reopen with planned / in-progress)
    ItemStatus.DONE: frozenset({ItemStatus.PLANNED, ItemStatus.WORKING}),
    ItemStatus.CANCELED: frozenset({ItemStatus.PLANNED, ItemStatus.WORKING}),
}
ITEM_REOPEN_STATUSES = frozenset({ItemStatus.PLANNED, ItemStatus.WORKING})


def item_transition_allowed(frm: ItemStatus, to: ItemStatus) -> bool:
    """Open items: any status except needs_you -> waiting. Closed items: only a reopen to planned
    or working; other writes to a closed item are refused by the caller (item_closed)."""
    if not is_open_item_status(frm):
        return to in ITEM_REOPEN_STATUSES
    return frm == to or to in ITEM_TRANSITIONS[frm]


class ItemErrorCode(StrEnum):
    """bot-items.ts:36-47."""

    NOT_FOUND = "not_found"
    ITEM_CLOSED = "item_closed"
    NOT_OWNER = "not_owner"
    ITEM_CHANGED = "item_changed"
    ITEM_HAS_OPEN_WORK = "item_has_open_work"
    INVALID_ARGUMENT = "invalid_argument"
    BAD_TRANSITION = "bad_transition"  # pepo: a status change the table above refuses


class ItemEventKind(StrEnum):
    """bot-items.ts:216-227."""

    MADE = "made"
    EDITED = "edited"
    STATUS = "status"
    COMMENTED = "commented"
    LINKED = "linked"
    REASSIGNED = "reassigned"
    SNOOZED = "snoozed"
    UNSNOOZED = "unsnoozed"
    WAIT_ENDED = "wait_ended"


class ItemLinkKind(StrEnum):
    DISPATCH = "dispatch"
    PR = "pr"
    URL = "url"
    FILE = "file"
    AUTOMATION = "automation"


class ItemWorkerState(StrEnum):
    """bot-items.ts:86-92."""

    WORKING = "working"
    COMPLETED = "completed"
    FAILED = "failed"
    STOPPED = "stopped"
    UNKNOWN = "unknown"
    MISSING = "missing"


class ItemGroup(StrEnum):
    """bot-item-groups.ts:40-48. Order is display order."""

    NEEDS_YOU = "needs_you"
    WORKING = "working"
    WAITING = "waiting"
    PLANNED = "planned"
    SNOOZED = "snoozed"
    STALE = "stale"
    CLOSED = "closed"


ITEM_GROUPS_FOLDED_BY_DEFAULT = frozenset(
    {ItemGroup.PLANNED, ItemGroup.SNOOZED, ItemGroup.STALE, ItemGroup.CLOSED}
)
ITEM_GROUP_ROWS = 5  # rows a group shows before "Show N more" (bot-item-groups.ts:16)
ITEM_DEFAULT_STALE_DAYS = 5  # bot-items.ts:365
DAY_MS = 24 * 60 * 60_000

ITEM_LIMITS = {  # bot-items.ts:64-77
    "title": 200,
    "description": 20_000,
    "done_means": 2_000,
    "text": 8_000,
    "wait": 200,
    "links": 1_000,
    "list_page": 50,
}

ASK_LIMITS = {"questions": 5, "options": 8}  # docs/02 section 3 (bot-item-ask.ts:52)


# ---------------------------------------------------------------------------------------------
# Bot groups
# ---------------------------------------------------------------------------------------------


class GroupReplyMode(StrEnum):
    """bot-group-record-schema.ts:19-25: who answers a message with no leading @mention."""

    BOT = "bot"  # the default responder bot
    ALL = "all"
    MENTIONS = "mentions"  # nobody


GROUP_HISTORY_MAX_MESSAGES = 40  # unseen messages handed to a member (bot-group.ts:196)
GROUP_HISTORY_MAX_CHARS = 24_000


# ---------------------------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------------------------


class TaskStatus(StrEnum):
    PENDING = "pending"
    READY = "ready"
    DISPATCHED = "dispatched"
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"


class DispatchStatus(StrEnum):
    PENDING = "pending"
    DISPATCHED = "dispatched"
    COMPLETED = "completed"
    FAILED = "failed"
    CIRCUIT_BROKEN = "circuit_broken"


CIRCUIT_BREAKER_FAILURES = 3  # docs/04 section 9


class WorkerState(StrEnum):
    """worker_dispatches.state (create-core-tables-sql.ts:158-161)."""

    STARTING = "starting"
    READY = "ready"
    START_UNKNOWN = "start_unknown"
    FAILED = "failed"
    SUCCEEDED = "succeeded"
    STOPPING = "stopping"
    STOP_UNKNOWN = "stop_unknown"
    STOPPED = "stopped"
    ABANDONED = "abandoned"


class Liveness(StrEnum):
    """v2.8. Whether a worker's agent still runs (orca: tmp/orca/src/shared/orchestration/fleet/
    orchestration-fleet-projection.ts, FleetLiveness.verdict). unverifiable never authorizes a
    retry or a stop on its own."""

    LIVE = "live"
    EXITED = "exited"
    UNVERIFIABLE = "unverifiable"


class TerminalState(StrEnum):
    """v2.8. Accounting for a worker's terminal or chat process, apart from its Task
    (orca: tmp/orca/src/cli/specs/orchestration-worker-specs.ts:186)."""

    ACTIVE = "active"  # its Dispatch runs
    RECLAIMABLE = "reclaimable"  # settled and still open: closes at auto_close_at, or release it
    RETAINED = "retained"  # kept open, borrowed, or unsupervised: pepo does not close it
    RELEASE_PENDING = "release_pending"
    RELEASE_UNKNOWN = "release_unknown"
    RELEASED = "released"


class MessageType(StrEnum):
    STATUS = "status"
    DISPATCH = "dispatch"
    WORKER_DONE = "worker_done"
    MERGE_READY = "merge_ready"
    ESCALATION = "escalation"
    HANDOFF = "handoff"
    DECISION_GATE = "decision_gate"
    QUESTION = "question"
    HEARTBEAT = "heartbeat"


class MessagePriority(StrEnum):
    NORMAL = "normal"
    HIGH = "high"
    URGENT = "urgent"


class BotWorkCloseReason(StrEnum):
    """docs/02 section 9, bot_work diagram."""

    STOPPED = "stopped"
    TASK_GONE = "task_gone"
    WORKSPACE_GONE = "workspace_gone"
    THREAD_GONE = "thread_gone"
    OWNER_RESET = "owner_reset"
    SUPERSEDED = "superseded"
    BOT_GONE = "bot_gone"
    START_FAILED = "start_failed"


# ---------------------------------------------------------------------------------------------
# Presentation: one glyph + one color token + one word per state (docs/05 status table).
# color is a theme variable name (see pepo/tui/theme.py); word is an i18n key (tui/i18n/en.json).
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Look:
    glyph: str
    color: str
    word: str  # i18n key


LOOK_WORKING = Look("●", "status-working", "status.working")
LOOK_PERMISSION = Look("!", "status-needs", "status.needs_permission")
LOOK_QUESTION = Look("?", "status-needs", "status.needs_you")
LOOK_WAITING = Look("~", "status-waiting", "status.waiting")
LOOK_DONE = Look("✓", "status-done", "status.done")
LOOK_FAILED = Look("✗", "status-failed", "status.failed")
LOOK_IDLE = Look("○", "status-idle", "status.idle")

AGENT_LOOKS: dict[AgentListStatus, Look] = {
    AgentListStatus.WORKING: LOOK_WORKING,
    AgentListStatus.MONITORING: LOOK_WORKING,
    AgentListStatus.BLOCKED: Look("!", "status-needs", "status.blocked"),
    AgentListStatus.WAITING: LOOK_QUESTION,
    AgentListStatus.PERMISSION: LOOK_PERMISSION,
    AgentListStatus.INTERRUPTED: Look("○", "status-idle", "status.interrupted"),
    AgentListStatus.FAILED: LOOK_FAILED,
    AgentListStatus.DONE: LOOK_DONE,
    AgentListStatus.IDLE: LOOK_IDLE,
    AgentListStatus.UNVERIFIABLE: Look("·", "status-idle", "status.unverifiable"),
    AgentListStatus.UNCONFIRMED: Look("·", "status-idle", "status.unconfirmed"),
}

ITEM_LOOKS: dict[ItemStatus, Look] = {
    ItemStatus.PLANNED: Look("○", "status-idle", "items.status.planned"),
    ItemStatus.WORKING: Look("●", "status-working", "items.status.working"),
    ItemStatus.WAITING: Look("~", "status-waiting", "items.status.waiting"),
    ItemStatus.NEEDS_YOU: Look("?", "status-needs", "items.status.needs_you"),
    ItemStatus.DONE: Look("✓", "status-done", "items.status.done"),
    ItemStatus.CANCELED: Look("✗", "status-idle", "items.status.canceled"),
}

ITEM_GROUP_WORDS: dict[ItemGroup, str] = {g: f"items.group.{g.value}" for g in ItemGroup}

WORKER_LOOKS: dict[ItemWorkerState, Look] = {
    ItemWorkerState.WORKING: LOOK_WORKING,
    ItemWorkerState.COMPLETED: LOOK_DONE,
    ItemWorkerState.FAILED: LOOK_FAILED,
    ItemWorkerState.STOPPED: LOOK_IDLE,
    ItemWorkerState.UNKNOWN: Look("·", "status-idle", "status.unknown"),
    ItemWorkerState.MISSING: Look("·", "status-idle", "status.missing"),
}


def agent_list_status(
    state: AgentState | None,
    *,
    failed: bool = False,
    interrupted: bool = False,
    permission: bool = False,
    alive: bool = True,
) -> AgentListStatus:
    """Collapse a hook row into what the sidebar shows. pepo simplification of orca's verdict logic
    (agent-main-agent-verdict.ts agentVerdictDisplayMark: failure -> failed, cancellation ->
    interrupted). Since v2.12 `failed` and `interrupted` also come from the agent's transcript when
    the hook that ended the turn did not say (pepo.agents.verdict, docs/10 section 4)."""
    if state is None:
        return AgentListStatus.IDLE
    if state == AgentState.WAITING:
        return AgentListStatus.PERMISSION if permission else AgentListStatus.WAITING
    if state == AgentState.BLOCKED:
        return AgentListStatus.BLOCKED
    if state == AgentState.WORKING:
        return AgentListStatus.WORKING if alive else AgentListStatus.UNCONFIRMED
    if failed:
        return AgentListStatus.FAILED
    if interrupted:
        return AgentListStatus.INTERRUPTED
    return AgentListStatus.DONE
