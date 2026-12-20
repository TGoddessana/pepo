"""What the worker dock shows, without any widget: a worker's state, which rows are listed and in
what order, and the one line a closed permission prompt leaves.

Ported from orca's dock:
- states and words: tmp/orca/src/shared/orchestration/dock/worker-dock.ts:21-35 and
  tmp/orca/src/renderer/src/components/native-chat/tools/tasks/dock/worker-dock-labels.ts:5-31
- which rows are current work: tmp/orca/src/main/runtime/orchestration/db/worker-dock-eligibility.ts
- order: tmp/orca/src/renderer/src/components/native-chat/tools/tasks/dock/worker-dock-card-order.ts
- a closed prompt: tmp/orca/src/shared/orchestration/approvals/worker-approval-record.ts

A worker that reported its result, and one a person stopped, leave the dock at once, as in orca.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from pepo.agents.catalog import CATALOG
from pepo.agents.hook_specs import hook_mode
from pepo.contracts.models import AgentSession, AgentWait, Dispatch, WorkerApproval, WorkerView
from pepo.contracts.status import (
    LOOK_DONE,
    LOOK_FAILED,
    LOOK_IDLE,
    LOOK_QUESTION,
    LOOK_WAITING,
    LOOK_WORKING,
    AgentListStatus,
    Liveness,
    Look,
    TaskStatus,
    WorkerState,
    agent_list_status_needs_you,
)
from pepo.tui.plain import plain_line, plain_lines  # noqa: F401  (re-export)
from pepo.tui.state import agent_status

DockState = Literal[
    "starting",
    "running",
    "coordinator",  # waits for its coordinator's answer
    "needs_you",
    "idle",
    "failed",
    "unexpected",  # its process ended and no report came
    "stopping",
    "unavailable",  # pepo cannot read its status (a terminal with no status hooks, or unconfirmed)
]

ACTIVE = frozenset({"pending", "dispatched"})
# `orchestration reset` deleted the Dispatch: the push is the last anybody hears of it
RESET = "reset"
# tmp/orca/src/shared/orchestration/dock/worker-dock.ts:13-20
UNVERIFIED_MS = 24 * 60 * 60_000
UNKNOWN_MS = 60 * 60_000
FAILURE_MS = 4 * 60 * 60_000
FAILURE_LIMIT = 4
# needs you, failed, running, queued, done (worker-dock-card-order.ts:35)
TIER: dict[str, int] = {
    "needs_you": 0,
    "failed": 1,
    "unexpected": 1,
    "starting": 2,
    "running": 2,
    "stopping": 2,
    "coordinator": 3,
    "unavailable": 3,
    "idle": 4,
}
LOOKS: dict[str, Look] = {
    "needs_you": LOOK_QUESTION,
    "failed": LOOK_FAILED,
    "unexpected": LOOK_FAILED,
    "starting": LOOK_WORKING,
    "running": LOOK_WORKING,
    "stopping": LOOK_WORKING,
    "coordinator": LOOK_WAITING,
    "unavailable": LOOK_IDLE,
    "idle": LOOK_DONE,
}
# Agents whose terminal tells pepo nothing unless the person installed their status hooks
# (v2.12, docs/10 section 4): every agent but the ones whose hooks ride on each start (Claude,
# Codex). A chat of any agent is always read, and so is a terminal that has reported a state.
UNREADABLE_AGENTS = frozenset(s.id for s in CATALOG.values() if hook_mode(s.id) != "per-run")


def unreadable(agent: str | None, mode: str | None, state: object = None) -> bool:
    return mode != "chat" and state is None and (agent or "") in UNREADABLE_AGENTS


@dataclass(frozen=True)
class DockRow:
    dispatch: Dispatch
    state: DockState
    name: str
    agent: str
    detail: str  # the worker's last words, its question, or why it failed
    at: int | None

    @property
    def id(self) -> str:
        return self.dispatch.id

    @property
    def action(self) -> Literal["stop", "open", "clear"] | None:
        if self.state == "needs_you":
            return "open"
        if self.state == "failed":
            return "clear"
        return "stop" if self.stoppable else None

    @property
    def stoppable(self) -> bool:
        """tmp/orca/src/main/runtime/orchestration/dock/worker-dock-read.ts:251 (a state pepo does
        not know yet is one that runs)."""
        d = self.dispatch
        return d.status in ACTIVE and d.worker_state in (
            None,
            WorkerState.READY,
            WorkerState.START_UNKNOWN,
        )


def settlement(d: Dispatch) -> str:
    """Names one failure of one worker: clearing it never hides a later one."""
    return f"{d.id}:{d.worker_state or d.status}"


def worker_name(d: Dispatch, worktrees: Mapping[str, str]) -> str:
    return (
        d.worktree_name
        or worktrees.get(d.worktree_id or "")
        or plain_line(d.task_title)
        or d.worktree_id
        or d.id
    )


def _agent_state(a: AgentSession) -> DockState:
    if a.ended_at is not None:
        return "unexpected"
    if unreadable(a.agent, a.mode, a.state):
        return "unavailable"
    s = agent_status(a)
    if agent_list_status_needs_you(s):
        return "needs_you"
    if s in (AgentListStatus.WORKING, AgentListStatus.MONITORING):
        return "running"
    if s == AgentListStatus.UNVERIFIABLE:
        return "unavailable"
    return "idle"


def view_after(view: WorkerView, agent: AgentSession) -> WorkerView:
    """The view with what an agent.status push said since the daemon made it."""
    state = _agent_state(agent)
    phase: Any = {
        "running": "working",
        "needs_you": "waiting",
        "idle": "idle",
        "unexpected": "exited",
    }.get(state, view.phase)
    waiting = view.waiting
    if state != "needs_you":
        waiting = None
    elif waiting is None:
        permission = agent_status(agent) == AgentListStatus.PERMISSION
        waiting = AgentWait(kind="permission" if permission else "question", since=agent.state_at)
    return view.model_copy(
        update={
            "phase": phase,
            # an agent that says something runs (it was opened again since)
            "liveness": view.liveness if state in ("unexpected", "unavailable") else Liveness.LIVE,
            "waiting": waiting,
            "agent_status": agent.list_status,
            "last_text": agent.last_text or view.last_text,
            "state_at": agent.state_at or view.state_at,
        }
    )


def worker_state(
    d: Dispatch,
    view: WorkerView | None,
    agent: AgentSession | None,
    approval: WorkerApproval | None = None,
) -> DockState | None:
    """The row's state, or None when the worker has no row. `view` is what the daemon observed;
    without one (an older daemon, or the agent changed since) `agent` says it."""
    ws = d.worker_state
    if ws == WorkerState.STARTING:
        return "starting"
    if ws == WorkerState.STOPPING:
        return "stopping"
    if ws in (WorkerState.START_UNKNOWN, WorkerState.STOP_UNKNOWN):
        return "unavailable"
    if ws == WorkerState.FAILED:
        return "failed"
    if d.status not in ACTIVE or ws in (
        WorkerState.SUCCEEDED,
        WorkerState.STOPPED,
        WorkerState.ABANDONED,
    ):
        return None
    if approval is not None:
        return "needs_you"
    if view is not None:
        if view.liveness == Liveness.EXITED or view.phase == "exited":
            return "unexpected"
        kind = d.agent or (agent.agent if agent else "")
        mode = d.mode or (agent.mode if agent else None)
        if unreadable(kind, mode) and view.liveness != Liveness.LIVE:
            return "unavailable"
        match view.phase:
            case "starting" | "idle":
                return view.phase
            case "working":
                return "running"
            case "waiting":
                # `waiting` names a prompt in the worker's own screen, unless the next step is a
                # reply: then it is its own question to its coordinator (orchestration ask)
                asks = (view.next or "").startswith("pepo orchestration reply ")
                return "needs_you" if view.waiting is not None and not asks else "coordinator"
        return "unavailable"
    if agent is not None:
        return _agent_state(agent)
    return "starting"


def dock_rows(
    dispatches: Iterable[Dispatch],
    views: Mapping[str, WorkerView],
    agents: Mapping[str, AgentSession],
    approvals: Mapping[str, WorkerApproval],
    worktrees: Mapping[str, str],
    cleared: Iterable[str],
    now: int,
) -> list[DockRow]:
    """The dock's rows in order. `approvals`: the open prompt of each Dispatch; `cleared`:
    settlements a person cleared."""
    all_ = list(dispatches)
    hidden = set(cleared)
    newest: dict[str, tuple[int, str]] = {}
    for d in all_:
        newest[d.task_id] = max(newest.get(d.task_id, (0, "")), (d.created_at, d.id))
    rows: list[DockRow] = []
    for d in all_:
        if not d.supervised:
            continue  # `orchestration dispatch` to an open terminal: not a worker pepo runs
        view = views.get(d.id)
        agent = agents.get(d.agent_session_id or "")
        prompt = approvals.get(d.id)
        state = worker_state(d, view, agent, prompt)
        if state is None:
            continue
        if state == "failed":
            later = newest[d.task_id] != (d.created_at, d.id)
            done = view is not None and view.task_status == TaskStatus.COMPLETED
            if settlement(d) in hidden or later or done or d.updated_at + FAILURE_MS <= now:
                continue
        rows.append(_row(d, state, view, agent, prompt, worktrees))
        if state in ("unavailable", "unexpected"):
            unknown = d.worker_state in (WorkerState.START_UNKNOWN, WorkerState.STOP_UNKNOWN)
            since = d.updated_at if unknown else max(d.updated_at, rows[-1].at or 0)
            if since + (UNKNOWN_MS if unknown else UNVERIFIED_MS) <= now:
                rows.pop()
    rows.sort(key=row_order)
    failed = [r for r in rows if r.state == "failed"][FAILURE_LIMIT:]
    return [r for r in rows if r not in failed]


def row_order(r: DockRow) -> tuple[int, int, str]:
    return (TIER[r.state], -(r.at or 0), r.id)


def _row(
    d: Dispatch,
    state: DockState,
    view: WorkerView | None,
    agent: AgentSession | None,
    prompt: WorkerApproval | None,
    worktrees: Mapping[str, str],
) -> DockRow:
    kind = d.agent or (agent.agent if agent else "")
    at: int | None = d.updated_at
    detail = ""
    if state == "needs_you":
        if prompt is not None:
            detail, at = prompt.title, prompt.created_at
        elif view is not None and view.waiting is not None:
            detail, at = view.waiting.text or "", view.waiting.since or view.state_at or at
        elif agent is not None:
            at = agent.state_at or at
    elif state == "failed":
        detail = d.last_error or ""
    elif state in ("running", "idle", "coordinator", "unexpected"):
        if view is not None:
            detail, at = view.last_text or "", view.state_at or at
        elif agent is not None:
            detail, at = agent.last_text or "", agent.state_at or agent.created_at
    elif state == "unavailable":
        at = (view.state_at if view else None) or d.created_at
    elif state == "starting":
        at = d.created_at
    return DockRow(d, state, worker_name(d, worktrees), kind, plain_line(detail), at)


# ------------------------------------------------------------------ a closed prompt

Tone = Literal["allowed", "denied", "open", "closed"]


@dataclass(frozen=True)
class ApprovalRecord:
    """tone, and the sentence's key under orch.approval.record."""

    tone: Tone
    sentence: str
    tool: str
    reason: str = ""
    reason_as_message: bool = False


