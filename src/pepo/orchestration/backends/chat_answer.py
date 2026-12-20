"""A structured chat (Claude Agent SDK): answer a permission prompt."""

from __future__ import annotations

from pepo.contracts.models import PermissionDecision, WorkerApproval
from pepo.contracts.rpc import ErrorCode, RpcError

from .base import AnswerResult, BackendBase, WorkerRef


class ChatAnswer(BackendBase):
    async def answer(
        self, ref: WorkerRef, approval: WorkerApproval, decision: str, message: str | None
    ) -> AnswerResult:
        chat = self.orch._svc("chat")
        if chat is None or not approval.chat_id or not approval.request_id:
            return AnswerResult("not_open")
        deny = decision == "deny"
        try:
            await chat.respond_permission(
                approval.chat_id,
                approval.request_id,
                # allow_once: never allow_session, which adds a rule for the rest of the session
                PermissionDecision(
                    decision="deny" if deny else "allow_once", message=message if deny else None
                ),
                by="coordinator" if approval.closed_by == "coordinator" else None,
            )
        except RpcError as e:
            if e.code in (ErrorCode.BAD_STATE, ErrorCode.NOT_FOUND):
                return AnswerResult("not_open")
            raise
        return AnswerResult("answered", reason_delivered=deny)
