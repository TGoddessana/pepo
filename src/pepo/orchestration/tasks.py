"""Tasks: create, list, status changes, a worker's passive note, dependents."""

from __future__ import annotations

import json
import logging
from typing import Any

from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.models import Task
from pepo.contracts.rpc import (
    ErrorCode,
    RpcError,
)
from pepo.contracts.status import (
    MessageType,
    TaskStatus,
)

from .core import (
    NOTE_MAX,
    OrchestratorCore,
    _task,
)

log = logging.getLogger("pepo.orchestration")


def _status(value: str) -> TaskStatus:
    try:
        return TaskStatus(value)
    except ValueError:
        raise RpcError(
            ErrorCode.INVALID_PARAMS,
            f"invalid status '{value}', expected one of: {', '.join(s.value for s in TaskStatus)}",
        ) from None


class TasksMixin(OrchestratorCore):
    def create_task(
        self,
        *,
        run_id: str,
        spec: str,
        title: str | None = None,
        deps: list[str] | None = None,
        parent_id: str | None = None,
        created_by: str | None = None,
    ) -> Task:
        """orca: db/tasks/task-store.ts (createTask)."""
        deps = list(deps or [])
        tid = new_id("task")
        with self.daemon.store.tx() as c:
            self.get_run(run_id)
            status = {
                r["id"]: r["status"]
                for r in c.execute("SELECT id, status FROM tasks WHERE run_id=?", (run_id,))
            }
            if parent_id and parent_id not in status:
                raise RpcError(
                    ErrorCode.INVALID_PARAMS,
                    f"Parent task {parent_id} must belong to run {run_id}",
                )
            for dep in deps:
                if dep not in status:
                    raise RpcError(
                        ErrorCode.INVALID_PARAMS,
                        f"Dependency task {dep} must belong to run {run_id}",
                    )
            ready = all(status[dep] == TaskStatus.COMPLETED for dep in deps)
            c.execute(
                "INSERT INTO tasks(id, run_id, parent_id, title, spec, status, deps, created_by,"
                " created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    tid,
                    run_id,
                    parent_id,
                    title,
                    spec,
                    (TaskStatus.READY if ready else TaskStatus.PENDING).value,
                    json.dumps(deps),
                    created_by,
                    now_ms(),
                ),
            )
            c.execute("UPDATE runs SET updated_at=? WHERE id=?", (now_ms(), run_id))
        return self.get_task(tid)

    def list_tasks(self, run_id: str | None, statuses: list[str] | None) -> list[Task]:
        q = "SELECT * FROM tasks WHERE 1=1"
        args: list[Any] = []
        if run_id:
            q += " AND run_id=?"
            args.append(run_id)
        if statuses:
            q += f" AND status IN ({','.join('?' * len(statuses))})"
            args += [_status(s).value for s in statuses]
        q += " ORDER BY created_at, rowid"
        return [_task(r) for r in self.conn.execute(q, args)]

    def unmet_dependencies(self, task: Task) -> list[str]:
        """orca: coordinator/dispatch/task-dispatch-refusal.ts (unmetTaskDependencies)."""
        if not task.deps:
            return []
        marks = ",".join("?" * len(task.deps))
        done = {
            r[0]
            for r in self.conn.execute(
                f"SELECT id FROM tasks WHERE status='completed' AND id IN ({marks})", task.deps
            )
        }
        return [d for d in task.deps if d not in done]

    def update_task(self, task_id: str, status: str | None, result: str | None) -> Task:
        """The coordinator sets a status. Any status may follow any other (that is how a failed
        Task is opened again), but never behind a worker that still runs.
        orca: db/tasks/task-status-transition.ts (updateTaskStatus)."""
        if status is None:
            if result is not None:
                raise RpcError(ErrorCode.INVALID_PARAMS, "--result requires --status.")
            raise RpcError(ErrorCode.INVALID_PARAMS, "Choose --status or --note (or --note-file).")
        to = _status(status)
        ends = to in (TaskStatus.COMPLETED, TaskStatus.FAILED)
        ended: list[str] = []
        with self.daemon.store.tx() as c:
            task = self.get_task(task_id)
            active = c.execute(
                "SELECT id FROM dispatch_contexts WHERE task_id=?"
                " AND status IN ('pending','dispatched') ORDER BY rowid DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            reopens = to == TaskStatus.DISPATCHED and task.status != TaskStatus.DISPATCHED
            working = self.supervised_dispatch(task_id) if ends or reopens else None
            if working is not None:
                raise self._task_refused(
                    f"Task {task_id} cannot move to {to.value} while supervised Dispatch {working}"
                    " is active; stop or settle its worker first.",
                    task,
                    working,
                    f"pepo orchestration worker-stop --dispatch {working}",
                )
            if to == TaskStatus.DISPATCHED and active is None:
                raise self._task_refused(
                    f"Task {task_id} cannot move to dispatched without an active Dispatch.", task
                )
            if active is not None and not ends and to != TaskStatus.DISPATCHED:
                raise self._task_refused(
                    f"Task {task_id} cannot move to {to.value} while Dispatch {active['id']} is"
                    " active.",
                    task,
                    active["id"],
                )
            if task.status == to and result is None:
                return task
            c.execute(
                "UPDATE tasks SET status=?, result=COALESCE(?, result), completed_at=? WHERE id=?",
                (to.value, result, now_ms() if ends else None, task_id),
            )
            if ends:
                ended = self.settle_assignments(task_id, to)
            if to == TaskStatus.COMPLETED:
                self._promote_dependents(task_id)
        for did in ended:
            self._publish_dispatch(did)
        return self.get_task(task_id)

    @staticmethod
    def _task_refused(
        message: str, task: Task, dispatch_id: str | None = None, next_: str | None = None
    ) -> RpcError:
        data = {"code": "task_not_startable", "task_id": task.id, "status": task.status.value}
        if dispatch_id:
            data["dispatch_id"] = dispatch_id
        if next_:
            data["next"] = next_
        return RpcError(ErrorCode.BAD_STATE, message, data)

    async def task_note(self, caller: str, task_id: str, note: str, *, has_status: bool) -> Task:
        """Passive progress from an active worker on its own Task: no status change, no wake.
        orca: tmp/orca/src/cli/specs/orchestration.ts:160-163 and task-handlers.ts:115-121.
        pepo has no dispatch_contexts.progress_note column, so the note is kept as a passive
        status message to the coordinator (stored delivered, like an unthreaded status)."""
        if has_status:
            raise RpcError(
                ErrorCode.INVALID_PARAMS,
                "--note is for passive worker updates and cannot be combined with --status.",
            )
        note = note.strip()
        if not note:
            raise RpcError(ErrorCode.INVALID_PARAMS, "--note is empty")
        if len(note) > NOTE_MAX:
            raise RpcError(
                ErrorCode.INVALID_PARAMS,
                f"--note is {len(note)} characters; the limit is {NOTE_MAX}.",
            )
        worker = self.worker_dispatch_of(caller, active_only=True)
        if worker is not None and not task_id:
            task_id = worker["task_id"]  # a worker omits --id, as orca's does
        if worker is None or worker["task_id"] != task_id:
            raise RpcError(
                ErrorCode.REFUSED,
                "--note records progress on your own active Dispatch; coordinators update"
                " --status with --id.",
            )
        await self.send(
            frm=caller,
            to=worker["creator_handle"] or "owner",
            subject=note,
            type=MessageType.STATUS.value,
            payload={"progress_note": True, "dispatch_id": worker["id"], "task_id": task_id},
        )
        self._publish_dispatch(worker["id"])
        return self.get_task(task_id)

    def _promote_dependents(self, task_id: str) -> None:
        """Pending Tasks that waited on `task_id` and have no unfinished dep left become ready.
        Called inside the transaction that completes it, so ready work cannot be stranded.
        orca: task-store.ts (promoteReadyTasks)."""
        run_id = self.get_task(task_id).run_id
        for t in self.list_tasks(run_id, ["pending"]):
            if task_id in t.deps and not self.unmet_dependencies(t):
                with self.daemon.store.tx() as c:
                    c.execute("UPDATE tasks SET status='ready' WHERE id=?", (t.id,))
