"""How a Dispatch ends and what that does to its Task (the failure rules, docs/07 section 1).

| the worker                  | Task                    | failure count |
| reported a failure          | failed                  | unchanged     |
| went away without a report  | ready, 3rd time: failed | +1            |
| was stopped or abandoned    | blocked                 | unchanged     |
| was retried (--retry-of)    | dispatched              | carried over  |
| was started afresh          | dispatched              | 0             |

Port of tmp/orca/src/main/runtime/orchestration/db/tasks/task-start-claim.ts and
db/dispatch-context/{dispatch-completion,attempt-task-settlement,worker-report-settlement,
task-dispatch-reconciliation}.ts."""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from typing import Any

from pepo.contracts.ids import now_ms
from pepo.contracts.models import Message, Task
from pepo.contracts.rpc import (
    ErrorCode,
    RpcError,
)
from pepo.contracts.status import (
    CIRCUIT_BREAKER_FAILURES,
    DispatchStatus,
    TaskStatus,
    WorkerState,
)

from .core import (
    ACTIVE_DISPATCH,
    SETTLED_WORKER,
    OrchestratorCore,
)

log = logging.getLogger("pepo.orchestration")


@dataclass(frozen=True)
class StartClaim:
    """What worker-start may do with a Task: the attempt's starting failure count and what it
    retries."""

    task: Task
    failures: int = 0
    retry_of: str | None = None


