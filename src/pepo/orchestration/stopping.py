"""worker-stop and worker-abandon.

Port of tmp/orca/src/main/runtime/rpc/methods/orchestration/worker/worker-stop.ts with
stop/single-worker-stop.ts, worker-control.ts (worker-abandon) and
tmp/orca/src/main/runtime/orchestration/db/worker-dispatch/worker-dispatch-{stop,abandon}.ts.

Access: orca's worker-stop, -release, -keep-open and -abandon have no rule of their own, so any agent
of this pepo may call the last three; only a worker cannot abandon its own Dispatch (it reports
instead). worker-stop keeps pepo's older, narrower rule (_may_stop)."""

from __future__ import annotations

import logging
import sqlite3

from pepo.contracts.rpc import ErrorCode, RpcError, WorkerAbandoned, WorkerStopped
from pepo.contracts.status import WorkerState

from .closing import ClosingMixin
from .core import SETTLED_WORKER
from .text import CLI

log = logging.getLogger("pepo.orchestration")


class StoppingMixin(ClosingMixin):
    async def worker_stop(
        self, caller: str, dispatch_id: str, *, person: bool = False
    ) -> WorkerStopped:
        """Stop one worker, then the workers it started, and theirs. A settled worker stays as it
        is; its helpers still stop."""
        d = self._found(dispatch_id)
        if not self._may_stop(caller, d):
            raise RpcError(ErrorCode.REFUSED, "only the coordinator or the owner can stop it")
        res = await self._stop_one(dispatch_id, person=person)
        await self._stop_helpers(dispatch_id, res, {dispatch_id})
        return res

    def _may_stop(self, caller: str, d: sqlite3.Row) -> bool:
        """The owner, the Run's coordinator, and whoever started it, directly or through a worker
        of its own."""
        if caller == "owner" or caller == self.get_run(d["run_id"]).coordinator_handle:
            return True
        seen: set[str] = set()
        row: sqlite3.Row | None = d
        while row is not None and row["id"] not in seen:
            seen.add(row["id"])
            if caller == row["creator_handle"]:
                return True
            row = self.worker_dispatch_of(row["creator_handle"] or "")
        return False

    def _refuse_own(self, caller: str, d: sqlite3.Row) -> None:
        # orca: worker-control.ts workerAbandon
        if caller != "owner" and caller == d["assignee_handle"] and self._is_active(d):
            raise RpcError(
                ErrorCode.REFUSED,
                f"You cannot abandon Dispatch {d['id']} while you are working it. Report to its"
                " coordinator instead. No effects were applied.",
            )

    async def _stop_one(self, dispatch_id: str, *, person: bool) -> WorkerStopped:
        self._refuse_while_kept(self._found(dispatch_id), person)
        if self._found(dispatch_id)["worker_state"] == WorkerState.STARTING:
            self._stop_wanted.add(dispatch_id)  # its start ends itself before the agent opens
        try:
            async with self._life_lock(dispatch_id):
                d = self._found(dispatch_id)
                self._refuse_while_kept(d, person)
                if not d["supervised"]:
                    return self._stop_unsupervised(d)
                if d["worker_state"] in SETTLED_WORKER:
                    return self._stop_settled(d)
                return await self._stop_running(d)
        finally:
            self._stop_wanted.discard(dispatch_id)

    def _refuse_while_kept(self, d: sqlite3.Row, person: bool) -> None:
        # orca: worker-terminal-user-keep.ts refuseStopWhileKeptOpen
        # a settled worker is not stopped in any case: worker-release answers for its terminal
        if self._kept_by_user(d) and not person and d["worker_state"] not in SETTLED_WORKER:
            raise RpcError(
                ErrorCode.REFUSED,
                f"The user chose Keep open for Dispatch {d['id']}, so it was not stopped. Only the"
                " user can stop it.",
                {"kept_open": True, "dispatch_id": d["id"]},
            )

    def _stop_unsupervised(self, d: sqlite3.Row) -> WorkerStopped:
        # orca: stop/single-worker-stop.ts contextOnlyStopWarning
        if not self._is_active(d):
            return WorkerStopped(
                dispatch_id=d["id"],
                warnings=[f"Dispatch was already {d['status']}; no terminal process changed."],
            )
        self.settle_stopped(d["id"])  # type: ignore[attr-defined]
        self.close_approvals(d["id"])  # type: ignore[attr-defined]
        self._publish_dispatch(d["id"])
        return WorkerStopped(
            dispatch_id=d["id"],
            state=WorkerState.STOPPED,
            warnings=[
                "The assignment was stopped without closing its unsupervised terminal process."
            ],
        )

    def _stop_settled(self, d: sqlite3.Row) -> WorkerStopped:
        """Already settled: nothing is stopped, and worker-release is what closes its agent.
        orca: db/worker-dispatch/worker-dispatch-stop.ts:84-87 (already_settled)."""
        res = WorkerStopped(dispatch_id=d["id"], state=d["worker_state"])
        if self._holds_agent(d):
            res.warnings.append(f"The worker was already {d['worker_state']}; nothing was stopped.")
            res.next = f"{CLI} orchestration worker-release --dispatch {d['id']}"
        return res

    async def _stop_running(self, d: sqlite3.Row) -> WorkerStopped:
        did = d["id"]
        if not d["owns_terminal"]:
            return self._stop_unknown(
                did, "The worker terminal is borrowed; no terminal was closed."
            )
        ref = self.ref_for_dispatch(did)
        self._set_worker(did, WorkerState.STOPPING)
        self._publish_dispatch(did)
        self.close_approvals(did)  # type: ignore[attr-defined]
        status = "already_closed"
        if ref is not None and d["agent_session_id"]:
            backend = self.backends.of(ref)
            try:
                status = await getattr(backend, "stop_turn", backend.close)(ref)
            except Exception as e:
                log.warning("stopping worker %s failed", did, exc_info=not isinstance(e, RpcError))
                return self._stop_unknown(did, e.message if isinstance(e, RpcError) else str(e))
        now = self._dispatch_row(did)
        if now is None:  # reset deleted it meanwhile
            return WorkerStopped(dispatch_id=did, state=WorkerState.STOPPED)
        if status not in ("closed", "already_closed"):
            return self._stop_unknown(did, "pepo could not prove that its agent ended.")
        action = (
            "none"
            if status == "already_closed"
            else "interrupted_chat"
            if ref is not None and ref.mode == "chat"
            else "closed_agent_terminal"
        )
        if now["worker_state"] != WorkerState.STOPPING:
            # its report (or an abandon) settled it while the agent was closing: that stands
            self._mark_closed(did)
            return WorkerStopped(dispatch_id=did, state=now["worker_state"], process_action=action)
        self._settle_stop(did)
        await self._bounce_unread(did, "worker was stopped")
        return WorkerStopped(dispatch_id=did, state=WorkerState.STOPPED, process_action=action)

    def _settle_stop(self, did: str) -> None:
        self._set_worker(did, WorkerState.STOPPED, "stopped")
        self.settle_stopped(did)  # type: ignore[attr-defined]
        self.close_approvals(did)  # type: ignore[attr-defined]
        self._close_bot_work(None, "stopped", did)  # type: ignore[attr-defined]
        self._mark_closed(did)
        self._publish_dispatch(did)

    def _stop_unknown(self, did: str, why: str) -> WorkerStopped:
        """The stop was asked for, its outcome is not proven. The Dispatch stays open: it settles as
        stopped once its agent ends, or with worker-abandon."""
        d = self._dispatch_row(did)
        if d is not None and d["worker_state"] in SETTLED_WORKER:
            return WorkerStopped(dispatch_id=did, state=d["worker_state"], warnings=[why])
        self._set_worker(did, WorkerState.STOP_UNKNOWN, why)
        self._publish_dispatch(did)
        return WorkerStopped(
            dispatch_id=did,
            state=WorkerState.STOP_UNKNOWN,
            warnings=[why],
            next=f"{CLI} orchestration worker-show --dispatch {did}, then worker-stop again, or"
            f" take the Task back with {CLI} orchestration worker-abandon --dispatch {did}",
        )

    async def _stop_helpers(self, creator_id: str, res: WorkerStopped, seen: set[str]) -> None:
        """Runs after the creator's own stop, holding no lock: a helper may share its creator's
        worker. A kept-open helper is reported, not stopped, and so are those under it."""
        creator = self._dispatch_row(creator_id)
        for did in self._helper_ids(creator) if creator is not None else []:
            if did in seen:
                continue
            seen.add(did)
            d = self._dispatch_row(did)
            if d is None:
                continue
            if self._is_active(d):
                try:
                    stopped = await self._stop_one(did, person=False)
                except RpcError as e:
                    if (e.data or {}).get("kept_open"):
                        res.kept_helpers.append(did)
                        self._list_under_kept(d, res, seen)
                        continue
                    res.warnings.append(f"Helper {did}: {e.message}")
                else:
                    if stopped.state == WorkerState.STOPPED:
                        res.helpers.append(did)
                    elif stopped.state == WorkerState.STOP_UNKNOWN:
                        why = "; ".join(stopped.warnings)
                        res.warnings.append(f"Helper {did} may still run: {why}")
            await self._stop_helpers(did, res, seen)

    def _list_under_kept(self, d: sqlite3.Row, res: WorkerStopped, seen: set[str]) -> None:
        for did in self._helper_ids(d):
            if did in seen:
                continue
            seen.add(did)
            h = self._dispatch_row(did)
            if h is None:
                continue
            if self._is_active(h):
                res.kept_helpers.append(did)
            self._list_under_kept(h, res, seen)

    async def worker_abandon(self, caller: str, dispatch_id: str) -> WorkerAbandoned:
        """Take the Task back from a worker whose state nobody knows. No process is touched, and it
        waits for no lock: that is the point of it."""
        d = self._found(dispatch_id)
        self._refuse_own(caller, d)
        if not d["supervised"]:
            active = self._is_active(d)
            if active:
                self.settle_stopped(dispatch_id, "abandoned")  # type: ignore[attr-defined]
                self.close_approvals(dispatch_id)  # type: ignore[attr-defined]
                self._publish_dispatch(dispatch_id)
            return WorkerAbandoned(
                dispatch_id=dispatch_id,
                state=WorkerState.ABANDONED,
                warnings=[
                    "The assignment was abandoned; its unsupervised terminal process was retained."
                    if active
                    else f"Dispatch was already {d['status']}; no state or process changed."
                ],
            )
        state = d["worker_state"]
        if state == WorkerState.STOPPING and self._life_lock(dispatch_id).locked():
            raise RpcError(
                ErrorCode.BAD_STATE,
                f"Dispatch {dispatch_id} is stopping; wait for worker-stop to settle before"
                " abandoning.",
            )
        if state in SETTLED_WORKER:
            return WorkerAbandoned(
                dispatch_id=dispatch_id,
                state=state,
                warnings=[
                    f"The worker was already {state}; its terminal was left open and no process"
                    " changed."
                ],
            )
        # an unknown start's or stop's diagnostic stays readable beside the attribution
        why = " ".join(x for x in (d["last_error"], f"Abandoned by {caller}.") if x)
        self._set_worker(dispatch_id, WorkerState.ABANDONED, why)
        self.settle_stopped(dispatch_id, "abandoned")  # type: ignore[attr-defined]
        self.close_approvals(dispatch_id)  # type: ignore[attr-defined]
        if d["owns_terminal"] and d["agent_session_id"]:
            # handed back instead of closed, by the same rule as worker-keep-open
            self._keep(d, "coordinator")
        self._close_bot_work(None, "stopped", dispatch_id)  # type: ignore[attr-defined]
        self._publish_dispatch(dispatch_id)
        return WorkerAbandoned(
            dispatch_id=dispatch_id,
            state=WorkerState.ABANDONED,
            warnings=["Possibly-live resources were retained; no process was stopped or deleted."],
        )
