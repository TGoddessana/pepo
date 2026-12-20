"""What lane B's modules share about one worker: its saved start options, its line of Dispatches,
the lock that serializes everything that may start, close or move its agent, and its helpers.

One worker is one agent and its conversation. It may run many Dispatches: each follow-up and each
`worker-start --terminal` continues it (orca: db/dispatch-context/worker-follow-up-lineage.ts). The
newest Dispatch of the line holds the agent; an earlier one has handed it on."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Callable, Iterable
from typing import Any

from pepo.contracts.ids import now_ms
from pepo.contracts.models import Message, Task
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import DaemonContext
from pepo.contracts.status import MessageType

from . import text
from .core import ACTIVE_DISPATCH, OrchestratorCore
from .delivery import PASSIVE_SQL

log = logging.getLogger("pepo.orchestration")

# orca: terminal-authority/release/worker-terminal-ownership.ts, WORKER_RELEASABLE_STATES
RELEASABLE_WORKER = ("succeeded", "failed")
STOP_REQUESTED = ("stopping", "stop_unknown")
# a turn waiting on the user has not finished (worker-auto-release-activity.ts terminalPhaseInTurn)
IN_TURN = ("working", "waiting", "blocked")
# orca: db/dispatch-context/worker-follow-up-plan.ts FOLLOW_UP_MESSAGE_TYPES
FOLLOW_UP_TYPES = ("status", "dispatch", "handoff")
# per start, never carried on to the next Dispatch of the same worker
_OWN_OPTIONS = (
    "creator_dispatch",
    "depth",
    "for_message",
    "restart_resumed",
    "restart_cut",
    "brief_unconfirmed",
    "worktree",
)


class WorkerRecords(OrchestratorCore):
    NESTED_DEPTH_DEFAULT = 4  # orca: NESTED_WORKER_MAX_DEPTH_DEFAULT

    @property
    def max_worker_depth(self) -> int:
        """settings.json nested_worker_max_depth (Settings > Orchestration "Nested worker depth",
        1..10), read on each use. orca: OrchestrationHostWorkerSettings.tsx:46-104."""
        from pepo.settings import load_settings

        value = load_settings(self.daemon.paths).get("nested_worker_max_depth")
        if isinstance(value, int) and not isinstance(value, bool):
            return min(10, max(1, value))
        return self.NESTED_DEPTH_DEFAULT

    def __init__(self, daemon: DaemonContext):
        super().__init__(daemon)
        self._life: dict[str, asyncio.Lock] = {}  # worker key -> see _life_lock
        self._close_timers: dict[str, asyncio.TimerHandle] = {}  # dispatch id -> auto close
        self._other_timers: set[asyncio.TimerHandle] = set()
        self._stop_wanted: set[str] = set()  # stop asked while its start still runs
        self._resuming: set[str] = set()  # handles of workers a restart cut, until handled
        self._quiet: dict[str, int] = {}  # cut chats left alone after a restart -> newest mail then
        self._turn_began: dict[str, int] = {}  # agent session -> when its running turn began

    async def shutdown(self) -> None:
        for h in [*self._close_timers.values(), *self._other_timers]:
            h.cancel()
        self._close_timers.clear()
        self._other_timers.clear()
        await super().shutdown()

    def _later(self, delay_s: float, fn: Callable[[], Any]) -> None:
        """Run `fn` once after a delay. orch.idle() does not wait for it."""
        handle: asyncio.TimerHandle

        def run() -> None:
            self._other_timers.discard(handle)
            if not self._closed:
                fn()

        handle = asyncio.get_running_loop().call_later(delay_s, run)
        self._other_timers.add(handle)

    # ------------------------------------------------------------------ start options

    @staticmethod
    def _options(d: sqlite3.Row | None) -> dict[str, Any]:
        """worker_dispatches.start_options: {agent, mode, model, effort, permission_mode, worktree
        ("new" | "existing"), worker, creator_dispatch, kept_by, for_message, restart_resumed,
        restart_cut}."""
        raw = d["start_options"] if d is not None else None
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def _set_options(self, dispatch_id: str, **changes: Any) -> None:
        d = self._dispatch_row(dispatch_id)
        if d is None or not d["supervised"]:
            return
        opts = {k: v for k, v in {**self._options(d), **changes}.items() if v is not None}
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE worker_dispatches SET start_options=? WHERE dispatch_id=?",
                (json.dumps(opts, ensure_ascii=False), dispatch_id),
            )

    def _carried_options(self, d: sqlite3.Row) -> dict[str, Any]:
        """The options the same worker's next Dispatch starts with."""
        opts = {k: v for k, v in self._options(d).items() if k not in _OWN_OPTIONS}
        opts["worker"] = self._worker_key(d["id"])
        return opts

    # ------------------------------------------------------------------ the line of one worker

    def _worker_key(self, dispatch_id: str) -> str:
        """Names the worker for its lock. Saved at the start, so it never changes while a handle
        moves; older rows fall back to the root of their follow-up chain."""
        seen: set[str] = set()
        did = dispatch_id
        while did not in seen:
            seen.add(did)
            d = self._dispatch_row(did)
            if d is None:
                break
            key = self._options(d).get("worker")
            if isinstance(key, str) and key:
                return key
            if not d["follow_up_of"]:
                break
            did = d["follow_up_of"]
        return did

    def _life_lock(self, dispatch_id: str) -> asyncio.Lock:
        """Held by everything that starts, gives work to, moves, closes or stops this worker's
        agent, so two of them never act on it at once. Never take a second one while holding it."""
        return self._life.setdefault(self._worker_key(dispatch_id), asyncio.Lock())

    def _next_dispatch(self, d: sqlite3.Row) -> sqlite3.Row | None:
        """The Dispatch that took this one's worker over: its follow-up, or newer work given to
        the same terminal or chat."""
        row = self.conn.execute(
            "SELECT id FROM dispatch_contexts WHERE follow_up_of=? ORDER BY rowid DESC LIMIT 1",
            (d["id"],),
        ).fetchone()
        if row is None and d["assignee_handle"]:
            row = self.conn.execute(
                "SELECT id FROM dispatch_contexts WHERE assignee_handle=? AND rowid >"
                " (SELECT rowid FROM dispatch_contexts WHERE id=?) ORDER BY rowid DESC LIMIT 1",
                (d["assignee_handle"], d["id"]),
            ).fetchone()
        return self._dispatch_row(row[0]) if row is not None else None

    def _latest_dispatch(self, d: sqlite3.Row) -> sqlite3.Row:
        """The worker's newest Dispatch, from any Dispatch it ran."""
        seen = {d["id"]}
        while True:
            nxt = self._next_dispatch(d)
            if nxt is None or nxt["id"] in seen:
                return d
            seen.add(nxt["id"])
            d = nxt

    def _line_back(self, d: sqlite3.Row) -> Iterable[sqlite3.Row]:
        """d, then each Dispatch it continues, newest first."""
        seen: set[str] = set()
        row: sqlite3.Row | None = d
        while row is not None and row["id"] not in seen:
            seen.add(row["id"])
            yield row
            row = self._dispatch_row(row["follow_up_of"]) if row["follow_up_of"] else None

    def _holder(self, d: sqlite3.Row) -> sqlite3.Row | None:
        """The nearest Dispatch back from d that got an agent (a follow-up that never started
        continues the one before it)."""
        return next((r for r in self._line_back(d) if r["agent_session_id"]), None)

    def _helper_ids(self, d: sqlite3.Row) -> list[str]:
        """Every Dispatch this one started, oldest first (orca: listHelperDispatchIds)."""
        rows = self.conn.execute(
            "SELECT dc.id, dc.created_at, dc.creator_handle, wd.start_options"
            " FROM dispatch_contexts dc LEFT JOIN worker_dispatches wd ON wd.dispatch_id=dc.id"
            " WHERE dc.id<>? AND (dc.creator_handle=? OR wd.start_options LIKE ?)"
            " ORDER BY dc.rowid",
            (d["id"], d["assignee_handle"], f'%"creator_dispatch": "{d["id"]}"%'),
        ).fetchall()
        nxt = self._next_dispatch(d)
        until = nxt["created_at"] if nxt is not None else None
        out = []
        for r in rows:
            creator = self._options(r).get("creator_dispatch")
            if creator:
                if creator == d["id"]:
                    out.append(r["id"])
            elif r["created_at"] >= d["created_at"] and (until is None or r["created_at"] < until):
                out.append(r["id"])  # no creator recorded: started while this one ran
        return out

    def _in_turn(self, d: sqlite3.Row) -> bool:
        """Its agent works, or waits on the user inside a turn."""
        a = self.conn.execute(
            "SELECT state, ended_at, chat_session_id FROM agent_sessions WHERE id=?",
            (d["agent_session_id"],),
        ).fetchone()
        if a is None or a["ended_at"] is not None:
            return False
        if a["state"] in IN_TURN:
            return True
        if not a["chat_session_id"]:
            return False
        c = self.conn.execute(
            "SELECT status FROM chat_sessions WHERE id=?", (a["chat_session_id"],)
        ).fetchone()
        return c is not None and c[0] in IN_TURN

    def _agent_ended(self, d: sqlite3.Row) -> bool:
        a = self.conn.execute(
            "SELECT ended_at FROM agent_sessions WHERE id=?", (d["agent_session_id"],)
        ).fetchone()
        return a is None or a["ended_at"] is not None

    def _depth(self, d: sqlite3.Row | None) -> int:
        """How deep this worker is: 1 is started by a root coordinator. None: the root itself."""
        depth = 0
        seen: set[str] = set()
        while d is not None and d["id"] not in seen:
            seen.add(d["id"])
            known = self._options(d).get("depth")
            if isinstance(known, int):
                return depth + known
            depth += 1
            by = self._options(d).get("creator_dispatch")
            if by:
                d = self._dispatch_row(by)
            elif d["creator_handle"] == d["assignee_handle"]:
                d = None  # a Task it gave itself
            else:  # the work its creator had when it started this one
                row = self.conn.execute(
                    "SELECT id FROM dispatch_contexts WHERE assignee_handle=? AND created_at<=?"
                    " AND id<>? ORDER BY rowid DESC LIMIT 1",
                    (d["creator_handle"], d["created_at"], d["id"]),
                ).fetchone()
                d = self._dispatch_row(row[0]) if row is not None else None
        return depth

    def _check_depth(self, creator: sqlite3.Row | None) -> int:
        """The depth of a worker this creator starts; refused past the limit, a backstop against
        loops of workers starting workers.
        orca: src/shared/orchestration/workers/nested-worker-depth.ts."""
        depth = self._depth(creator) + 1
        limit = self.max_worker_depth
        if depth > limit:
            raise RpcError(
                ErrorCode.REFUSED,
                f"Workers can nest at most {limit} {'level' if limit == 1 else 'levels'} deep, so"
                f" this worker can't start another (depth {depth}). Finish this task here.",
                {
                    "code": "nested_worker_depth_exceeded",
                    "effects_applied": False,
                    "next": "Finish the task here instead of starting another worker.",
                },
            )
        return depth

    def _brief_text(self, task: Task, did: str, *, chat: bool, unread: bool = False) -> str:
        """What a worker is told for this Dispatch."""
        return text.build_dispatch_preamble(
            task_id=task.id,
            dispatch_id=did,
            task_spec=task.spec,
            chat=chat,
            unread_mail=unread,
            helpers=self._depth(self._dispatch_row(did)) < self.max_worker_depth,
        )

    # ------------------------------------------------------------------ changes

    def _update_worker(self, dispatch_id: str, **fields: Any) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.daemon.store.tx() as c:
            c.execute(
                f"UPDATE worker_dispatches SET {cols}, updated_at=? WHERE dispatch_id=?",
                (*fields.values(), now_ms(), dispatch_id),
            )

    # ------------------------------------------------------------------ mail about a worker

    def _unread(self, d: sqlite3.Row, types: tuple[str, ...]) -> list[Message]:
        """Mail this worker never got. A chat is handed each message whole, so there it is mail
        not yet handed over; a terminal reads its mail itself."""
        handle = d["assignee_handle"]
        if not handle:
            return []
        q = "SELECT * FROM messages WHERE to_handle=? AND read=0"
        if handle.startswith("chat:"):
            q += " AND delivered_at IS NULL"
        q += (
            f" AND type IN ({','.join('?' * len(types))})"
            # the answer to its own question: a waiting `ask` returned it, and a worker that
            # finished without it has no more use for it
            " AND NOT EXISTS (SELECT 1 FROM decision_gates g WHERE g.kind='ask'"
            " AND g.id = messages.thread_id)"
            f" AND NOT {PASSIVE_SQL} ORDER BY seq"
        )
        return [self._msg(r) for r in self.conn.execute(q, (handle, *types))]

    async def _tell_coordinator(
        self, d: sqlite3.Row, subject: str, body: str, payload: dict[str, Any]
    ) -> Message:
        """An escalation pepo writes about a worker, from the worker's address."""
        to = d["creator_handle"] or "owner"
        msg = self._insert_message(  # type: ignore[attr-defined]
            frm=d["assignee_handle"] or f"dispatch:{d['id']}",
            to=to,
            subject=subject,
            body=body,
            mtype=MessageType.ESCALATION.value,
            priority="high",
            run_id=d["run_id"],
            payload={**payload, "dispatch_id": d["id"], "task_id": d["task_id"]},
            thread_id=None,
        )
        await self.deliver(to)  # type: ignore[attr-defined]
        return msg

    async def _escalate(
        self, d: sqlite3.Row, reason: str, last_output: str | None, **facts: Any
    ) -> None:
        # how the Dispatch ended decides what its coordinator can do next
        facts.setdefault("settled", (self._dispatch_row(d["id"]) or d)["status"])
        msg = await self._tell_coordinator(
            d,
            text.WORKER_STOP_SUBJECTS[reason],
            text.describe_stop(
                reason,
                task_id=d["task_id"],
                dispatch_id=d["id"],
                last_output=last_output,
                **facts,
            ),
            {"stopReason": reason},
        )
        log.info("worker %s: %s (%s)", d["id"], reason, msg.id)

    async def _bounce_unread(self, dispatch_id: str, why: str = "") -> None:
        """Mail queued for a worker that is gone: its coordinator hears it once (delivery.py). The
        mail stays, and the next follow-up takes it along."""
        d = self._dispatch_row(dispatch_id)
        if d is not None and d["assignee_handle"]:
            await self._bounce(d["assignee_handle"], "ended", why)

    async def _bounce(self, handle: str, kind: str, reason: str) -> None:
        """Not while the worker is being brought back: its mail moves with it, and a start that
        fails tells of it."""
        d = self.worker_dispatch_of(handle, active_only=True)
        if handle in self._resuming or (d is not None and d["worker_state"] == "starting"):
            return
        await super()._bounce(handle, kind, reason)  # type: ignore[misc]

    async def deliver(self, handle: str) -> int:
        """Mail to a worker the restart cut waits until it is back (restart.py), so that mail and
        the continue prompt never both start it."""
        if handle in self._resuming:
            return 0
        quiet = self._quiet.get(handle)
        if quiet is not None:
            # not continued after a restart (the setting is off): what it already held must not
            # start it. The next message does, and takes that along
            if all(m.seq <= quiet for m in self._pending(handle)):  # type: ignore[attr-defined]
                return 0
            del self._quiet[handle]
        return await super().deliver(handle)  # type: ignore[misc]

    def _is_active(self, d: sqlite3.Row) -> bool:
        return d["status"] in ACTIVE_DISPATCH
