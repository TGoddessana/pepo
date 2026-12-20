"""Runs: a goal, its coordinator and its home inbox. Who may act in a Run, and taking one over.
Port of tmp/orca/src/main/runtime/orchestration/db/runs/{run-create,run-lookup,run-binding,
run-coordinator-handover,worker-run-binding}.ts and .../rpc/methods/orchestration/runs/run-scope.ts.

orca gives every Run a mailbox (run:<id>) that whoever coordinates it reads. pepo's mail is always
addressed to a concrete handle, so run-use moves what that mailbox would hold: the Run's Dispatches
(their reports go to creator_handle), its unread mail and its open questions."""

from __future__ import annotations

import base64
import json
import logging
import sqlite3

from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.models import DecisionGate, Run, Task, WorkerView
from pepo.contracts.rpc import (
    ErrorCode,
    RpcError,
    RunCurrent,
    RunDetail,
    RunList,
    RunReceipt,
)

from .core import OrchestratorCore
from .delivery import PASSIVE_SQL as _PASSIVE

log = logging.getLogger("pepo.orchestration")

# orca: rpc/methods/orchestration/runs/run-scope.ts (COORDINATOR_RUN_REQUIRED)
COORDINATOR_RUN_REQUIRED = (
    "No Run is bound. A coordinator creates one with `pepo orchestration run-create`, or resumes"
    " its own with `pepo orchestration run-use --id <run_id>`."
)
# orca: db/runs/worker-run-binding.ts (WORKER_MAIL_ROUTE)
WORKER_MAIL_ROUTE = (
    "Your mail arrives through plain `pepo orchestration check`; report with"
    " `pepo orchestration send`."
)


