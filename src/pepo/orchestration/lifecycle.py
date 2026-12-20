"""A started worker until it is gone: agent status, stops without a report, and what follows a
report. Closing (closing.py), worker-stop and -abandon (stopping.py) and the pass after a daemon
start (restart.py) are its bases."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from typing import Any

from pydantic import BaseModel

from pepo.contracts.ids import now_ms
from pepo.contracts.status import WorkerState

from .core import REPORT_TYPES, SETTLED_WORKER, _as_dict
from .restart import RestartMixin
from .worker_records import IN_TURN, STOP_REQUESTED

log = logging.getLogger("pepo.orchestration")

# A rest right after a follow-up's brief may still be the earlier work's turn ending: look again
REST_RECHECK_S = 5.0
# a terminal agent with no hook by then never reached its prompt (orca: worker-start's default
# readiness timeout, local-worker-start.ts `params.timeoutMs ?? 60_000`)
START_DEADLINE_S = 60.0
SCREEN_LINES = 20


class LifecycleMixin(RestartMixin):
    rest_recheck_s = REST_RECHECK_S
    start_deadline_s = START_DEADLINE_S

    def observe(self, topic: str, data: BaseModel | dict[str, Any]) -> None:
        """daemon.add_listener(["agent.status"]) (see rpc.setup); runs on the loop thread."""
        if topic != "agent.status" or self._closed:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        ev = _as_dict(data)
        agent = ev.get("agent") or {}
        if agent.get("id") and agent.get("state") == "working":
            # read now, before the turn sends mail: reports newer than this are this turn's
            row = self.conn.execute("SELECT MAX(seq) FROM messages").fetchone()
            self._turn_after.setdefault(agent["id"], row[0] or 0)
            self._turn_began.setdefault(agent["id"], now_ms())
        self._spawn(self._on_agent_status(agent, ev.get("transition")))

    def hook_chat(self) -> None:
        """Chat workers end turns through ChatService.on_turn_end (lane E)."""
        chat = self._svc("chat")
        if chat is None or self._chat_hooked:
            return
        self._chat_hooked = True
        with contextlib.suppress(Exception):
            chat.on_turn_end(self._on_chat_turn_end)

    def forget_dispatches(self, dispatch_ids: list[str]) -> None:
        """reset is about to delete these rows: drop their timers and in-memory state."""
        for did in dispatch_ids:
            self._cancel_clock(did)
            self._stop_wanted.discard(did)
        gone = set(dispatch_ids)
        self._escalated = {k for k in self._escalated if k[0].partition(":")[0] not in gone}
        for key in [k for k, lock in self._life.items() if k in gone and not lock.locked()]:
            del self._life[key]

    def on_worker_settled(self, dispatch_id: str) -> None:
        """A Dispatch was reported or failed (never a stop). Nothing is left to approve; its clock
        starts once its agent rests; mail it never read becomes its next Task."""
        self.close_approvals(dispatch_id)  # type: ignore[attr-defined]
        d = self._dispatch_row(dispatch_id)
        if d is None or not d["supervised"] or self._closed:
            return
        if d["agent_session_id"] and d["owns_terminal"] and self._agent_ended(d):
            self._mark_closed(dispatch_id)
            return
        self._update_clock(dispatch_id)
        if d["agent_session_id"] and not self._agent_ended(d):
            self._spawn(self._continue_unread_mail(dispatch_id))  # type: ignore[attr-defined]

    def _set_worker(self, dispatch_id: str, state: WorkerState, error: str | None = None) -> None:
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE worker_dispatches SET state=?, last_error=COALESCE(?, last_error),"
                " updated_at=? WHERE dispatch_id=?",
                (state.value, error, now_ms(), dispatch_id),
            )

    # ------------------------------------------------------------------ agent status

    def _dispatch_of_agent(self, sid: str) -> str | None:
        """The Dispatch an agent works: the newest that names it, since several follow each other in
        one terminal. Not found by handle: a follow-up holds its closed worker's old handle while
        its own agent opens. dispatching.py watches unsupervised workers."""
        row = self.conn.execute(
            "SELECT wd.dispatch_id FROM worker_dispatches wd JOIN dispatch_contexts dc"
            " ON dc.id = wd.dispatch_id WHERE wd.agent_session_id=?"
            " ORDER BY dc.status IN ('pending','dispatched') DESC, dc.rowid DESC LIMIT 1",
            (sid,),
        ).fetchone()
        return row[0] if row is not None else None

    async def _on_agent_status(self, a: dict[str, Any], transition: str | None) -> None:
        sid = a.get("id")
        if not sid:
            return
        tid = a.get("terminal_id")
        if tid:
            if a.get("state") == "working":
                self._awaiting.pop(tid, None)
            elif a.get("state") == "done" and a.get("ended_at") is None:
                self._awaiting.pop(tid, None)
                await self.deliver(f"terminal:{tid}")  # type: ignore[attr-defined]
        did = self._dispatch_of_agent(sid)
        if did is not None:
            await self._worker_status(did, a, transition)
            self._update_clock(did)  # suspended while it works again, afresh when it rests
        if a.get("state") != "working":
            self._turn_after.pop(sid, None)  # the turn is over
            self._turn_began.pop(sid, None)

    async def _worker_status(self, did: str, a: dict[str, Any], transition: str | None) -> None:
        d = self._dispatch_row(did)
        if d is None:
            return
        if a.get("ended_at"):
            await self._agent_gone(d, a.get("last_text"))
            return
        if d["worker_state"] in (*STOP_REQUESTED, WorkerState.STOPPED):
            return
        active = self._is_active(d)
        if active and d["worker_state"] == WorkerState.START_UNKNOWN:
            # a turn proves the start; at rest only its first hook does, and only when the doubt
            # was whether it starts, not whether it took a brief (restart.py)
            state = a.get("state")
            if state in ("working", "waiting") or (
                state == "done" and not self._options(d).get("brief_unconfirmed")
            ):
                self._set_worker(did, WorkerState.READY)
                self._set_options(did, brief_unconfirmed=None)
                self._publish_dispatch(did)
        if active and a.get("list_status") == "blocked":
            await self.on_worker_blocked(did, a)  # type: ignore[attr-defined]
            return
        if active and transition == "needs-input":
            await self._report_prompt(d, a)
            return
        if not active or transition not in ("turn-finished", "errored"):
            return
        began = self._turn_began.get(a["id"])
        typed = d["assignee_handle"] and d["assignee_handle"].partition(":")[2] in self._awaiting
        if typed or (began is not None and began < d["created_at"]):
            # either mail was just typed there, whose turn starts in a moment, or this turn began
            # with the worker's earlier work: its brief is queued behind it, or was read inside it
            # (docs/07 S3)
            self._later(
                self.rest_recheck_s,
                lambda: self._spawn(self._report_rest_again(did, a, transition)),
            )
            return
        await self._report_rest(d, a, transition)

    async def _report_rest_again(self, did: str, a: dict[str, Any], transition: str) -> None:
        d = self._dispatch_row(did)
        # an unsupervised worker has no state of its own
        if (
            d is None
            or not self._is_active(d)
            or d["worker_state"] not in (WorkerState.READY, None)
        ):
            return
        now = self.conn.execute(
            "SELECT state, state_at, ended_at FROM agent_sessions WHERE id=?", (a["id"],)
        ).fetchone()
        if now is None or now["ended_at"] or now["state"] in IN_TURN:
            return
        if now["state_at"] == a.get("state_at"):  # no turn since
            await self._report_rest(d, a, transition)

    async def _report_rest(self, d: sqlite3.Row, a: dict[str, Any], transition: str) -> None:
        """A turn ended without worker_done: the coordinator hears it, unless the rest is
        deliberate (orca: turn-stops/worker-turn-stop-report.ts isDeliberateRest)."""
        did = d["id"]
        now = self.conn.execute(
            "SELECT a.state, a.state_at, c.status AS chat FROM agent_sessions a"
            " LEFT JOIN chat_sessions c ON c.id = a.chat_session_id WHERE a.id=?",
            (a["id"],),
        ).fetchone()
        if now is not None:
            if now["state"] in IN_TURN or now["chat"] in IN_TURN:
                return  # its next turn runs already (queued mail): that one's end is reported
            a = {**a, "state_at": now["state_at"]}  # both paths of a chat's turn end name one rest
        if transition == "turn-finished":
            if d["assignee_handle"] and self.open_gate(d["assignee_handle"]):  # type: ignore[attr-defined]
                return  # resting on its own question
            if self._reported_this_turn(d, a["id"]):
                return  # it already told its coordinator (orca: hasOutboundCoordinatorReport)
            if any(
                h is not None and self._is_active(h)
                for h in (self._dispatch_row(x) for x in self._helper_ids(d))
            ):
                return  # waiting for its own helpers (orca: hasOpenHelperDispatch)
            if self._idle_again(d):
                return
        key = (did, int(a.get("state_at") or 0))
        if key in self._escalated:
            return
        self._escalated.add(key)
        reason = "errored" if transition == "errored" else "finished"
        await self._escalate(d, reason, a.get("last_text"))

    def _idle_again(self, d: sqlite3.Row) -> bool:
        """Its coordinator was told that it rests without a report and has not written to it since:
        another idle turn is no news (orca: turn-stops/worker-presence-report.ts:284-292)."""
        told = self.conn.execute(
            "SELECT MAX(seq) FROM messages WHERE type='escalation' AND payload LIKE ?"
            ' AND payload LIKE \'%"stopReason": "finished"%\'',
            (f'%"dispatch_id": "{d["id"]}"%',),
        ).fetchone()[0]
        if told is None:
            return False
        run = self.get_run(d["run_id"])
        coordinators = {d["creator_handle"] or "owner", run.coordinator_handle or "owner", "owner"}
        wrote = self.conn.execute(
            "SELECT 1 FROM messages WHERE to_handle=? AND seq>? AND type<>'heartbeat'"
            " AND (read=1 OR delivered_at IS NOT NULL)"  # it has it: held mail is still to come
            f" AND from_handle IN ({','.join('?' * len(coordinators))}) LIMIT 1",
            (d["assignee_handle"], told, *coordinators),
        ).fetchone()
        return wrote is None

    async def _report_prompt(self, d: sqlite3.Row, a: dict[str, Any]) -> None:
        """It asks a person, in its own terminal or chat, and no mail answers that. Told once per
        prompt. A supervised worker's permission prompt has its own mail (approvals.py).
        orca: terminal-worker-turn-stops.ts:161-170, chat-worker-turn-stops.ts:41-50."""
        if a.get("list_status") == "permission" and d["supervised"]:
            return
        key = (f"{d['id']}:prompt", int(a.get("state_at") or 0))
        if key in self._escalated:
            return
        self._escalated.add(key)
        await self._escalate(d, "needs-input", a.get("last_text"))

    def _watch_start(self, did: str, sid: str) -> None:
        """A terminal agent whose first hook never comes stands at a screen nobody told pepo about.
        Called whenever a Dispatch gets its agent, and again after a daemon start."""
        a = self.conn.execute("SELECT * FROM agent_sessions WHERE id=?", (sid,)).fetchone()
        if (
            a is None
            or not a["terminal_id"]
            or a["state"] is not None
            or a["ended_at"] is not None
            or self._unobserved(a["agent"])  # type: ignore[attr-defined]
        ):
            return
        age = (now_ms() - a["created_at"]) / 1000
        self._later(
            max(0.0, self.start_deadline_s - age),
            lambda: self._spawn(self._never_ready(did, sid)),
        )

    async def _never_ready(self, did: str, sid: str) -> None:
        """orca: turn-stops/unconfirmed-worker-start.ts. Told once; the Dispatch stays open, and a
        late start or a report settles it as usual."""
        d = self._dispatch_row(did)
        a = self.conn.execute("SELECT * FROM agent_sessions WHERE id=?", (sid,)).fetchone()
        if (
            d is None
            or a is None
            or not self._is_active(d)
            or d["worker_state"] not in (WorkerState.READY, WorkerState.START_UNKNOWN)
            or d["agent_session_id"] != sid
            or a["state"] is not None
            or a["ended_at"] is not None
            or self._told_since(d, a["created_at"])
        ):
            return
        self._update_worker(did, state=WorkerState.START_UNKNOWN.value)
        self._publish_dispatch(did)
        waited = round(self.start_deadline_s)
        await self._escalate(
            d,
            "never-ready",
            self._screen_text(a["terminal_id"]),
            cause=f"pepo saw nothing of its agent in {waited} seconds",
        )

    def _screen_text(self, terminal_id: str) -> str | None:
        try:
            lines = self._svc("pty").snapshot(terminal_id).lines
        except Exception:  # no screen is no reason not to tell
            return None
        return "\n".join([ln.rstrip() for ln in lines if ln.strip()][-SCREEN_LINES:]) or None

    async def _agent_gone(self, d: sqlite3.Row, last_text: str | None) -> None:
        """Its agent ended (the terminal closed, the process exited, the chat was closed)."""
        did = d["id"]
        state = d["worker_state"]
        if state == WorkerState.STOPPING and self._life_lock(did).locked():
            return  # the stop that closed it settles it
        if state in STOP_REQUESTED:
            self._settle_stop(did)  # the proof a stop was waiting for; no news
            return
        if self._is_active(d):
            await self._worker_exited(d, last_text)
            return
        if state is not None and state not in SETTLED_WORKER:
            self._set_worker(did, WorkerState.SUCCEEDED)
        if d["supervised"] and d["owns_terminal"]:
            self._mark_closed(did)

    async def _worker_exited(self, d: sqlite3.Row, last_text: str | None) -> None:
        why = "worker exited without reporting"
        self._fail_dispatch(d["id"], why, count=True)  # type: ignore[attr-defined]
        await self._escalate(d, "exited", last_text)
        await self._bounce_unread(d["id"], "process ended")

    def _reported_this_turn(self, d: sqlite3.Row, sid: str) -> bool:
        """orca: db/messages/dispatch-outbound-coordinator-report.ts:14-21. The turn started
        after the newest message seen when the agent went working, else after the newest mail
        the worker received (chat workers). A question the coordinator answered inside this turn
        is its move done, not the worker's report (endsExchange)."""
        worker = d["assignee_handle"]
        after = self._turn_after.get(sid)
        if after is None:
            row = self.conn.execute(
                "SELECT MAX(seq) FROM messages WHERE to_handle=?", (worker,)
            ).fetchone()
            after = row[0] or 0
        row = self.conn.execute(
            "SELECT 1 FROM messages m WHERE from_handle=? AND to_handle=? AND seq>?"
            " AND m.created_at>=?"  # its earlier Dispatch's report is not this one's
            f" AND type IN ({','.join('?' * len(REPORT_TYPES))})"
            " AND NOT (type='question' AND EXISTS (SELECT 1 FROM decision_gates g"
            " WHERE g.id=m.id AND g.status='resolved'))"
            # pepo's own notices and a progress note are not reports
            " AND (payload IS NULL OR (payload NOT LIKE '%\"stopReason\"%'"
            " AND payload NOT LIKE '%\"notice\"%'"
            " AND payload NOT LIKE '%\"progress_note\"%')) LIMIT 1",
            (worker, d["creator_handle"] or "owner", after, d["created_at"], *REPORT_TYPES),
        ).fetchone()
        return row is not None

    async def _on_chat_turn_end(self, chat_id: str, outcome: str) -> None:
        """A chat worker's turn ended. The agents service also publishes agent.status for chat
        agents (lane C syncs them from chat.event); both paths name the agent session and its
        state_at, so _worker_status escalates once."""
        if self._closed:
            return
        if outcome in ("cancellation", "superseded"):
            # a turn someone stopped is no news, as with a terminal's Interrupt hook
            self._stopped_for_mail.pop(f"chat:{chat_id}", None)  # type: ignore[attr-defined]
            return
        a = self.caller_agent(f"chat:{chat_id}")
        did = self._dispatch_of_agent(a["id"]) if a is not None else None
        if a is None or did is None:
            return
        transition = "errored" if outcome in ("failure",) else "turn-finished"
        agent = {
            "id": a["id"],
            "state_at": a["state_at"] or now_ms(),
            "ended_at": None,
            "last_text": a["last_text"],
        }
        await self._worker_status(did, agent, transition)
        self._update_clock(did)
