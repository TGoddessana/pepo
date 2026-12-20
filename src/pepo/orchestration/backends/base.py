"""WorkerBackend: everything pepo does to one agent process, per kind of agent (docs/07 section 5).

A backend answers for a terminal or a chat, not only for a Dispatch's worker: a coordinator is woken
through the same wake(). What an agent cannot do is UNSUPPORTED, never an exception, and the caller
picks the safe way instead (interrupt -> ordinary mail, answer -> the user). Codex and ACP agents
run through the chat backend (v2.12: their structured sessions are chats); P6 (remote) adds one
backend; nothing outside this package asks "is it a chat?".

Files follow the lanes: *_life.py observe / close / reopen, *_io.py wake / interrupt / read,
*_answer.py answer. The three parts of a backend are mixins over BackendBase.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from pepo.contracts.models import AgentWait, Message, WorkerApproval
from pepo.contracts.status import AgentListStatus, Liveness

from . import output
from .hold import Hold

if TYPE_CHECKING:
    from pepo.orchestration.service import Orchestrator

Phase = Literal["starting", "working", "waiting", "idle", "exited", "unknown"]
# woken: the agent has the mail (or the line that names it); held: later, stays stored;
# unsupported: this agent can never be woken, so the sender is told
WakeStatus = Literal["woken", "held", "unsupported"]
# requested: the turn was told to stop; the mail goes out when it ends.
# unavailable: not now (no turn, an open prompt, typed text); unsupported: never
InterruptStatus = Literal["requested", "unavailable", "unsupported"]
CloseStatus = Literal["closed", "already_closed", "unknown", "unsupported"]
# "retry": nothing reached the agent and its prompt is still up: the approval opens again and the
# caller is told to try again (orca reopenOrClose, antigravity-terminal-approval-holds.ts:236-249)
AnswerStatus = Literal["answered", "not_open", "unsupported", "retry"]


@dataclass(frozen=True)
class WorkerRef:
    """Which agent: from a Dispatch (ref_for_dispatch) or any mailbox handle (ref_for_handle)."""

    handle: str  # "terminal:<id>" | "chat:<id>"
    agent: str
    mode: Literal["terminal", "chat"]
    dispatch_id: str | None = None
    terminal_id: str | None = None
    chat_id: str | None = None
    agent_session_id: str | None = None
    worktree_id: str | None = None
    owns_terminal: bool = True


@dataclass(frozen=True)
class Observation:
    liveness: Liveness = Liveness.UNVERIFIABLE
    phase: Phase = "unknown"
    agent_status: AgentListStatus | None = None
    waiting: AgentWait | None = None
    last_text: str | None = None
    state_at: int | None = None


@dataclass(frozen=True)
class AnswerResult:
    status: AnswerStatus
    reason_delivered: bool = False  # the agent got the reason with the answer
    message: str | None = None  # "retry": what the caller is told


class BackendBase:
    """Unsupported everywhere: the safe answer until a backend knows better."""

    name = "none"

    def __init__(self, orch: Orchestrator):
        self.orch = orch

    # -- life (lane B)

    def observe(self, ref: WorkerRef) -> Observation:
        return Observation()

    async def close(self, ref: WorkerRef) -> CloseStatus:
        """End the agent's process. The conversation stays, for reopen and read."""
        return "unsupported"

    async def reopen(self, ref: WorkerRef, prompt: str, **launch: Any) -> Any | None:
        """A new process that continues ref's conversation, with `prompt` as its next turn.
        Returns models.AgentSession, or None when the conversation cannot be continued (the caller
        then starts a fresh agent and tells it the earlier work)."""
        return None

    # -- io (lane C)

    async def wake(self, ref: WorkerRef, pending: list[Message], done: list[str]) -> WakeStatus:
        """Hand `pending` over; append each delivered message id to `done` as it goes, so a
        failure half way keeps the rest held."""
        return "unsupported"

    async def interrupt(self, ref: WorkerRef) -> InterruptStatus:
        """Stop only the running turn. Never drops queued messages, never answers a prompt."""
        return "unsupported"

    def hold(self, ref: WorkerRef) -> Hold | None:
        """Why mail to it waits now (hold.py); None when nothing does."""
        return Hold("unsupported")

    def read_page(
        self, ref: WorkerRef, source: str, cursor: output.Cursor | None, limit: int
    ) -> output.Page:
        """One page of its output. Raises output.NoTranscript when it keeps no transcript."""
        raise output.NoTranscript("provider_unsupported")

    # -- answer (lane D)

    async def answer(
        self, ref: WorkerRef, approval: WorkerApproval, decision: str, message: str | None
    ) -> AnswerResult:
        """Answer one open permission prompt, this once (never a standing rule)."""
        return AnswerResult("unsupported")