def approval_record(a: WorkerApproval) -> ApprovalRecord:
    """Who answered a closed prompt and how (worker-approval-record.ts:41-88)."""
    tool = plain_line(a.tool) or plain_line(a.title)
    by: Any = a.closed_by
    if a.decision is None and by not in ("terminal-only", "worker-ended"):
        # An "auto" close decided by itself too, but with no decision noted it names no one.
        by = "unknown"
    yes = a.decision == "allow"
    sentences = {
        "person": ("you_allowed", "you_denied"),
        "coordinator": ("coordinator_allowed", "coordinator_denied"),
        "worker-terminal": ("allowed_in_terminal", "denied_in_terminal"),
        "worker-chat": ("allowed_in_chat", "denied_in_chat"),
    }
    if by in sentences:
        reason = plain_line(a.outcome_reason) if by == "coordinator" else ""
        return ApprovalRecord(
            "allowed" if yes else "denied",
            sentences[by][0 if yes else 1],
            tool,
            reason,
            bool(reason) and not yes and not a.reason_delivered,
        )
    if by == "auto":
        return ApprovalRecord("denied", "auto_denied", tool)
    if by == "terminal-only":
        return ApprovalRecord("open", "waits_in_terminal", tool)
    if by == "worker-ended":
        return ApprovalRecord("closed", "worker_ended", tool)
    return ApprovalRecord("closed", "closed_unnamed", tool)
