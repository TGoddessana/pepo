"""A structured chat (Claude Agent SDK): observe, close, reopen, and giving it a brief.

A chat's process comes and goes (ChatService lets an idle one go and the next message resumes the
session), so a chat worker is live until it is closed, not while a process runs."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable
from typing import Any

from pepo.contracts.models import AgentWait
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import AgentListStatus, Liveness

from .base import BackendBase, CloseStatus, Observation, Phase, WorkerRef

CHAT_RELEASE_S = 15.0  # a release waits for a running turn; never longer than this
PHASES: dict[str, Phase] = {"working": "working", "waiting": "waiting", "blocked": "waiting"}


class ChatLife(BackendBase):
    auto_close = True
    release_timeout_s = CHAT_RELEASE_S

    def _chat_rows(self, ref: WorkerRef) -> tuple[sqlite3.Row | None, sqlite3.Row | None]:
        conn = self.orch.conn
        chat = conn.execute("SELECT * FROM chat_sessions WHERE id=?", (ref.chat_id,)).fetchone()
        if ref.agent_session_id:
            a = conn.execute("SELECT * FROM agent_sessions WHERE id=?", (ref.agent_session_id,))
        else:
            a = conn.execute(
                "SELECT * FROM agent_sessions WHERE chat_session_id=?"
                " ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (ref.chat_id,),
            )
        return chat, a.fetchone()

    def observe(self, ref: WorkerRef) -> Observation:
        chat, a = self._chat_rows(ref)
        if chat is None or (a is not None and a["ended_at"] is not None):
            return Observation(
                liveness=Liveness.EXITED,
                phase="exited",
                last_text=a["last_text"] if a is not None else None,
                state_at=a["state_at"] if a is not None else None,
            )
        status = chat["status"]
        waiting = None
        if PHASES.get(status) == "waiting":
            card = self.orch.conn.execute(
                "SELECT kind, created_at FROM chat_requests WHERE chat_id=? AND status='open'"
                " ORDER BY created_at DESC LIMIT 1",
                (chat["id"],),
            ).fetchone()
            kind = "permission" if card is not None and card["kind"] == "permission" else "question"
            approval = None
            if kind == "permission" and ref.dispatch_id:
                approval = next(iter(self.orch.open_approvals(ref.dispatch_id)), None)
            waiting = AgentWait(
                kind=kind,  # type: ignore[arg-type]
                text=a["last_text"] if a is not None else None,
                approval_id=approval.id if approval is not None else None,
                since=card["created_at"] if card is not None else None,
            )
        return Observation(
            liveness=Liveness.LIVE,
            phase=PHASES.get(status, "idle"),
            agent_status=AgentListStatus(a["list_status"]) if a is not None else None,
            waiting=waiting,
            last_text=a["last_text"] if a is not None else None,
            state_at=a["state_at"] if a is not None else None,
        )

    async def close(self, ref: WorkerRef) -> CloseStatus:
        """Let its process go; the chat stays and resumes on its next message. "unknown": a turn
        runs, so it was left alone."""
        chat, a = self._chat_rows(ref)
        if chat is None or (a is not None and a["ended_at"] is not None):
            return "already_closed"
        if chat["status"] in PHASES:
            return "unknown"
        svc = self.orch._svc("chat")
        if svc is None:
            raise RpcError(ErrorCode.UNAVAILABLE, "chat service not running")
        try:
            await asyncio.wait_for(svc.release(chat["id"]), self.release_timeout_s)
        except TimeoutError:
            return "unknown"
        chat, a = self._chat_rows(ref)  # a message may have started a turn while it waited
        if chat is not None and chat["status"] in PHASES:
            return "unknown"
        if a is not None:
            self.orch._svc("agents").end_chat(a["id"])
        return "closed"

    async def stop_turn(self, ref: WorkerRef) -> CloseStatus:
        """worker-stop: end the turn, drop what is queued (mail stays held), then let the process
        go."""
        chat, a = self._chat_rows(ref)
        if chat is None or (a is not None and a["ended_at"] is not None):
            return "already_closed"
        if a is not None:
            await self.orch._svc("agents").stop(a["id"])
        svc = self.orch._svc("chat")
        if svc is not None and hasattr(svc, "release"):
            try:
                await asyncio.wait_for(svc.release(chat["id"]), self.release_timeout_s)
            except TimeoutError:
                return "unknown"
        return "closed"

    def unrun_messages(self, chat_id: str) -> list[dict[str, Any]]:
        """Messages of this chat no turn ever took: the last ones stored, less one per turn and
        less those an interrupt dropped. A daemon stop loses the queue, not these events."""
        sent: list[dict[str, Any]] = []
        taken = 0
        for r in self.orch.conn.execute(
            "SELECT kind, data FROM chat_events WHERE chat_id=? AND kind IN"
            " ('user_message','turn_started','turn_finished','system') ORDER BY seq",
            (chat_id,),
        ):
            if r["kind"] == "turn_started":
                taken += 1
                continue
            data = json.loads(r["data"])
            if r["kind"] == "turn_finished":
                taken -= bool(data.get("not_sent"))  # put back: it never reached the agent
            elif r["kind"] == "user_message":
                sent.append(data)
            elif isinstance(data.get("dropped"), int):
                taken += data["dropped"]
        return sent[taken:]

    def mail_among(self, ref: WorkerRef, unrun: list[dict[str, Any]]) -> set[str]:
        """The texts in `unrun` that are held mail, which delivery.py hands over again; each banner
        names its message."""
        ids = [
            r[0]
            for r in self.orch.conn.execute(
                "SELECT id FROM messages WHERE to_handle=? AND read=0", (ref.handle,)
            )
        ]
        texts = {str(m.get("text") or "") for m in unrun}
        return {t for t in texts if any(i in t for i in ids)}

    async def reopen(self, ref: WorkerRef, prompt: str | None, **launch: Any) -> Any | None:
        """The same chat goes on: its next message resumes the saved session."""
        chat, a = self._chat_rows(ref)
        if chat is None or a is None or not chat["provider_session_id"]:
            return None
        agents = self.orch._svc("agents")
        agents.revive_chat(a["id"])
        if prompt is not None:
            await self.give_brief(ref, prompt, launch.get("display"))
        return agents.get(a["id"])

    async def give_brief(
        self,
        ref: WorkerRef,
        brief: str,
        display: dict[str, Any] | None = None,
        still_wanted: Callable[[], None] | None = None,
    ) -> None:
        """Queued behind a running turn, as any message."""
        svc = self.orch._svc("chat")
        if svc is None:
            raise RpcError(ErrorCode.UNAVAILABLE, "chat service not running")
        await svc.send(ref.chat_id, brief, author="pepo", display=display)
