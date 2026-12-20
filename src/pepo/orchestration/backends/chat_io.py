"""A structured chat (Claude Agent SDK): wake, interrupt, read."""

from __future__ import annotations

from pepo.contracts.models import Message
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.orchestration import text

from . import output
from .base import BackendBase, InterruptStatus, WakeStatus, WorkerRef
from .hold import Hold


class ChatIO(BackendBase):
    def hold(self, ref: WorkerRef) -> Hold | None:
        """Mail always goes into the chat's queue; this is what it waits behind there."""
        row = self.orch.conn.execute(
            "SELECT c.status, EXISTS(SELECT 1 FROM chat_requests r WHERE r.chat_id = c.id"
            " AND r.status='open') AS card FROM chat_sessions c WHERE c.id=?",
            (ref.chat_id,),
        ).fetchone()
        if row is None:
            return Hold("gone")
        worker = self._worker_hold(ref)
        if worker is not None:
            return worker
        if row["card"] or row["status"] in ("waiting", "blocked"):
            return Hold("behind-prompt")
        return None

    def _worker_hold(self, ref: WorkerRef) -> Hold | None:
        """A message starts a chat's process again, so a worker that is being stopped or was closed
        gets none; and none before the brief of a Dispatch that just starts."""
        d = self.orch.worker_dispatch_of(ref.handle)
        if d is None or not d["supervised"]:
            return None
        if d["worker_state"] in ("stopping", "stop_unknown"):
            return Hold("stopping")
        if d["worker_state"] == "starting":
            return Hold("starting")
        a = self.orch.caller_agent(ref.handle)
        return Hold("gone") if a is not None and a["ended_at"] is not None else None

    async def wake(self, ref: WorkerRef, pending: list[Message], done: list[str]) -> WakeStatus:
        chat = self.orch._svc("chat")
        if chat is None:
            return "held"
        for m in pending:
            if self._worker_hold(ref) is not None:  # for each: a stop may come between two
                return "held"
            banner = text.format_message_banner(m)
            with self.orch.through_chat(m, ref.handle, banner, done):
                await chat.send(ref.chat_id, banner, author="pepo", display=text.mail_display(m))
        return "woken"

    async def interrupt(self, ref: WorkerRef) -> InterruptStatus:
        """Queue the mail first: it is the next turn the moment this one ends."""
        chat = self.orch._svc("chat")
        if chat is None or not await chat.interrupt_turn(ref.chat_id):
            return "unavailable"
        return "requested"

    def read_page(
        self, ref: WorkerRef, source: str, cursor: output.Cursor | None, limit: int
    ) -> output.Page:
        if source == "terminal":
            raise RpcError(
                ErrorCode.INVALID_PARAMS,
                "This worker is a chat: it has no terminal. Read it with --source transcript.",
            )
        return output.read_chat(self.orch.conn, ref.chat_id or "", cursor, limit)
