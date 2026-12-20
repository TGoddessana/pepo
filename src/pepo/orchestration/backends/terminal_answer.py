"""A hook-reporting terminal agent (Claude): answer a permission prompt through the hook that waits
for it (orchestration/approval_holds.py). Never a key typed into the terminal: Esc or Enter could
answer another prompt."""

from __future__ import annotations

from pepo.contracts.models import WorkerApproval

from .base import AnswerResult, BackendBase, WorkerRef


class TerminalAnswer(BackendBase):
    async def answer(
        self, ref: WorkerRef, approval: WorkerApproval, decision: str, message: str | None
    ) -> AnswerResult:
        taken, how = await self.orch.answer_hold(approval.id, decision, message or "")
        if not taken:
            self.orch._not_taken[approval.id] = how
            return AnswerResult("not_open")
        agents = self.orch._svc("agents")
        if agents is not None and ref.agent_session_id:
            # no hook follows a deny, and an allowed command posts none until it finishes
            agents.prompt_answered(ref.agent_session_id)
        # Claude reads a deny's message word for word; an allow carries none
        return AnswerResult("answered", reason_delivered=decision == "deny")
