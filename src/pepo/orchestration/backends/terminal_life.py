"""A hook-reporting terminal agent (Claude): observe, close, reopen, and giving it a brief."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable
from typing import Any

from pepo.contracts.models import AgentWait
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import AgentListStatus, AgentState, Liveness

from .base import BackendBase, CloseStatus, Observation, Phase, WorkerRef
from .submit import submit_brief

# after a paste the agent redraws its prompt before it takes Enter
# (orca: terminal-agent-prompt-render.ts AGENT_PROMPT_RENDER_DRAFT_SETTLE_MS)
PASTE_ENTER_DELAY_S = 0.3
DIALOG_WAIT_S = 10.0  # a dialog that opened after the paste may be answered meanwhile
PHASES: dict[str | None, Phase] = {
    None: "starting",
    AgentState.WORKING: "working",
    AgentState.WAITING: "waiting",
    AgentState.BLOCKED: "waiting",
    AgentState.DONE: "idle",
}


class TerminalLife(BackendBase):
    auto_close = True  # a finished worker closes on its own
    paste_enter_delay_s = PASTE_ENTER_DELAY_S
    dialog_wait_s = DIALOG_WAIT_S

    def _agent_row(self, ref: WorkerRef) -> sqlite3.Row | None:
        if ref.agent_session_id:
            sql, arg = "SELECT * FROM agent_sessions WHERE id=?", ref.agent_session_id
        else:
            sql = (
                "SELECT * FROM agent_sessions WHERE terminal_id=?"
                " ORDER BY created_at DESC, rowid DESC LIMIT 1"
            )
            arg = ref.terminal_id or ""
        return self.orch.conn.execute(sql, (arg,)).fetchone()

    def _exited(self, ref: WorkerRef, a: sqlite3.Row | None) -> bool:
        if a is not None and a["ended_at"] is not None:
            return True
        t = self.orch.conn.execute(
            "SELECT status FROM terminals WHERE id=?",
            ((a["terminal_id"] if a is not None else None) or ref.terminal_id,),
        ).fetchone()
        return t is None or t["status"] != "running"

    def _waiting(self, ref: WorkerRef, a: sqlite3.Row) -> AgentWait | None:
        if a["state"] not in (AgentState.WAITING, AgentState.BLOCKED):
            return None
        kind = {
            AgentListStatus.PERMISSION: "permission",
            AgentListStatus.BLOCKED: "startup",
        }.get(a["list_status"], "question")
        approval = None
        if kind == "permission" and ref.dispatch_id:
            approval = next(iter(self.orch.open_approvals(ref.dispatch_id)), None)
        return AgentWait(
            kind=kind,  # type: ignore[arg-type]
            text=a["last_text"],
            approval_id=approval.id if approval is not None else None,
            since=a["state_at"],
        )

    def observe(self, ref: WorkerRef) -> Observation:
        a = self._agent_row(ref)
        if self._exited(ref, a):
            return Observation(
                liveness=Liveness.EXITED,
                phase="exited",
                agent_status=AgentListStatus(a["list_status"]) if a is not None else None,
                last_text=a["last_text"] if a is not None else None,
                state_at=a["state_at"] if a is not None else None,
            )
        if a is None:
            return Observation()  # a terminal with no agent pepo started
        return Observation(
            liveness=Liveness.LIVE,
            phase=PHASES.get(a["state"], "unknown"),
            agent_status=AgentListStatus(a["list_status"]),
            waiting=self._waiting(ref, a),
            last_text=a["last_text"],
            state_at=a["state_at"],
        )

    async def close(self, ref: WorkerRef) -> CloseStatus:
        """Close its terminal. RpcError says why the exit could not be proven."""
        a = self._agent_row(ref)
        if a is None or self._exited(ref, a):
            return "already_closed"
        agents = self.orch._svc("agents")
        if agents is None:
            raise RpcError(ErrorCode.UNAVAILABLE, "agents service not running")
        await agents.stop(a["id"])
        return "closed"

    def _conversation(self, a: sqlite3.Row | None) -> str | None:
        """The saved conversation to resume, or None: it never began, or its file is gone."""
        if a is None or not a["provider_session_id"] or a["state"] is None:
            return None
        row = self.orch.conn.execute(
            "SELECT payload FROM hook_events WHERE agent_session_id=? ORDER BY id DESC LIMIT 1",
            (a["id"],),
        ).fetchone()
        try:
            path = json.loads(row["payload"]).get("transcript_path") if row is not None else None
        except ValueError:
            path = None
        if isinstance(path, str) and path and not os.path.exists(os.path.expanduser(path)):
            return None  # `claude --resume` would exit at once
        return a["provider_session_id"]

    async def reopen(self, ref: WorkerRef, prompt: str | None, **launch: Any) -> Any | None:
        """`claude --resume <id>` in a new terminal of the same worktree. launch: model, effort,
        permission_mode, parent_session_id, extra_env."""
        from pepo.agents.catalog import CATALOG

        spec = CATALOG.get(ref.agent)
        psid = self._conversation(self._agent_row(ref))
        if spec is None or not spec.session_id_flag or psid is None or not ref.worktree_id:
            return None
        launch.pop("display", None)
        return await self.orch._svc("agents").launch(
            worktree_id=ref.worktree_id,
            agent=ref.agent,
            prompt=prompt,
            mode="terminal",
            resume=psid,
            user_permission=False,  # a worker follows worker_permission (docs/08 s5)
            **launch,
        )

    async def give_brief(
        self,
        ref: WorkerRef,
        brief: str,
        display: dict[str, Any] | None = None,
        still_wanted: Callable[[], None] | None = None,
    ) -> None:
        """Paste a brief into its open terminal and submit it, never into a dialog (submit.py).
        Claude queues it while it works (docs/07 S3)."""
        await submit_brief(
            self.orch,
            ref.terminal_id or "",
            brief,
            enter_delay_s=self.paste_enter_delay_s,
            dialog_wait_s=self.dialog_wait_s,
            still_wanted=still_wanted,
        )