class SettlementMixin(OrchestratorCore):
    def claim_task_start(self, task_id: str, retry_of: str | None = None) -> StartClaim:
        """Whether `task_id` can start a worker now; RpcError when not. Changes nothing, so call it
        again (no await after it) in the transaction that inserts the Dispatch: another start may
        have taken the Task while the worktree was made.
        orca: db/tasks/task-start-claim.ts (claimTaskForStart)."""
        task = self.get_task(task_id)
        latest = self.conn.execute(
            "SELECT dc.*, wd.state AS worker_state, wd.last_error FROM dispatch_contexts dc"
            " LEFT JOIN worker_dispatches wd ON wd.dispatch_id = dc.id"
            " WHERE dc.task_id=? ORDER BY dc.rowid DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if (
            latest is not None
            and latest["status"] == DispatchStatus.CIRCUIT_BROKEN
            # Opened again with task-update --status ready, it takes a new start but no retry.
            and (retry_of == latest["id"] or (not retry_of and task.status == TaskStatus.FAILED))
        ):
            raise RpcError(
                ErrorCode.REFUSED,
                f"Task {task_id} failed {latest['failure_count']} times, so pepo will not"
                f" retry it again (last error: {latest['last_error'] or 'unknown'})."
                " Report the failure to the user instead of retrying.",
                {
                    "code": "task_not_startable",
                    "task_id": task_id,
                    "status": task.status.value,
                    "failure_count": latest["failure_count"],
                    "next": "Do not retry this Task or start a replacement for it: report the"
                    f" failure to the user. pepo orchestration worker-read --dispatch {latest['id']}"
                    " shows what the last attempt did.",
                },
            )
        if not retry_of:
            if task.status != TaskStatus.READY:
                raise self._not_startable(
                    task, f"Task {task_id} is {task.status.value}; only a ready Task can start."
                )
            return StartClaim(task)
        # An unsupervised Dispatch has no worker row; its own status says whether it ended.
        settled = latest is not None and (
            latest["worker_state"] in ("failed", "stopped", "abandoned")
            if latest["worker_state"]
            else latest["status"] == DispatchStatus.FAILED
        )
        if (
            latest is None
            or latest["id"] != retry_of
            or not settled
            # A worker that exited put its Task back to ready; retrying it is retrying that attempt.
            or task.status not in (TaskStatus.FAILED, TaskStatus.BLOCKED, TaskStatus.READY)
        ):
            raise self._not_startable(
                task, f"Task {task_id} cannot retry from Dispatch {retry_of}.", retry_of
            )
        # Only a retry chain inherits failures.
        return StartClaim(task, failures=latest["failure_count"], retry_of=retry_of)

    def _not_startable(self, task: Task, message: str, retry_of: str | None = None) -> RpcError:
        """orca: src/shared/orchestration/orchestration-dispatch-refusal-contract.ts
        (taskNotStartableNextSteps)."""
        unmet = self.unmet_dependencies(task)
        if retry_of:
            step = (
                "--retry-of must name the latest settled Dispatch of a failed or blocked Task;"
                f" check pepo orchestration dispatch-show --task {task.id}."
            )
        elif unmet:
            step = (
                f"Dependencies {', '.join(unmet)} are not completed. Wait for running ones; retry"
                " or unblock failed ones before dispatching again."
            )
        elif task.status == TaskStatus.DISPATCHED:
            step = (
                "The Task already has an active Dispatch; inspect it with"
                f" pepo orchestration dispatch-show --task {task.id}."
            )
        else:
            step = (
                f"A {task.status.value} Task cannot be dispatched; create a new Task or use"
                " worker-start --retry-of for a failed attempt."
            )
        data: dict[str, Any] = {
            "code": "task_not_startable",
            "task_id": task.id,
            "status": task.status.value,
            "unmet_dependencies": unmet,
            "next": step,
        }
        if retry_of:
            data["retry_of"] = retry_of
        return RpcError(ErrorCode.BAD_STATE, message, data)

    def supervised_dispatch(self, task_id: str) -> str | None:
        """The Task's Dispatch whose supervised worker has not ended, or None."""
        row = self.conn.execute(
            "SELECT dc.id FROM dispatch_contexts dc JOIN worker_dispatches wd"
            " ON wd.dispatch_id = dc.id WHERE dc.task_id=? AND dc.status IN ('pending','dispatched')"
            f" AND wd.state NOT IN ({','.join('?' * len(SETTLED_WORKER))})"
            " ORDER BY dc.rowid DESC LIMIT 1",
            (task_id, *SETTLED_WORKER),
        ).fetchone()
        return row[0] if row else None

    def _end_dispatch(
        self,
        c: sqlite3.Connection,
        d: sqlite3.Row,
        status: DispatchStatus,
        reason: str | None,
        *,
        failures: int | None = None,
    ) -> None:
        """The Dispatch half of every ending: its status, why, and its open questions, which no
        one can answer it any more (orca: closeQuestionsForDispatch)."""
        at = now_ms()
        c.execute(
            "UPDATE dispatch_contexts SET status=?, termination_reason=?,"
            " failure_count=COALESCE(?, failure_count), updated_at=? WHERE id=?",
            (status.value, reason, failures, at, d["id"]),
        )
        c.execute(
            "UPDATE decision_gates SET status='timeout', resolved_at=? WHERE kind='ask'"
            " AND status='pending' AND asker=? AND task_id=?",
            (at, d["assignee_handle"], d["task_id"]),
        )

    def settle_assignments(self, task_id: str, status: TaskStatus) -> list[str]:
        """The coordinator settled the Task itself, so its active Dispatches end with it (an
        unsupervised worker; a supervised one was refused before). The caller publishes the
        returned ids. orca: dispatch-completion.ts (settleActiveDispatchesForTask)."""
        to = DispatchStatus.COMPLETED if status == TaskStatus.COMPLETED else DispatchStatus.FAILED
        with self.daemon.store.tx() as c:
            ids = [
                r[0]
                for r in c.execute(
                    "SELECT id FROM dispatch_contexts WHERE task_id=?"
                    " AND status IN ('pending','dispatched')",
                    (task_id,),
                )
            ]
            for did in ids:
                self._end_dispatch(c, self._dispatch_row(did), to, None)
        return ids

    def settle_stopped(self, dispatch_id: str, reason: str = "stopped") -> None:
        """An active Dispatch ended by a stop (or reason "abandoned"), not by its worker. A stop is
        never a failure toward the circuit breaker (worker-terminal-recovery.ts:60). Its Task is
        blocked until the coordinator retries or opens it again (orca: worker-dispatch-stop.ts,
        worker-dispatch-abandon.ts -> reconcileTaskAfterDispatchInterruption). The caller owns the
        worker's row and publishes; on_worker_settled is not called, since nothing is left for it
        to close."""
        d = self._dispatch_row(dispatch_id)
        if d is None or d["status"] not in ACTIVE_DISPATCH:
            return
        with self.daemon.store.tx() as c:
            self._end_dispatch(c, d, DispatchStatus.FAILED, reason)
            c.execute(
                "UPDATE tasks SET status='blocked', completed_at=NULL"
                " WHERE id=? AND status='dispatched'",
                (d["task_id"],),
            )

    def on_worker_settled(self, dispatch_id: str) -> None:
        """After a Dispatch ends by itself (reported, failed, exited): lifecycle.py overrides this
        to start the auto-close clock."""

    def _fail_dispatch(
        self,
        dispatch_id: str,
        error: str,
        *,
        count: bool,
        worker: WorkerState | None = None,
        reason: str | None = None,
    ) -> None:
        """The worker went away, or never started, without a report. reason (termination_reason)
        is read from the arguments when not given. orca: dispatch-completion.ts (failDispatch)."""
        d = self._dispatch_row(dispatch_id)
        if d is None or d["status"] not in ACTIVE_DISPATCH:
            return
        if reason is None:
            if worker == WorkerState.ABANDONED:
                reason = "restarted"
            elif d["status"] == DispatchStatus.PENDING:
                reason = "start_failed"  # it never got its worker
            else:
                reason = "exited"
        failures = d["failure_count"] + (1 if count else 0)
        broken = count and failures >= CIRCUIT_BREAKER_FAILURES
        at = now_ms()
        with self.daemon.store.tx() as c:
            self._end_dispatch(
                c,
                d,
                DispatchStatus.CIRCUIT_BROKEN if broken else DispatchStatus.FAILED,
                reason,
                failures=failures,
            )
            c.execute(
                "UPDATE worker_dispatches SET state=?, last_error=?, updated_at=?"
                " WHERE dispatch_id=?",
                ((worker or WorkerState.FAILED).value, error, at, dispatch_id),
            )
            # A late failure must not reopen a Task that was settled or retried meanwhile.
            c.execute(
                "UPDATE tasks SET status=?, completed_at=? WHERE id=? AND status='dispatched'",
                ("failed" if broken else "ready", at if broken else None, d["task_id"]),
            )
        self._publish_dispatch(dispatch_id)
        self.on_worker_settled(dispatch_id)

    def _report_dispatch(self, frm: str, payload: dict[str, Any]) -> sqlite3.Row | None:
        """The Dispatch a worker_done settles; raises before anything is stored."""
        did = payload.get("dispatch_id")
        d = self._dispatch_row(did) if did else self.worker_dispatch_of(frm, active_only=True)
        if d is None:
            if did:
                raise RpcError(ErrorCode.NOT_FOUND, f"dispatch not found: {did}")
            return None
        if frm != "owner" and d["assignee_handle"] != frm:
            raise RpcError(ErrorCode.REFUSED, "worker_done must come from the dispatched worker")
        task_id = payload.get("task_id")
        if task_id and task_id != d["task_id"]:
            raise RpcError(
                ErrorCode.INVALID_PARAMS,
                f"Dispatch {d['id']} belongs to task {d['task_id']}, not {task_id}.",
            )
        if d["worker_state"] == WorkerState.STOPPING:
            # orca: workers/reports/worker-report-admission.ts, only a stop in flight mutes it
            raise RpcError(
                ErrorCode.REFUSED,
                f"Dispatch {d['id']} is stopping; its worker cannot report until worker-stop"
                " settles.",
            )
        return d

    def _settle_report(self, d: sqlite3.Row, msg: Message) -> None:
        """worker_done settles its Dispatch and Task. A reported failure is the worker's answer,
        not a lost attempt: it ends the Task and counts nothing toward the breaker.
        orca: worker-report-settlement.ts, attempt-task-settlement.ts."""
        payload = msg.payload or {}
        if d["status"] not in ACTIVE_DISPATCH:
            return  # mail after finishing leaves the finished task unchanged
        result = f"{msg.subject}\n{msg.body}".strip()
        failed = payload.get("outcome") == "failed"
        at = now_ms()
        with self.daemon.store.tx() as c:
            self._end_dispatch(
                c, d, DispatchStatus.FAILED if failed else DispatchStatus.COMPLETED, "reported"
            )
            c.execute(
                "UPDATE worker_dispatches SET state=?, last_error=?, updated_at=?"
                " WHERE dispatch_id=?",
                (
                    (WorkerState.FAILED if failed else WorkerState.SUCCEEDED).value,
                    (result or "worker reported failure") if failed else None,
                    at,
                    d["id"],
                ),
            )
            # blocked: a worker whose start or stop was never confirmed, and reports after all
            settled = c.execute(
                "UPDATE tasks SET status=?, result=?, completed_at=?"
                " WHERE id=? AND status IN ('dispatched','blocked')",
                (
                    (TaskStatus.FAILED if failed else TaskStatus.COMPLETED).value,
                    result,
                    at,
                    d["task_id"],
                ),
            ).rowcount
            if settled and not failed:
                self._promote_dependents(d["task_id"])
        self._publish_dispatch(d["id"])
        self.on_worker_settled(d["id"])