def _encode_cursor(run: Run) -> str:
    raw = json.dumps({"created_at": run.created_at, "id": run.id}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(value: str) -> tuple[int, str]:
    """orca: db/run-list-cursor.ts:10-25."""
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        d = json.loads(raw)
        at, rid = d["created_at"], d["id"]
        if type(at) is not int or not isinstance(rid, str):
            raise ValueError("invalid cursor shape")
        return at, rid
    except (ValueError, KeyError, TypeError):
        raise RpcError(ErrorCode.INVALID_PARAMS, "The Run list cursor is invalid.") from None


def in_dependency_order(tasks: list[Task]) -> list[Task]:
    """Each Task after the Tasks it depends on, else as created. Unknown deps are ignored, and a
    cycle (which task-create cannot make) falls back to creation order."""
    ids = {t.id for t in tasks}
    out: list[Task] = []
    placed: set[str] = set()
    left = list(tasks)
    while left:
        ready = [t for t in left if all(d in placed or d not in ids for d in t.deps)] or left
        out += ready
        placed |= {t.id for t in ready}
        left = [t for t in left if t.id not in placed]
    return out


class RunsMixin(OrchestratorCore):
    # ------------------------------------------------------------------ who coordinates what

    def latest_run(self, coordinator: str) -> Run | None:
        """The coordinator's current Run: the one it bound last (run-create or run-use)."""
        row = self.conn.execute(
            "SELECT * FROM runs WHERE coordinator_handle=?"
            " ORDER BY COALESCE(bound_at, created_at) DESC, rowid DESC LIMIT 1",
            (coordinator,),
        ).fetchone()
        return Run.model_validate(dict(row)) if row else None

    def _delegated_dispatches(self, caller: str) -> list[sqlite3.Row]:
        """The caller's active Dispatches, newest first, without one it gave itself.
        orca: worker-run-binding.ts (findCallerWorkerDispatches)."""
        return self.conn.execute(
            "SELECT * FROM dispatch_contexts WHERE assignee_handle=?"
            " AND status IN ('pending','dispatched') AND creator_handle IS NOT assignee_handle"
            " ORDER BY rowid DESC",
            (caller,),
        ).fetchall()

    def _works_for_run(self, caller: str, run_id: str) -> sqlite3.Row | None:
        """The caller's own Dispatch when it is in this Run, or was started from work in it.
        pepo has no creator_dispatch_id: the parent is the Dispatch its creator worked then."""
        for own in self._delegated_dispatches(caller):
            row: sqlite3.Row | None = own
            visited: set[str] = set()
            while row is not None and row["id"] not in visited:
                if row["run_id"] == run_id:
                    return own
                visited.add(row["id"])
                row = self.conn.execute(
                    "SELECT * FROM dispatch_contexts WHERE assignee_handle=? AND created_at<=?"
                    " AND id<>? ORDER BY rowid DESC LIMIT 1",
                    (row["creator_handle"], row["created_at"], row["id"]),
                ).fetchone()
        return None

    def _worker_run_refusal(self, caller: str, run_id: str) -> RpcError | None:
        """A worker never coordinates its own Run or one its work descends from.
        orca: worker-run-binding.ts (workerRunBindingRefusal)."""
        own = self._works_for_run(caller, run_id)
        if own is None:
            return None
        role = (
            f"You work Dispatch {own['id']} in Run {run_id}, so you cannot coordinate that Run."
            if own["run_id"] == run_id
            else f"You work Dispatch {own['id']} in Run {own['run_id']}, which was started from"
            f" work in Run {run_id}, so you cannot coordinate Run {run_id}."
        )
        return RpcError(
            ErrorCode.REFUSED,
            f"{role} {WORKER_MAIL_ROUTE} No effects were applied.",
            {"code": "worker_cannot_coordinate_own_run", "dispatch_id": own["id"]},
        )

    def coordinated_run(self, caller: str, run_id: str) -> Run:
        """The Run, when the caller coordinates it; RpcError when not. The owner may act in every
        Run. orca: run-scope.ts (resolveRunScope with requireCurrentConsumer)."""
        run = self.get_run(run_id)
        if caller == "owner" or run.coordinator_handle == caller:
            return run
        refusal = self._worker_run_refusal(caller, run_id)
        if refusal is not None:
            raise refusal
        current = self.latest_run(caller)
        if current is not None:
            why = f"This caller is bound to Run {current.id}, not Run {run_id}. Nothing changed."
        elif run.coordinator_handle:
            why = (
                f"This caller is not bound to Run {run_id}, which is bound to"
                f" {run.coordinator_handle}. Nothing changed."
            )
        else:
            why = (
                f"This caller does not coordinate Run {run_id}, which has no coordinator now."
                " Nothing changed."
            )
        raise RpcError(
            ErrorCode.REFUSED,
            why,
            {
                "code": "consumer_fenced",
                "run_id": run_id,
                "next": f"pepo orchestration run-use --id {run_id}",
            },
        )

    def inspected_run(self, caller: str, run_id: str | None) -> Run | None:
        """Reads: a named Run is open to everyone; without one the caller reads its own. None for
        the owner, who then sees every Run. orca: run-access-rules.ts (inspectedRunAccess)."""
        if run_id is not None:
            return self.get_run(run_id)
        if caller == "owner":
            return None
        run = self.latest_run(caller)
        if run is not None:
            return run
        raise RpcError(
            ErrorCode.BAD_STATE,
            f"{self._unbound_next(caller)} No effects were applied.",
            {"code": "run_required"},
        )

    def _unbound_next(self, caller: str) -> str:
        """What a caller with no Run is told. orca: run-scope.ts (unboundCallerError)."""
        worked = self._delegated_dispatches(caller)
        if not worked:
            return COORDINATOR_RUN_REQUIRED
        d = worked[0]
        return (
            f"You work Dispatch {d['id']} in Run {d['run_id']} and are not bound to a Run."
            f" {WORKER_MAIL_ROUTE}"
        )

    # ------------------------------------------------------------------ create, current, use

    def create_run(self, objective: str, coordinator: str | None) -> Run:
        """A new Run, bound to its coordinator; the Runs it already coordinates stay its own."""
        rid = new_id("run")
        at = now_ms()
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT INTO runs(id, objective, coordinator_handle, created_at, updated_at,"
                " bound_at) VALUES (?,?,?,?,?,?)",
                (rid, objective, coordinator, at, at, at),
            )
        return self.get_run(rid)

    def current_run(self, caller: str) -> RunCurrent:
        run = self.latest_run(caller)
        if run is None:
            return RunCurrent(run=None, next=self._unbound_next(caller))
        # orca: worker-run-binding.ts (boundRunWorkerNext)
        worked = next(
            (d for d in self._delegated_dispatches(caller) if d["run_id"] != run.id), None
        )
        if worked is None:
            return RunCurrent(run=run)
        return RunCurrent(
            run=run,
            next=f"You work Dispatch {worked['id']} in Run {worked['run_id']}. {WORKER_MAIL_ROUTE}"
            f" Only if you no longer coordinate Run {run.id}: read your mail first, because unread"
            " mail moves with that Run, then have a terminal that coordinates no other Run run"
            f" `pepo orchestration run-use --id {run.id}`, since run-use unbinds any others it"
            " holds. Its history stays.",
        )

    def use_run(self, caller: str, run_id: str) -> RunReceipt:
        """Coordinate a Run from here on. orca: run-binding.ts (bindRun): the caller keeps only
        this Run, and whatever its former coordinator was still to read is the caller's now."""
        moved: list[str] = []
        mail: dict[str, list[str]] = {}
        with self.daemon.store.tx() as c:
            run = self.get_run(run_id)
            former = run.coordinator_handle
            if former != caller:
                refusal = self._worker_run_refusal(caller, run_id)
                if refusal is not None:
                    raise refusal
            at = now_ms()
            # The Runs it held before have no coordinator now. Their workers still report to the
            # caller (creator_handle), since no one else would read it, until someone takes them.
            c.execute(
                "UPDATE runs SET coordinator_handle=NULL, updated_at=?"
                " WHERE coordinator_handle=? AND id<>?",
                (at, caller, run_id),
            )
            c.execute(
                "UPDATE runs SET coordinator_handle=?, bound_at=?, updated_at=? WHERE id=?",
                (caller, at, at, run_id),
            )
            if former != caller:
                moved, mail = self._hand_run_over(c, run_id, former, caller)
        for did in moved:
            self._publish_dispatch(did)
        if mail:
            self._spawn(self._deliver_moved(mail, caller))
        return RunReceipt.model_validate(self.get_run(run_id).model_dump())

    def _hand_run_over(
        self, c: sqlite3.Connection, run_id: str, former: str | None, new: str
    ) -> tuple[list[str], dict[str, list[str]]]:
        """Point the Run's Dispatches and unread mail at `new`. A helper of a worker that still
        runs keeps reporting to that worker (orca: reports/dispatch-report-mailbox.ts).
        Returns the moved Dispatch ids, and the moved mail `new` is to be woken for, by its old
        handle."""
        working = {
            r[0]
            for r in c.execute(
                "SELECT assignee_handle FROM dispatch_contexts WHERE run_id=?"
                " AND status IN ('pending','dispatched') AND assignee_handle IS NOT NULL"
                " AND creator_handle IS NOT assignee_handle",
                (run_id,),
            )
        }
        rows = c.execute(
            "SELECT id, creator_handle FROM dispatch_contexts WHERE run_id=?"
            " AND creator_handle IS NOT ? AND assignee_handle IS NOT ? ORDER BY rowid",
            (run_id, new, new),
        ).fetchall()
        moved = [r for r in rows if r["creator_handle"] not in working]
        for r in moved:
            c.execute("UPDATE dispatch_contexts SET creator_handle=? WHERE id=?", (new, r["id"]))
        mail: dict[str, list[str]] = {}
        for old in {former, *(r["creator_handle"] for r in moved)} - {None, new} - working:
            # A terminal was only told that mail waits; a chat got each delivered message whole.
            # An open question moves in any case: it must reach whoever can answer it.
            told = old.startswith("terminal:") or old == "owner"
            found = c.execute(
                f"SELECT id, {_PASSIVE} AS passive FROM messages WHERE run_id=? AND to_handle=?"
                f" AND from_handle<>? AND (read=0 AND (? OR delivered_at IS NULL OR {_PASSIVE})"
                " OR id IN (SELECT id FROM decision_gates WHERE kind='ask' AND status='pending'))",
                (run_id, old, new, told),
            ).fetchall()
            for m in found:
                c.execute(
                    "UPDATE messages SET to_handle=?, read=0,"
                    " delivered_at=CASE WHEN ? THEN delivered_at END WHERE id=?",
                    (new, m["passive"], m["id"]),
                )
            news = [m["id"] for m in found if not m["passive"]]
            if news:
                mail[old] = news
        return [r["id"] for r in moved], mail

    async def _deliver_moved(self, mail: dict[str, list[str]], new: str) -> None:
        for old, ids in mail.items():
            lock = self._locks.get(old)
            if lock is None or not lock.locked():
                continue
            # The former coordinator is being woken for this mail right now, and that will mark it
            # delivered: wait for it, then undo the mark.
            async with lock:
                with self.daemon.store.tx() as c:
                    c.execute(
                        "UPDATE messages SET delivered_at=NULL WHERE to_handle=? AND read=0"
                        f" AND id IN ({','.join('?' * len(ids))})",
                        (new, *ids),
                    )
        await self.deliver(new)

    # ------------------------------------------------------------------ list, show

    def list_runs(self, limit: int, cursor: str | None) -> RunList:
        """Newest first. orca: run-lookup.ts (listRuns)."""
        q, args = "SELECT * FROM runs", []
        if cursor:
            q += " WHERE (created_at, id) < (?, ?)"
            args += _decode_cursor(cursor)
        q += " ORDER BY created_at DESC, id DESC LIMIT ?"
        rows = self.conn.execute(q, (*args, limit + 1)).fetchall()
        runs = [Run.model_validate(dict(r)) for r in rows[:limit]]
        after = _encode_cursor(runs[-1]) if len(rows) > limit else None
        return RunList(
            runs=runs,
            next_cursor=after,
            next=f"More Runs: pepo orchestration run-list --cursor {after}" if after else None,
        )

    def show_run(self, run_id: str) -> RunDetail:
        run = self.get_run(run_id)
        tasks = in_dependency_order(self.list_tasks(run_id, None))
        by_id = {t.id: t for t in tasks}
        return RunDetail(
            run=run,
            tasks=tasks,
            workers=[self._view(d, by_id) for d in self.list_dispatches(run_id=run_id)],
            gates=self._gates_of(run_id=run_id),
        )

    def _view(self, d, tasks: dict[str, Task]) -> WorkerView:
        try:
            return self.worker_view(d.id)
        except RpcError as e:  # one worker that cannot be observed must not hide the Run
            log.debug("worker view of %s: %s", d.id, e.message)
        t = tasks.get(d.task_id)
        return WorkerView(
            dispatch=d,
            task_title=t.title if t else None,
            task_status=t.status if t else None,
            result=t.result if t else None,
        )

    def _gates_of(self, **where: str | None) -> list[DecisionGate]:
        """gate-create's rows only; a worker's questions are kind "ask" in the same table."""
        q, args = "SELECT * FROM decision_gates WHERE kind='gate'", []
        for col, val in where.items():
            if val is not None:
                q += f" AND {col}=?"
                args.append(val)
        rows = self.conn.execute(q + " ORDER BY created_at, rowid", args).fetchall()
        return [_gate(r) for r in rows]


def _gate(row: sqlite3.Row) -> DecisionGate:
    d = dict(row)
    d["options"] = json.loads(d["options"] or "[]")
    return DecisionGate.model_validate(d)
