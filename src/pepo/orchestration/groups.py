"""Group recipients: @all, @idle, @<agent>, @worktree:<id>, only in the sender's own Run.
Port of tmp/orca/src/main/runtime/orchestration/addressing/groups/group-addressing.ts and the
audience rules of tmp/orca/src/main/runtime/rpc/methods/orchestration/messaging/send-group.ts:
60-190. Difference: orca's @worktree:<id> reaches every agent of that workspace; pepo keeps it in
the sender's Run too (docs/07 section 1), and takes the worktree's name as well: pepo's ids are
opaque and its short output prints names."""

from __future__ import annotations

import sqlite3

from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import AgentState

from .core import OrchestratorCore


class GroupsMixin(OrchestratorCore):
    @staticmethod
    def is_group(to: str) -> bool:
        return to.startswith("@")

    def _audience_run(self, frm: str, to: str, run_id: str | None) -> str:
        """The Run the sender coordinates now, else the one it works in; never one it only names."""
        mine = self.latest_run(frm)  # type: ignore[attr-defined]
        own: str | None = mine.id if mine is not None else None
        if run_id is not None and self.get_run(run_id).coordinator_handle == frm:
            own = run_id
        if own is None:
            d = self.worker_dispatch_of(frm, active_only=True)
            own = d["run_id"] if d is not None else None
        if own is None:
            raise RpcError(
                ErrorCode.INVALID_PARAMS,
                f"{to} addresses the sender's Run, and {frm} is not bound to one. Send to run:<id>"
                " or dispatch:<id> instead.",
            )
        if run_id is not None and run_id != own:
            raise RpcError(
                ErrorCode.INVALID_PARAMS,
                f"{to} addresses Run {own}, not explicitly requested Run {run_id}.",
            )
        return own

    def _run_workers(self, run: str) -> list[sqlite3.Row]:
        """The Run's working workers whose agent still runs."""
        return self.conn.execute(
            "SELECT dc.assignee_handle AS handle, a.agent, a.state, wd.worktree_id,"
            " a.worktree_id AS agent_worktree, t.status AS terminal"
            " FROM dispatch_contexts dc"
            " LEFT JOIN worker_dispatches wd ON wd.dispatch_id = dc.id"
            " LEFT JOIN agent_sessions a ON a.id = COALESCE(wd.agent_session_id, (SELECT x.id"
            "  FROM agent_sessions x WHERE 'terminal:' || x.terminal_id = dc.assignee_handle"
            "  OR 'chat:' || x.chat_session_id = dc.assignee_handle"
            "  ORDER BY x.created_at DESC LIMIT 1))"
            " LEFT JOIN terminals t ON 'terminal:' || t.id = dc.assignee_handle"
            " WHERE dc.run_id=? AND dc.status IN ('pending','dispatched')"
            " AND dc.assignee_handle IS NOT NULL AND a.ended_at IS NULL"
            " ORDER BY dc.created_at",
            (run,),
        ).fetchall()

    def _worktrees_of(self, rows: list[sqlite3.Row]) -> dict[str, str]:
        ids = {r["worktree_id"] or r["agent_worktree"] for r in rows}
        return {i: self._worktree_name(i) or i for i in sorted(x for x in ids if x)}

    def group_miss(self, frm: str, to: str, run_id: str | None = None) -> str:
        """Why a group reached no one, and what it takes."""
        miss = f"No recipients resolved for group address: {to}."
        group = to.lower()
        if group.startswith("@worktree:"):
            known = self._worktrees_of(self._run_workers(self._audience_run(frm, to, run_id)))
            names = ", ".join(f"{name} ({i})" for i, name in known.items())
            have = (
                f"Workers of this Run work in: {names}." if names else "No worker of it works now."
            )
            twice = list(known.values()).count(to.split(":", 1)[1]) > 1
            how = "its id, since that name is not unique" if twice else "its id or its name"
            return f"{miss} @worktree: takes a worktree of this Run by {how}. {have}"
        if group in ("@all", "@idle"):
            return (
                f"{miss} No other worker of this Run is {'idle' if group == '@idle' else 'live'}."
            )
        return (
            f"{miss} Expected @all, @idle, @worktree:<id or name> or @<agent>, such as @claude, and"
            " a worker of this Run that fits."
        )

    def group_handles(self, frm: str, to: str, run_id: str | None = None) -> list[str]:
        """The mailbox handles `to` names now, without the sender and the Run's coordinator."""
        run = self._audience_run(frm, to, run_id)
        coordinator = self.get_run(run).coordinator_handle
        rows = self._run_workers(run)
        group = to.lower()
        worktree = to.split(":", 1)[1] if group.startswith("@worktree:") else ""
        known = self._worktrees_of(rows)
        if worktree and worktree not in known:
            named = [i for i, name in known.items() if name == worktree]
            worktree = named[0] if len(named) == 1 else ""
        out: list[str] = []
        for r in rows:
            handle = r["handle"]
            if handle in (frm, coordinator) or handle in out:
                continue
            if r["terminal"] not in (None, "running"):
                continue
            if group == "@all":
                hit = True
            elif group == "@idle":
                hit = r["state"] == AgentState.DONE.value  # an unknown state is not idle
            elif group.startswith("@worktree:"):
                hit = bool(worktree) and worktree in (r["worktree_id"], r["agent_worktree"])
            else:
                hit = r["agent"] is not None and r["agent"] == group[1:]
            if hit:
                out.append(handle)
        return out
