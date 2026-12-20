"""Closing a finished worker: the two-minute clock, worker-keep-open and worker-release.

Port of tmp/orca/src/main/runtime/orchestration/db/worker-terminal/worker-terminal-auto-release.ts,
worker-terminal-user-keep.ts, terminal-authority/release/worker-auto-release-activity.ts and
tmp/orca/src/main/runtime/rpc/methods/orchestration/worker/{worker-release,worker-keep-open}.ts with
release/*. The worktree is never touched.

auto_close_at is the clock: set while a finished worker rests, NULL while it works again (it starts
afresh at the next rest), is kept open, is closed, or has handed its agent on. The row is the truth
and survives a restart; the timers only wake it up. release_state: NULL -> 'pending' (a close was
committed) -> 'released', or 'unknown' when the exit could not be proven."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from typing import Any

from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import ErrorCode, RpcError, WorkerReleased
from pepo.contracts.runtime import DaemonContext

from .core import SETTLED_WORKER, _as_dict
from .text import CLI
from .worker_records import RELEASABLE_WORKER, WorkerRecords

log = logging.getLogger("pepo.orchestration")

# orca: shared/orchestration/workers/worker-auto-close.ts WORKER_AUTO_CLOSE_GRACE_MS
AUTO_CLOSE_S = 120.0
ENV_AUTO_CLOSE_S = "PEPO_WORKER_AUTO_CLOSE_S"  # tests shorten the two minutes


def _auto_close_default() -> float:
    try:
        return max(0.0, float(os.environ.get(ENV_AUTO_CLOSE_S, "") or AUTO_CLOSE_S))
    except ValueError:
        return AUTO_CLOSE_S


class ClosingMixin(WorkerRecords):
    def __init__(self, daemon: DaemonContext):
        super().__init__(daemon)
        self.auto_close_s = _auto_close_default()

    # ------------------------------------------------------------------ the clock

    def _holds_agent(self, d: sqlite3.Row) -> bool:
        """This Dispatch still has its agent, and pepo may close it."""
        return bool(
            d["supervised"]
            and d["owns_terminal"]
            and d["agent_session_id"]
            and d["release_state"] is None
            and d["closed_at"] is None
            and not self._agent_ended(d)
            and self._next_dispatch(d) is None
        )

    def _closes_itself(self, d: sqlite3.Row) -> bool:
        """The clock may run for it. A row older than start_options was started before finished
        workers closed, so nobody was told: it stays open."""
        if (
            d["worker_state"] not in RELEASABLE_WORKER
            or d["keep_open"]
            or d["start_options"] is None
            or not self.settings.worker_auto_close
            or not self._holds_agent(d)
        ):
            return False
        ref = self.ref_for_dispatch(d["id"])
        return ref is not None and getattr(self.backends.of(ref), "auto_close", False)

    def _update_clock(self, dispatch_id: str) -> None:
        """Make the clock say what the worker does now. Synchronous; call it after any change."""
        d = self._dispatch_row(dispatch_id)
        if d is None or not d["supervised"]:
            self._cancel_clock(dispatch_id)
            return
        if d["release_state"] == "pending":
            # a chat's close waits for its turn to end. One under way holds the lock, and then
            # nothing is pending any more when this gets it
            if not self._in_turn(d):
                self._spawn(self._finish_release(dispatch_id))
            return
        if not self._closes_itself(d) or self._in_turn(d):
            self._stop_clock(d)
            return
        if d["auto_close_at"] is None:
            at = now_ms() + int(self.auto_close_s * 1000)
            self._update_worker(dispatch_id, auto_close_at=at)
            self._arm_clock(dispatch_id, at)
            self._publish_dispatch(dispatch_id)
        elif dispatch_id not in self._close_timers:
            self._arm_clock(dispatch_id, d["auto_close_at"])

    def _arm_clock(self, dispatch_id: str, at: int) -> None:
        self._cancel_clock(dispatch_id)

        def due() -> None:
            self._close_timers.pop(dispatch_id, None)
            if not self._closed:
                self._spawn(self._auto_close(dispatch_id))

        self._close_timers[dispatch_id] = asyncio.get_running_loop().call_later(
            max(0.0, (at - now_ms()) / 1000), due
        )

    def _cancel_clock(self, dispatch_id: str) -> None:
        h = self._close_timers.pop(dispatch_id, None)
        if h is not None:
            h.cancel()

    def _stop_clock(self, d: sqlite3.Row) -> None:
        self._cancel_clock(d["id"])
        if d["auto_close_at"] is not None:
            self._update_worker(d["id"], auto_close_at=None)
            self._publish_dispatch(d["id"])

    def _clocks(self) -> list[str]:
        """Settled workers whose agent pepo may still have to close."""
        return [
            r[0]
            for r in self.conn.execute(
                "SELECT wd.dispatch_id FROM worker_dispatches wd JOIN agent_sessions a"
                " ON a.id = wd.agent_session_id WHERE a.ended_at IS NULL AND wd.closed_at IS NULL"
                f" AND wd.state IN ({','.join('?' * len(SETTLED_WORKER))})",
                SETTLED_WORKER,
            )
        ]

    def _settings_changed(self, topic: str, data: Any) -> None:
        """worker_auto_close off stops every clock at once; on starts them for workers at rest."""
        if self._closed or "settings" not in _as_dict(data):
            return
        for did in self._clocks():
            self._update_clock(did)

    async def _auto_close(self, dispatch_id: str) -> None:
        """The clock ran out. Everything is read again under the worker's lock: a follow-up, Keep
        open, a turn or the setting may have come first, and then nothing closes."""
        async with self._life_lock(dispatch_id):
            d = self._dispatch_row(dispatch_id)
            if d is None:
                return
            at = d["auto_close_at"]
            if at is None or not self._closes_itself(d) or self._in_turn(d) or at > now_ms() + 20:
                self._update_clock(dispatch_id)
                return
            res = await self._close_worker(d, automatic=True)
            if res.state == "release_unknown":
                log.warning("worker %s did not close: %s", dispatch_id, "; ".join(res.warnings))

    # ------------------------------------------------------------------ one close

    def _mark_closed(self, dispatch_id: str) -> None:
        """Its agent is gone, whoever ended it."""
        self._cancel_clock(dispatch_id)
        d = self._dispatch_row(dispatch_id)
        if d is None or not d["supervised"] or d["release_state"] == "released":
            return
        self._update_worker(
            dispatch_id,
            release_state="released",
            closed_at=d["closed_at"] or now_ms(),
            auto_close_at=None,
        )
        self._publish_dispatch(dispatch_id)

    async def _close_worker(self, d: sqlite3.Row, *, automatic: bool = False) -> WorkerReleased:
        """Close the agent of one settled worker. The caller holds its life lock and checked that
        this Dispatch holds the agent; no await stands between that check and the commit here."""
        did = d["id"]
        ref = self.ref_for_dispatch(did)
        if ref is None:
            self._mark_closed(did)
            return WorkerReleased(dispatch_id=did, state="released")
        self._cancel_clock(did)
        self._update_worker(did, release_state="pending", auto_close_at=None)
        self._publish_dispatch(did)
        why: str | None = None
        try:
            status = await self.backends.of(ref).close(ref)
        except Exception as e:
            log.warning("closing worker %s failed", did, exc_info=not isinstance(e, RpcError))
            status, why = "unknown", e.message if isinstance(e, RpcError) else str(e)
        now = self._dispatch_row(did)
        if now is None or now["release_state"] == "released" or status.endswith("closed"):
            self._mark_closed(did)  # its own exit may have settled it first
            action = "none" if status == "already_closed" else self._close_action(ref)
            return WorkerReleased(dispatch_id=did, state="released", process_action=action)
        if why is None and ref.mode == "chat":
            # a turn runs in it, so nothing was closed
            if automatic:
                self._update_worker(did, release_state=None)
                self._publish_dispatch(did)
                self._update_clock(did)
            return WorkerReleased(
                dispatch_id=did,
                state="release_pending",
                warnings=["Its chat is in a turn; pepo closes it when the turn ends."],
            )
        self._update_worker(did, release_state="unknown")
        self._publish_dispatch(did)
        return WorkerReleased(
            dispatch_id=did,
            state="release_unknown",
            warnings=[why or "pepo could not prove that its agent ended."],
            next=self._unknown_recovery(did),
        )

    @staticmethod
    def _close_action(ref: Any) -> Any:
        return "released_chat" if ref.mode == "chat" else "closed_agent_terminal"

    @staticmethod
    def _unknown_recovery(dispatch_id: str) -> str:
        # orca: worker/release/worker-release-unknown-recovery.ts
        return (
            f"Inspect with: {CLI} orchestration worker-show --dispatch {dispatch_id}, then retry"
            " worker-release. Never substitute a broad terminal close."
        )

    async def _finish_release(self, dispatch_id: str) -> None:
        """A committed close that had to wait, or that a daemon stop cut."""
        async with self._life_lock(dispatch_id):
            d = self._dispatch_row(dispatch_id)
            if d is None or d["release_state"] != "pending" or self._in_turn(d):
                return
            if self._next_dispatch(d) is not None:
                self._update_worker(dispatch_id, release_state=None)  # handed on, not closed
                return
            if self._agent_ended(d):
                self._mark_closed(dispatch_id)
                return
            await self._close_worker(d)

    # ------------------------------------------------------------------ commands

    def _unchanged(self, d: sqlite3.Row) -> WorkerReleased | None:
        """The answer for a worker neither command may change, or None."""
        did = d["id"]

        def held(reason: str, *warnings: str) -> WorkerReleased:
            return WorkerReleased(
                dispatch_id=did, state="retained", reason=reason, warnings=list(warnings)
            )

        if not d["supervised"]:
            return held("unsupervised")
        if d["release_state"] == "released":
            return WorkerReleased(dispatch_id=did, state="already_released")
        nxt = self._next_dispatch(d)
        if nxt is not None:
            latest = self._latest_dispatch(nxt)
            return held(
                "ownership_transferred",
                f"Dispatch {latest['id']} works in this worker's {d['mode'] or 'terminal'} now.",
            )
        if not d["agent_session_id"]:
            return held("no_owned_resource")
        if not d["owns_terminal"]:
            return held("borrowed")
        return None

    def _found(self, dispatch_id: str) -> sqlite3.Row:
        d = self._dispatch_row(dispatch_id)
        if d is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"dispatch not found: {dispatch_id}")
        return d

    async def worker_keep_open(
        self, caller: str, dispatch_id: str, *, person: bool = False
    ) -> WorkerReleased:
        """Neither pepo nor, when a person asked, the coordinator closes it. Also before it reports.
        It takes no lock: it wins until a close is committed (worker-terminal-user-keep.ts
        KEEPABLE_RESOURCE_SQL)."""
        d = self._found(dispatch_id)
        unchanged = self._unchanged(d)
        if unchanged is not None:
            return unchanged
        if d["release_state"] is not None:
            # orca: release/worker-terminal-resource-presentation.ts exposeWorkerRetainReceipt
            return WorkerReleased(
                dispatch_id=dispatch_id,
                state="release_unknown" if d["release_state"] == "unknown" else "release_pending",
                warnings=[
                    "Its release was already committed and could not be changed to retained;"
                    " inspect worker-show before taking further action."
                ],
            )
        self._keep(d, "user" if person else "coordinator")
        return WorkerReleased(dispatch_id=dispatch_id, state="retained", reason="user_requested")

    def _keep(self, d: sqlite3.Row, by: str) -> None:
        """by: "user" (a person), "coordinator", or "default" (a worker in its own new worktree)."""
        self._cancel_clock(d["id"])
        self._update_worker(d["id"], keep_open=1, auto_close_at=None)
        if not self._kept_by_user(d):
            self._set_options(d["id"], kept_by=by)
        self._publish_dispatch(d["id"])

    def _kept_by_user(self, d: sqlite3.Row) -> bool:
        """orca: isUserKeptWorkerTerminal. Only a person undoes it."""
        return bool(d["keep_open"]) and self._options(d).get("kept_by") == "user"

    async def worker_release(
        self, caller: str, dispatch_id: str, *, person: bool = False
    ) -> WorkerReleased:
        """Close a settled worker now. Port of worker-release.ts and requestWorkerTerminalRelease."""
        self._refuse_release_of_running(self._found(dispatch_id))
        async with self._life_lock(dispatch_id):
            d = self._found(dispatch_id)
            self._refuse_release_of_running(d)  # a follow-up never reopens this Dispatch
            unchanged = self._unchanged(d)
            if unchanged is not None:
                return unchanged
            if self._agent_ended(d):
                self._mark_closed(dispatch_id)
                return WorkerReleased(dispatch_id=dispatch_id, state="released")
            if d["worker_state"] not in RELEASABLE_WORKER:
                # stopped or abandoned and still running: pepo never proved what it is
                return WorkerReleased(
                    dispatch_id=dispatch_id, state="retained", reason="identity_unproven"
                )
            if self._kept_by_user(d) and not person:
                return WorkerReleased(
                    dispatch_id=dispatch_id,
                    state="retained",
                    reason="user_kept",
                    warnings=["The user chose Keep open for it. Only the user can close it."],
                )
            if d["keep_open"]:
                self._update_worker(dispatch_id, keep_open=0)
                self._set_options(dispatch_id, kept_by=None)
            return await self._close_worker(d)

    @staticmethod
    def _refuse_release_of_running(d: sqlite3.Row) -> None:
        if d["supervised"]:
            if d["worker_state"] not in SETTLED_WORKER:
                raise RpcError(
                    ErrorCode.BAD_STATE,
                    f"Dispatch {d['id']} is {d['worker_state']}; only a settled worker can release."
                    " Use worker-stop to cancel an active worker.",
                )
        elif d["status"] in ("pending", "dispatched"):
            raise RpcError(
                ErrorCode.BAD_STATE,
                f"Dispatch {d['id']} is {d['status']}; only a settled dispatch can release.",
            )
