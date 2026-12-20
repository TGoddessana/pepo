"""After a daemon start: workers the restart cut go on, or their coordinator hears it.

Port of tmp/orca/src/main/runtime/orchestration/workers/restart-resume/ and
turn-stops/restart-worker-stop-report.ts, with db/worker-dispatch/worker-restart-resume.ts.

- A terminal the pty host kept is left alone; a rest nobody heard of is reported as its live stop.
- A terminal worker whose terminal died with the machine reopens once in its conversation, and is
  asked to go on when a turn was cut. The claim is stored before any agent starts, so a crash in
  the middle never starts two; a second loss is reported, not resumed again.
- A chat worker whose turn the stop cut is asked to go on, once per cut. Messages that were queued
  behind that turn lived only in memory: mail among them is still held, the rest is sent again.
- Until a worker is handled no mail is delivered to it (_resuming), so mail and the continue prompt
  never both start it; then what it holds goes out, behind the continue prompt.
- resume_work_on_restart off, or a resume that is impossible: the coordinator gets an escalation.
  orca also offers the resume to a person in its window; pepo has no such offer yet."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
from dataclasses import dataclass
from typing import Any

from pepo.bots.display import pepo_display
from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import RpcError
from pepo.contracts.status import WorkerState

from . import text
from .backends.base import WorkerRef
from .stopping import StoppingMixin
from .worker_records import STOP_REQUESTED

log = logging.getLogger("pepo.orchestration")

# orca: shared/agent-session/lifecycle/stopping/agent-session-restart-continuation.ts
RESTART_CONTINUE = (
    "pepo restarted, so your previous reply was cut off partway through. Before continuing, check"
    " whether your most recent action completed — don't repeat it if it did. Then carry on."
)
# restart-resume-holds.ts RESTART_RESUME_REOPEN_CONCURRENCY
REOPEN_CONCURRENCY = 3
DOMAINS = ("pty", "agents", "workspace", "chat", "bots")
DOMAINS_WAIT_S = 30.0
META_STOPPED_AT = "orchestration_stopped_at"  # store table meta


@dataclass(frozen=True)
class ChatCut:
    turn: int | None  # seq of the chat event that says its last turn was cut
    at: int  # when
    unrun: list[dict[str, Any]]  # user messages no turn took


class RestartMixin(StoppingMixin):
    _stopped_at: int | None = None  # when the last daemon stopped on purpose

    async def shutdown(self) -> None:
        with contextlib.suppress(sqlite3.Error), self.daemon.store.tx() as c:
            c.execute(
                "INSERT INTO meta(key, value) VALUES (?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (META_STOPPED_AT, str(now_ms())),
            )
        await super().shutdown()

    def recover(self) -> int:
        """rpc.setup calls this before the service is registered. Returns how many Dispatches were
        open; what they need runs once every domain is up."""
        self.daemon.add_listener(["settings.changed"], self._settings_changed)
        open_ids = [
            r[0]
            for r in self.conn.execute(
                "SELECT id FROM dispatch_contexts WHERE status IN ('pending','dispatched')"
                " ORDER BY rowid"
            )
        ]
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (META_STOPPED_AT,)).fetchone()
        self._stopped_at = int(row[0]) if row is not None else None
        # read now: once mail is delivered again, a chat's newest turn is a live one
        cuts = {did: cut for did in open_ids if (cut := self._chat_cut(did)) is not None}
        self._resuming = {
            d["assignee_handle"]
            for d in map(self._dispatch_row, open_ids)
            if d is not None and d["assignee_handle"] and (d["id"] in cuts or self._lost(d))
        }
        self._spawn(self._after_start(open_ids, cuts))
        return len(open_ids)

    async def _after_start(self, open_ids: list[str], cuts: dict[str, ChatCut]) -> None:
        """open_ids: the Dispatches of before this start; newer ones are none of its business."""
        await self._domains_up()
        for did in self._clocks():
            self._update_clock(did)
        self._close_dead()
        slots = asyncio.Semaphore(REOPEN_CONCURRENCY)

        async def one(did: str) -> None:
            d = self._dispatch_row(did)
            handle = (d["assignee_handle"] if d is not None else None) or ""
            try:
                async with slots:
                    await self._after_restart(did, cuts.get(did))
            except Exception:  # one worker must not keep the others from being told
                log.exception("worker %s was not handled after the restart", did)
            finally:
                self._resuming.discard(handle)
            if handle.startswith("chat:"):
                await self.deliver(handle)

        await asyncio.gather(*(one(did) for did in open_ids))

    async def _domains_up(self) -> None:
        """chat, agents, bots... may be set up after us (contracts.runtime.SETUP_ORDER)."""
        loaded = getattr(self.daemon, "loaded", None)
        want = {n for n, _ in loaded} & set(DOMAINS) if loaded else set()
        end = asyncio.get_running_loop().time() + DOMAINS_WAIT_S
        while not all(self.daemon.has_service(n) for n in want):
            if asyncio.get_running_loop().time() > end:
                log.warning("not every domain came up; restarted workers are handled without them")
                return
            await asyncio.sleep(0.02)

    def _lost(self, d: sqlite3.Row) -> bool:
        """An open Dispatch whose terminal is not running any more."""
        if not d["assignee_handle"].startswith("terminal:"):
            return False
        row = self.conn.execute(
            "SELECT status FROM terminals WHERE id=?", (d["assignee_handle"].split(":", 1)[1],)
        ).fetchone()
        return row is None or row["status"] != "running"

    def _close_dead(self) -> None:
        """Settled workers whose agent ended with the last daemon, or while none ran."""
        for r in self.conn.execute(
            "SELECT wd.dispatch_id FROM worker_dispatches wd JOIN agent_sessions a"
            " ON a.id = wd.agent_session_id JOIN dispatch_contexts dc ON dc.id = wd.dispatch_id"
            " WHERE a.ended_at IS NOT NULL AND wd.closed_at IS NULL AND wd.owns_terminal=1"
            " AND dc.status NOT IN ('pending','dispatched')"
        ).fetchall():
            self._mark_closed(r[0])

    async def _after_restart(self, did: str, cut: ChatCut | None) -> None:
        async with self._life_lock(did):
            d = self._dispatch_row(did)
            if d is None or not self._is_active(d):
                return
            if d["worker_state"] == WorkerState.STARTING:
                await self._settle_cut_start(d, cut)
                return
            if d["worker_state"] in STOP_REQUESTED:
                # a stop its coordinator asked for is no news
                if d["agent_session_id"] and self._agent_ended(d):
                    self._settle_stop(did)
                elif d["worker_state"] == WorkerState.STOPPING:
                    self._stop_unknown(did, "pepo restarted before worker-stop was settled.")
                return
            handle = d["assignee_handle"] or ""
            if handle.startswith("chat:") and cut is not None:
                await self._restart_chat(d, cut)
            elif handle.startswith("terminal:"):
                await self._restart_terminal(d)

    async def _settle_cut_start(self, d: sqlite3.Row, cut: ChatCut | None) -> None:
        """The stop cut a start. Its agent may be running already: then it keeps its Dispatch."""
        a = self.conn.execute(
            "SELECT * FROM agent_sessions WHERE ended_at IS NULL AND prompt LIKE ?"
            " ORDER BY created_at DESC LIMIT 1",
            (f"%Your dispatch ID is: {d['id']}\n%",),
        ).fetchone()
        if a is not None:
            self._bind(d["id"], a["id"], moved_from=d["assignee_handle"])  # type: ignore[attr-defined]
            fresh = self._dispatch_row(d["id"])
            if fresh is not None and a["chat_session_id"]:
                cut = cut or self._cut_of_chat(a["chat_session_id"])
                if cut is not None:
                    await self._restart_chat(fresh, cut)
            return
        if d["agent_session_id"] and not self._agent_ended(d):
            await self._settle_cut_brief(d, cut)
            return
        await self._fail_start(  # type: ignore[attr-defined]
            d["id"], "pepo restarted before this worker started.", reason="restarted"
        )

    async def _settle_cut_brief(self, d: sqlite3.Row, cut: ChatCut | None) -> None:
        """A follow-up (or --terminal) whose open agent lives, cut while it was given its brief. It
        may have it, so nothing is declared failed and nothing is sent twice."""
        did = d["id"]
        chat_id = d["chat_session_id"]
        named = f"%Your dispatch ID is: {did}%"
        if chat_id:
            got = self.conn.execute(
                "SELECT 1 FROM chat_events WHERE chat_id=? AND kind='user_message' AND data LIKE ?",
                (chat_id, named),
            ).fetchone()
        else:
            got = self.conn.execute(
                "SELECT 1 FROM hook_events WHERE agent_session_id=? AND"
                " event_name='UserPromptSubmit' AND payload LIKE ?",
                (d["agent_session_id"], named),
            ).fetchone()
        self._bind(did, d["agent_session_id"])  # type: ignore[attr-defined]
        fresh = self._dispatch_row(did)
        assert fresh is not None
        if chat_id and got is None:
            # its history never got the brief, so it is safe to give it now
            task = self.get_task(d["task_id"])
            brief = self._brief_text(task, did, chat=True)
            ref = self.ref_for_dispatch(did)
            await self.backends.chat.give_brief(  # type: ignore[attr-defined]
                ref, brief, text.brief_display(task.title, task.spec)
            )
        elif chat_id and cut is not None:
            await self._restart_chat(fresh, cut)
        elif not chat_id and got is None:
            self._update_worker(did, state=WorkerState.START_UNKNOWN.value)
            self._set_options(did, brief_unconfirmed=True)
            self._publish_dispatch(did)
            screen = self._screen_text(d["terminal_id"])  # type: ignore[attr-defined]
            await self._escalate(fresh, "start-unconfirmed", screen)

    # ------------------------------------------------------------------ terminals

    def _launch_options(self, d: sqlite3.Row) -> dict[str, Any]:
        """What a reopened agent of this worker starts with: its saved options, its Dispatch and its
        place under the agent that started it."""
        opts = self._options(d)
        parent = self.conn.execute(
            "SELECT parent_session_id FROM agent_sessions WHERE id=?", (d["agent_session_id"],)
        ).fetchone()
        return {
            "model": opts.get("model"),
            "effort": opts.get("effort"),
            "permission_mode": opts.get("permission_mode"),
            "parent_session_id": parent[0] if parent is not None else None,
            "extra_env": {"PEPO_DISPATCH_ID": d["id"], "PEPO_TASK_ID": d["task_id"]},
        }

    async def _restart_terminal(self, d: sqlite3.Row) -> None:
        did = d["id"]
        tid = d["assignee_handle"].split(":", 1)[1]
        a = self.conn.execute(
            "SELECT a.*, t.exit_code, t.exited_at FROM agent_sessions a LEFT JOIN terminals t"
            " ON t.id = a.terminal_id WHERE a.id=? OR (? IS NULL AND a.terminal_id=?)"
            " ORDER BY a.created_at DESC LIMIT 1",
            (d["agent_session_id"], d["agent_session_id"], tid),
        ).fetchone()
        if a is not None and a["ended_at"] is None:
            self._watch_start(did, a["id"])  # type: ignore[attr-defined]
            await self._report_missed_rest(d, a)  # the pty host kept it: it never stopped
            return
        if a is not None and not self._ended_by_the_stop(a):
            # it ended on its own while no daemon ran
            await self._worker_exited(d, a["last_text"])  # type: ignore[attr-defined]
            return
        why = await self._reopen_lost(d, a)
        if why is None:
            return
        # the restart's doing, not the worker's: it does not count toward the breaker
        self._fail_dispatch(did, f"lost: {why}", count=False, reason="restarted")  # type: ignore[attr-defined]
        await self._escalate(d, "lost", a["last_text"] if a is not None else None, cause=why)
        self._resuming.discard(d["assignee_handle"])
        await self._bounce_unread(did, why)

    def _ended_by_the_stop(self, a: sqlite3.Row) -> bool:
        """Whether the daemon's stop (terminals inside it end with it) or the machine ended this
        terminal. No exit code: nobody saw it end. 128+N: a hangup or a kill."""
        code, at = a["exit_code"], a["exited_at"]
        if code is None or code >= 128 or code < 0:
            return True
        stopped = self._stopped_at
        return stopped is not None and at is not None and stopped <= at < self.daemon.started_at

    async def _reopen_lost(self, d: sqlite3.Row, a: sqlite3.Row | None) -> str | None:
        """None: the worker is back in its conversation. Else why it is lost."""
        gone = "pepo restarted and its terminal was gone"
        if not self.settings.resume_work_on_restart:
            return f"{gone}; Resume work on restart is off"
        if not d["supervised"] or not d["owns_terminal"]:
            return f"{gone}; it was not pepo's to reopen"
        if self._options(d).get("restart_resumed"):
            return f"{gone} again; pepo resumes a worker once"
        if a is None or self._worktree_gone(d["worktree_id"]):  # type: ignore[attr-defined]
            return f"{gone}, and so was its workspace" if a is not None else gone
        self._set_options(d["id"], restart_resumed=now_ms())  # before any agent starts
        ref = self.ref_for_dispatch(d["id"])
        assert ref is not None
        # a worker at rest was waiting already; only a cut turn is asked to go on
        cut = a["state_at"] is not None and a["state_at"] >= a["ended_at"]
        try:
            session = await self.backends.of(ref).reopen(
                ref, RESTART_CONTINUE if cut else None, **self._launch_options(d)
            )
        except Exception as e:
            log.warning("worker %s was not reopened after the restart: %s", d["id"], e)
            return f"{gone}, and it could not be reopened: {getattr(e, 'message', e)}"
        if session is None:
            return f"{gone}, and its conversation cannot be resumed"
        self._bind(d["id"], session.id, moved_from=d["assignee_handle"])  # type: ignore[attr-defined]
        now = self._dispatch_row(d["id"])
        if now is None or not self._is_active(now):
            # abandoned while it opened: nobody owns that agent
            await self._svc("agents").stop(session.id)
        log.info("worker %s resumed after the restart (turn cut: %s)", d["id"], cut)
        return None

    async def _report_missed_rest(self, d: sqlite3.Row, a: sqlite3.Row) -> None:
        """Its turn ended while nobody listened: report it as its live stop would have been."""
        if a["state"] != "done" or a["list_status"] not in ("done", "failed"):
            return
        if not self._told_since(d, a["state_at"] or 0):
            transition = "errored" if a["list_status"] == "failed" else "turn-finished"
            await self._worker_status(d["id"], dict(a), transition)  # type: ignore[attr-defined]

    def _told_since(self, d: sqlite3.Row, at: int) -> bool:
        """Whether its coordinator already has pepo's report of a stop at or after `at`."""
        return (
            self.conn.execute(
                "SELECT 1 FROM messages WHERE from_handle=? AND created_at>=?"
                " AND type='escalation' AND payload LIKE '%\"stopReason\"%' LIMIT 1",
                (d["assignee_handle"], at),
            ).fetchone()
            is not None
        )

    # ------------------------------------------------------------------ chats

    def _chat_cut(self, dispatch_id: str) -> ChatCut | None:
        d = self._dispatch_row(dispatch_id)
        handle = (d["assignee_handle"] if d is not None else None) or ""
        return self._cut_of_chat(handle[5:]) if handle.startswith("chat:") else None

    def _cut_of_chat(self, chat_id: str) -> ChatCut | None:
        """What the daemon's stop cut in this chat, or None."""
        r = self.conn.execute(
            "SELECT seq, kind, data, at FROM chat_events WHERE chat_id=? AND kind IN"
            " ('turn_started','turn_finished') ORDER BY seq DESC LIMIT 1",
            (chat_id,),
        ).fetchone()
        turn = None
        if r is not None and (
            r["kind"] == "turn_started" or json.loads(r["data"]).get("outcome") == "interruption"
        ):
            turn = r["seq"]
        unrun = self.backends.chat.unrun_messages(chat_id)  # type: ignore[attr-defined]
        if turn is None and not unrun:
            return None
        return ChatCut(turn, r["at"] if r is not None else 0, unrun)

    async def _restart_chat(self, d: sqlite3.Row, cut: ChatCut) -> None:
        did = d["id"]
        ref = self.ref_for_dispatch(did)
        if ref is None or self._dispatch_agent_closed(d):
            return
        if (
            cut.turn is not None
            and not cut.unrun
            and cut.turn == self._options(d).get("restart_cut")
        ):
            if not self.settings.resume_work_on_restart:
                self._leave_quiet(ref.handle)
            return  # an earlier start handled this cut
        if not d["supervised"] and self._told_since(d, cut.at):
            return
        self._set_options(did, restart_cut=cut.turn or 0)  # before anything is sent
        a = self.conn.execute(
            "SELECT last_text FROM agent_sessions WHERE id=?", (d["agent_session_id"],)
        ).fetchone()
        why = None
        if not d["supervised"]:
            why = "its chat is not pepo's to continue"
        elif not self.settings.resume_work_on_restart:
            why = "Resume work on restart is off"
        else:
            try:
                await self._continue_chat(d, ref, cut)
            except Exception as e:
                log.warning("chat worker %s was not continued: %s", did, e)
                why = f"it could not be continued: {e.message if isinstance(e, RpcError) else e}"
        if why is not None:
            self._leave_quiet(ref.handle)
            self._account_unrun(ref, cut, "dropped when pepo restarted")
            # the Dispatch stays open: a message starts the chat again (orca: restartsOnMail)
            await self._escalate(
                d,
                "exited",
                a[0] if a is not None else None,
                cause=f"pepo restarted during its turn; {why}; its chat is kept",
                restarts_on_mail=True,
            )

    def _leave_quiet(self, handle: str) -> None:
        row = self.conn.execute("SELECT MAX(seq) FROM messages").fetchone()
        self._quiet[handle] = row[0] or 0

    def _dispatch_agent_closed(self, d: sqlite3.Row) -> bool:
        return bool(d["agent_session_id"]) and self._agent_ended(d)

    async def _continue_chat(self, d: sqlite3.Row, ref: WorkerRef, cut: ChatCut) -> None:
        backend: Any = self.backends.chat
        if cut.turn is not None:
            chat = self.conn.execute(
                "SELECT provider_session_id FROM chat_sessions WHERE id=?", (ref.chat_id,)
            ).fetchone()
            words = RESTART_CONTINUE
            if chat is None or not chat[0]:
                # cut before the agent had a session: it knows nothing, so it gets its brief again
                task = self.get_task(d["task_id"])
                words = self._brief_text(task, d["id"], chat=True)
            display = pepo_display(
                "mail", "pepo restarted", "pepo asked this worker to continue after a restart."
            )
            await backend.give_brief(ref, words, display)
        mail = self._account_unrun(ref, cut, "sent again after pepo restarted")
        svc = self._svc("chat")
        for m in (m for m in cut.unrun if m["text"] not in mail):
            display = {k: m[k] for k in ("display_text", "source") if k in m}
            await svc.send(ref.chat_id, m["text"], m.get("author"), display=display or None)

    def _account_unrun(self, ref: WorkerRef, cut: ChatCut, what: str) -> set[str]:
        """The chat's history shows them as never taken; say what became of them, so the next start
        does not find them again (ChatLife.unrun_messages). Returns the texts that were mail: it was
        never marked delivered, so delivery.py hands it over."""
        backend: Any = self.backends.chat
        mail = backend.mail_among(ref, cut.unrun)
        n = len(cut.unrun)
        svc = self._svc("chat")
        if n and svc is not None:
            data = {"text": f"{n} queued message(s) {what}", "dropped": n}
            svc.append_event(ref.chat_id, "system", data)
        return mail
