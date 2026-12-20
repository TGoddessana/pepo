"""reset: delete one scope of orchestration records (never worktrees or processes).
Port of tmp/orca/src/main/runtime/orchestration/db/reset/orchestration-reset.ts.

| scope    | deleted                                                              | stays           |
| all      | Runs, Tasks, Dispatches, worker records, approvals, gates, questions, | receipts       |
|          | mail                                                                 |                 |
| tasks    | Tasks, Dispatches, worker records, approvals, gates                  | Runs, mail      |
| messages | mail, questions                                                      | Runs, Tasks ... |
Mutation receipts always stay, so a lost reset reply cannot run the reset again."""

from __future__ import annotations

import sqlite3

from pepo.contracts import rpc
from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import DispatchChangedEvent
from pepo.contracts.status import DispatchStatus, WorkerState

from .core import ACTIVE_DISPATCH, SETTLED_WORKER, OrchestratorCore

WORK_TABLES = ("worker_approvals", "worker_dispatches", "dispatch_contexts", "tasks")


class ResetMixin(OrchestratorCore):
    async def reset(self, caller: str, p: rpc.ResetParams) -> rpc.ResetDone:
        """No await, so nothing can start or report between the deletes."""
        removed: dict[str, int] = {}
        gone = []
        if p.scope != "messages":
            gone = self.list_dispatches()
            self.forget_dispatches([d.id for d in gone])
        with self.daemon.store.tx() as c:
            if p.scope == "messages":
                _delete(c, removed, "decision_gates", "kind='ask'")
            elif p.scope == "tasks":
                # Mail stays, so do its questions, but their workers are gone: close them.
                _delete(c, removed, "decision_gates", "kind='gate'")
                c.execute(
                    "UPDATE decision_gates SET status='timeout', resolved_at=?"
                    " WHERE status='pending'",
                    (now_ms(),),
                )
            else:
                _delete(c, removed, "decision_gates")
            if p.scope != "tasks":
                _delete(c, removed, "deliveries")
                _delete(c, removed, "messages")
            if p.scope != "messages":
                # orca: src/main/bots/bot-work-row-read.ts, a bot's work whose worker has no record
                c.execute(
                    "UPDATE bot_work SET state='closed', close_reason='task_gone', closed_at=?"
                    " WHERE state='open' AND dispatch_id IN (SELECT id FROM dispatch_contexts)",
                    (now_ms(),),
                )
                for table in WORK_TABLES:
                    _delete(c, removed, table)
            if p.scope == "all":
                _delete(c, removed, "runs")
        for d in gone:
            # The record's last word, so that screens drop the row (termination_reason "reset").
            d.termination_reason = "reset"
            if d.status in ACTIVE_DISPATCH:
                d.status = DispatchStatus.FAILED
            if d.worker_state is not None and d.worker_state not in SETTLED_WORKER:
                d.worker_state = WorkerState.ABANDONED
            self.daemon.publish("orchestration.dispatch", DispatchChangedEvent(dispatch=d))
        return rpc.ResetDone(scope=p.scope, removed=removed)


def _delete(c: sqlite3.Connection, removed: dict[str, int], table: str, where: str = "1") -> None:
    removed[table] = c.execute(f"DELETE FROM {table} WHERE {where}").rowcount
