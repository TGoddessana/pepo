"""A worker's permission prompt: told to its coordinator, answered once by whoever is first.
Port of tmp/orca/src/main/runtime/orchestration/workers/approvals/ and
tmp/orca/src/main/runtime/rpc/methods/orchestration/worker/worker-approval-answer.ts.

One worker_approvals row per prompt of a supervised worker. The step out of state 'open' is one
UPDATE, made before anything is awaited, so one answer wins and it survives a crash; every later
one is told how the prompt closed. approval_holds.py is the terminal side, approval_text.py the
words, backends/*_answer.py how the agent gets the answer.

Who answers: a person is the TUI (rpc_approvals checks is_person) or whoever answers in the
worker's own chat or terminal. Every orchestration.approve / deny is a coordinator's, also one that
came without a token.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from typing import Any

from pepo.contracts import rpc
from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.models import Message, WorkerApproval
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import MessageType

from . import approval_text, claude_dialog
from .approval_holds import ENDING_WORKER, TERMINAL_ONLY, UNKNOWN, ApprovalHoldsMixin
from .core import ACTIVE_DISPATCH

log = logging.getLogger("pepo.orchestration")

TOPICS = ["chat.event", "agent.status", "orchestration.dispatch"]


def _approval(row: sqlite3.Row) -> WorkerApproval:
    d = dict(row)
    d["allowed_actions"] = json.loads(d["allowed_actions"]) if d["state"] == "open" else []
    d["person_only"] = bool(d["person_only"])
    d["reason_delivered"] = bool(d["reason_delivered"])
    return WorkerApproval.model_validate(d)


class ApprovalsMixin(ApprovalHoldsMixin):
    def __init__(self, daemon: Any):
        super().__init__(daemon)
        daemon.add_listener(TOPICS, self._on_approval_event)
        try:
            self._settle_left_open()
        except sqlite3.Error:  # a failed sweep must not keep orchestration from starting
            log.exception("closing the last daemon's approvals failed")

    # ------------------------------------------------------------------ rows

    def _approval_row(self, approval_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM worker_approvals WHERE id=?", (approval_id,)
        ).fetchone()

    def _get_approval(self, approval_id: str) -> WorkerApproval:
        row = self._approval_row(approval_id)
        if row is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"approval not found: {approval_id}")
        return _approval(row)

    def _publish_approval(self, approval_id: str) -> None:
        row = self._approval_row(approval_id)
        if row is not None:
            self.daemon.publish(
                "orchestration.approval", rpc.ApprovalEvent(approval=_approval(row))
            )

    def open_approvals(self, dispatch_id: str) -> list[WorkerApproval]:
        rows = self.conn.execute(
            "SELECT * FROM worker_approvals WHERE dispatch_id=? AND state='open'"
            " ORDER BY created_at, rowid",
            (dispatch_id,),
        ).fetchall()
        return [_approval(r) for r in rows]

    def approval_list(self, p: rpc.ApprovalListParams) -> rpc.ApprovalList:
        q = (
            "SELECT a.* FROM worker_approvals a"
            " JOIN dispatch_contexts dc ON dc.id = a.dispatch_id WHERE 1=1"
        )
        args: list[Any] = []
        if p.dispatch_id:
            q += " AND a.dispatch_id=?"
            args.append(p.dispatch_id)
        if p.chat_id:
            handles = self.coordinators_for_chat(p.chat_id)
            q += f" AND dc.creator_handle IN ({','.join('?' * len(handles))})"
            args += handles
        if p.open_only:
            q += " AND a.state='open'"
        q += " ORDER BY a.created_at, a.rowid"
        return rpc.ApprovalList(approvals=[_approval(r) for r in self.conn.execute(q, args)])

    # ------------------------------------------------------------------ a prompt opens

    def _open_approval(
        self,
        d: sqlite3.Row,
        *,
        tool: str | None,
        title: str,
        detail: str | None,
        reason: str | None = None,
        request_id: str | None = None,
        chat_id: str | None = None,
        terminal_id: str | None = None,
        from_helper: bool = False,
    ) -> WorkerApproval:
        aid = new_id("approval")
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT INTO worker_approvals(id, dispatch_id, task_id, request_id, chat_id,"
                " terminal_id, tool, title, detail, reason, person_only, message_id, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    aid,
                    d["id"],
                    d["task_id"],
                    request_id,
                    chat_id,
                    terminal_id,
                    tool,
                    approval_text.bounded(title, approval_text.TITLE_MAX, one_line=True)
                    or "Allow?",
                    detail,
                    reason,
                    int(claude_dialog.is_person_only(reason)),
                    _open_mail_id(aid),
                    now_ms(),
                ),
            )
        self._publish_approval(aid)
        a = self._get_approval(aid)
        to = d["creator_handle"] or "owner"
        self._approval_mail(
            d,
            msg_id=_open_mail_id(aid),
            subject=approval_text.SUBJECT_OPEN,
            body=approval_text.describe_open(
                a,
                worker=self._worker_name(d),
                coordinator=to,
                coordinator_approvals=self.settings.coordinator_approvals,
                from_helper=from_helper,
            ),
            escalation=True,
            payload={"stopReason": "needs-input", "approval": _carried(a)},
        )
        return a

    def _note_warning(self, approval_id: str, warning: str) -> None:
        """Claude's own warning under the command, read from its dialog. Some it lets only a person
        at the terminal approve (terminal-worker-approval-hold.ts:74-99)."""
        reason = approval_text.bounded(warning, approval_text.REASON_MAX, one_line=True)
        with self.daemon.store.tx() as c:
            n = c.execute(
                "UPDATE worker_approvals SET reason=?, person_only=MAX(person_only, ?)"
                " WHERE id=? AND reason IS NULL",
                (reason, int(claude_dialog.is_person_only(warning)), approval_id),
            ).rowcount
        if n:
            self._publish_approval(approval_id)

    # ------------------------------------------------------------------ a prompt closes

    def _claim(
        self,
        approval_id: str,
        by: str,
        decision: str | None,
        reason: str | None = None,
        reason_delivered: bool = False,
    ) -> bool:
        """The one step out of 'open'. True for whoever made it; nothing ever opens a row again."""
        with self.daemon.store.tx() as c:
            n = c.execute(
                "UPDATE worker_approvals SET state=?, closed_by=?, decision=?, outcome_reason=?,"
                " reason_delivered=?, closed_at=? WHERE id=? AND state='open'",
                (
                    # expired is the agent's own timeout alone (worker-approval-payload.ts:97)
                    "expired" if by == "auto" else "answered",
                    by,
                    decision,
                    reason,
                    int(bool(reason) and reason_delivered),
                    now_ms(),
                    approval_id,
                ),
            ).rowcount
        if n:
            self._publish_approval(approval_id)
        return n == 1

    def _close_approval(
        self, approval_id: str, how: claude_dialog.Close, reason: str | None = None
    ) -> None:
        """Closed without pepo's answer, with one line to the coordinator."""
        if self._claim(approval_id, how[0], how[1], reason, reason_delivered=True):
            self._report_closed(approval_id)

    def close_approvals(self, dispatch_id: str, by: str = "worker-ended") -> None:
        """The worker stopped, reported or exited: nothing is left to answer."""
        for a in self.open_approvals(dispatch_id):
            h = self._holds.get(a.id)
            if h is not None and not h.answering:
                self.release_hold(h, (by, None))
            else:
                self._close_approval(a.id, (by, None))

    def _report_closed(self, approval_id: str, told: str | None = None) -> None:
        """The one closing line (worker-turn-stop-report.ts reportWorkerApprovalClosed). Normal
        status mail, except a prompt only a person at the terminal can answer now.

        It wakes nobody when the coordinator knows already: it gave the answer itself (told), or
        its worker ended, which it was told (there orca writes no line at all). The line is then on
        record for its next check."""
        row = self._approval_row(approval_id)
        if row is None:
            return
        a = _approval(row)
        d = self._dispatch_row(a.dispatch_id)
        if d is None:
            return
        self._approval_mail(
            d,
            msg_id=_closed_mail_id(a.id),
            subject=approval_text.subject_closed(a),
            body=approval_text.describe_closed(a, worker=self._worker_name(d)),
            escalation=a.closed_by == "terminal-only",
            # stopReason keeps it from counting as the worker's own report (_reported_this_turn)
            payload={"stopReason": "approval-closed", "approval": _carried(a)},
            wake=a.closed_by != "worker-ended" and told != (d["creator_handle"] or "owner"),
        )

    def _approval_mail(
        self,
        d: sqlite3.Row,
        *,
        msg_id: str,
        subject: str,
        body: str,
        escalation: bool,
        payload: dict[str, Any],
        wake: bool = True,
    ) -> None:
        """Mail from the worker to its coordinator, under an id of its own, so it is sent once."""
        if self.conn.execute("SELECT 1 FROM messages WHERE id=?", (msg_id,)).fetchone():
            return
        to = d["creator_handle"] or "owner"
        self._insert_message(
            frm=self._worker_name(d),
            to=to,
            subject=subject,
            body=body,
            mtype=(MessageType.ESCALATION if escalation else MessageType.STATUS).value,
            priority="high" if escalation else "normal",
            run_id=d["run_id"],
            payload={**payload, "dispatch_id": d["id"], "task_id": d["task_id"]},
            thread_id=None,
            msg_id=msg_id,
            delivered=not wake,
        )
        if wake and not self._closed:
            self._deliver_soon(to)

    def _deliver_soon(self, to: str) -> None:
        try:
            self._spawn(self.deliver(to))
        except RuntimeError:  # no running loop: held mail goes out with the next redrive
            log.debug("mail to %s waits for the loop", to)

    @staticmethod
    def _worker_name(d: sqlite3.Row) -> str:
        return d["assignee_handle"] or f"dispatch:{d['id']}"

    # ------------------------------------------------------------------ what happens elsewhere

    def _on_approval_event(self, topic: str, data: dict[str, Any]) -> None:
        """daemon.add_listener: chat workers' prompts, and every way a worker ends. Runs on the
        loop thread inside the publish, so a chat's answer closes the row before anything else."""
        if self._closed:
            return
        if topic == "chat.event":
            ev = data.get("event") or {}
            if ev.get("kind") == "permission_request":
                self._chat_prompt(str(ev.get("chat_id")), ev.get("data") or {})
            elif ev.get("kind") == "permission_resolved":
                self._chat_resolved(str(ev.get("chat_id")), ev.get("data") or {})
        elif topic == "agent.status":
            a = data.get("agent") or {}
            if a.get("ended_at") and a.get("id"):
                self._open_calls.pop(a["id"], None)
                for r in self.conn.execute(
                    "SELECT dispatch_id FROM worker_dispatches WHERE agent_session_id=?", (a["id"],)
                ).fetchall():
                    self.close_approvals(r[0])
        elif topic == "orchestration.dispatch":
            d = data.get("dispatch") or {}
            if d.get("id") and d.get("status") not in ACTIVE_DISPATCH:
                self.close_approvals(d["id"])

    def _chat_prompt(self, chat_id: str, data: dict[str, Any]) -> None:
        d = self.worker_dispatch_of(f"chat:{chat_id}", active_only=True)
        if d is None or not d["supervised"] or d["worker_state"] in ENDING_WORKER:
            return
        inp = data.get("input")
        self._open_approval(
            d,
            tool=approval_text.bounded(data.get("tool_name"), 80, one_line=True),
            title=f"Allow {data.get('display_name') or data.get('tool_name') or 'this tool call'}?",
            detail=approval_text.tool_detail(inp)
            or approval_text.bounded(data.get("summary"), approval_text.DETAIL_MAX),
            reason=approval_text.bounded(
                data.get("decision_reason"), approval_text.REASON_MAX, one_line=True
            ),
            request_id=data.get("request_id"),
            chat_id=chat_id,
        )

    def _chat_resolved(self, chat_id: str, data: dict[str, Any]) -> None:
        row = self.conn.execute(
            "SELECT id, dispatch_id FROM worker_approvals WHERE chat_id=? AND request_id=?"
            " AND state='open'",
            (chat_id, data.get("request_id")),
        ).fetchone()
        if row is None:
            return  # no supervised worker's, or pepo's own answer, which claimed it first
        decision = {"allow_once": "allow", "allow_session": "allow", "deny": "deny"}.get(
            str(data.get("decision"))
        )
        if decision is not None:
            by = "coordinator" if data.get("by") == "coordinator" else "worker-chat"
            reason = approval_text.bounded(data.get("message"), approval_text.REASON_MAX)
            self._close_approval(row["id"], (by, decision), reason)
            return
        # canceled: the turn ended or was stopped with the card open
        d = self._dispatch_row(row["dispatch_id"])
        ended = (
            d is None or d["status"] not in ACTIVE_DISPATCH or d["worker_state"] in ENDING_WORKER
        )
        self._close_approval(row["id"], ("worker-ended" if ended else "unknown", None))

    def _settle_left_open(self) -> None:
        """Daemon start. A chat's requests expired with the last daemon, and a held hook died with
        it, so nothing open can be answered here any more (terminal-approval-orphans.ts). A
        terminal's dialog may still be up, though: then a person must answer it there."""
        for r in self.conn.execute("SELECT * FROM worker_approvals WHERE state='open'").fetchall():
            d = self._dispatch_row(r["dispatch_id"])
            if d is None or d["status"] not in ACTIVE_DISPATCH:
                how: claude_dialog.Close = ("worker-ended", None)
            elif r["terminal_id"] and self.prompt_still_up(r["terminal_id"]):
                how = TERMINAL_ONLY
            else:
                how = UNKNOWN
            self._close_approval(r["id"], how)

    # ------------------------------------------------------------------ answers

    async def approval_answer(
        self, caller: str, decision: str, p: rpc.ApprovalAnswerParams
    ) -> rpc.ApprovalAnswered:
        """approve / deny. Every call here is a coordinator's, whoever it says it is: approve is
        refused while coordinator_approvals is off, deny never is."""
        d = self._dispatch_row(p.dispatch_id)
        if d is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"dispatch not found: {p.dispatch_id}")
        reason = p.reason.strip()
        # orca: worker-approval-access.ts:41-59
        if decision == "allow" and not self.settings.coordinator_approvals:
            raise RpcError(
                ErrorCode.REFUSED,
                f"Only a person can allow {p.approval_id}, in pepo or in the worker itself. You can"
                " deny it with a reason, or leave it for the person.",
                {"code": "approval_requires_person"},
            )
        self._check_coordinates(caller, d, decision)
        if not reason:
            raise RpcError(
                ErrorCode.INVALID_PARAMS,
                "Missing --reason: tell the worker what to do instead.",
            )
        a = self._get_approval(p.approval_id)
        if a.dispatch_id != d["id"]:
            raise RpcError(
                ErrorCode.NOT_FOUND, f"approval {a.id} is not of dispatch {p.dispatch_id}"
            )
        return await self._answer(a, d, decision, "coordinator", reason, caller)

    async def approval_decide(self, p: rpc.ApprovalDecideParams) -> rpc.ApprovalAnswered:
        """A person's answer; the rpc handler checked CallContext.is_person."""
        a = self._get_approval(p.approval_id)
        d = self._dispatch_row(a.dispatch_id)
        assert d is not None  # the row goes with its Dispatch
        reason = (p.reason or "").strip() or None
        return await self._answer(a, d, p.decision, "person", reason, "owner")

    def _check_coordinates(self, caller: str, d: sqlite3.Row, decision: str) -> None:
        """Only the worker's coordinator answers: the one that started it, or the one that took its
        Run over (run-use). Never the worker itself. A call without a token may deny, as it may
        stop the worker, but never allow, also when it coordinates the Run: a worker that dropped
        its token looks the same. The person there answers in pepo's app."""
        run = self.conn.execute(
            "SELECT coordinator_handle FROM runs WHERE id=?", (d["run_id"],)
        ).fetchone()
        coordinators = {d["creator_handle"] or "owner"}
        if run is not None:
            coordinators.add(run["coordinator_handle"] or "owner")
        if caller == d["assignee_handle"]:
            raise RpcError(ErrorCode.REFUSED, "a worker cannot answer its own permission prompt")
        if caller == "owner":
            if decision == "deny":
                return
        elif caller in coordinators:
            return
        raise RpcError(
            ErrorCode.REFUSED,
            "only the worker's coordinator can answer its permission prompt, from its own chat or"
            " terminal",
            {"caller": caller},
        )

    def _already_closed(self, approval_id: str) -> RpcError:
        a = self._get_approval(approval_id)
        return RpcError(
            ErrorCode.BAD_STATE,
            f"Approval {a.id} is already closed: {approval_text.closed_how(a)}. Nothing was"
            " answered.",
            {"code": "approval_not_open", "closed_by": a.closed_by, "decision": a.decision},
        )

    async def _answer(
        self,
        a: WorkerApproval,
        d: sqlite3.Row,
        decision: str,
        by: str,
        reason: str | None,
        caller: str,
    ) -> rpc.ApprovalAnswered:
        ref = self.ref_for_dispatch(d["id"])
        # -- nothing is awaited from here to the claim
        if a.state != "open":
            raise self._already_closed(a.id)
        if d["status"] not in ACTIVE_DISPATCH or ref is None:
            self._close_approval(a.id, ("worker-ended", None))
            raise RpcError(
                ErrorCode.BAD_STATE,
                f"Dispatch {d['id']} is not running, so it has no prompt to answer.",
            )
        if a.terminal_id and a.id not in self._holds:
            # a prompt pepo no longer holds can never close on its own
            self._close_approval(
                a.id, TERMINAL_ONLY if self.prompt_still_up(a.terminal_id) else UNKNOWN
            )
            raise self._already_closed(a.id)
        if decision == "allow" and a.person_only and (a.terminal_id or by == "coordinator"):
            raise RpcError(
                ErrorCode.REFUSED,
                f"The worker's agent lets only a person approve {a.id}, in the worker's"
                f" {'terminal' if a.terminal_id else 'chat'}, so it stays with the user. You can"
                " deny it with a reason, or leave it.",
                {"code": "approval_requires_person"},
            )
        if not self._claim(a.id, by, decision):
            raise self._already_closed(a.id)
        # -- claimed: every other answer is refused now
        message = reason or approval_text.DEFAULT_DENY
        try:
            res = await self.backends.of(ref).answer(
                ref, self._get_approval(a.id), decision, message
            )
        except asyncio.CancelledError:  # the daemon stops half way: the agent may not have it
            self._correct(a.id, UNKNOWN)
            raise
        except Exception:  # never leave a claim standing that the agent did not get
            log.exception("approval %s: the answer did not reach the agent", a.id)
            res = None
        if res is not None and res.status == "retry" and self._reopen(a.id, by):
            # the answer never reached the agent and its prompt is still on screen: the approval
            # is open again for anyone (orca `approval_refused` with "Try again.")
            raise RpcError(
                ErrorCode.REFUSED,
                res.message or f"pepo could not send the answer to {a.id}. Try again.",
                {"code": "approval_refused", "retry": True},
            )
        if res is None or res.status != "answered":
            how = self._not_taken.pop(a.id, None) or (
                TERMINAL_ONLY if res is not None and res.status == "unsupported" else UNKNOWN
            )
            self._correct(a.id, how)
            raise self._already_closed(a.id)
        mail = None
        if reason and not res.reason_delivered and by == "coordinator":
            mail = await self._mail_reason(a, d, decision, reason, caller)
        kept = reason if reason and (res.reason_delivered or mail is not None) else None
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE worker_approvals SET outcome_reason=?, reason_delivered=? WHERE id=?",
                (kept, int(bool(kept) and res.reason_delivered), a.id),
            )
        self._publish_approval(a.id)
        self._report_closed(a.id, told=caller)
        return rpc.ApprovalAnswered(
            approval=self._get_approval(a.id), reason_message_id=mail.id if mail else None
        )

    def _reopen(self, approval_id: str, by: str) -> bool:
        """Undo this caller's own claim: the one way back to 'open', taken only when the backend
        says the answer was not delivered and the prompt still waits (AnswerResult "retry").
        Nobody was told it closed (that report is sent after a delivered answer); the row is
        published again so a list that saw the claim shows it open."""
        with self.daemon.store.tx() as c:
            n = c.execute(
                "UPDATE worker_approvals SET state='open', closed_by=NULL, decision=NULL,"
                " outcome_reason=NULL, reason_delivered=0, closed_at=NULL"
                " WHERE id=? AND state='answered' AND closed_by=?",
                (approval_id, by),
            ).rowcount
        if n:
            self._publish_approval(approval_id)
        return n == 1 and approval_id in self._holds

    def _correct(self, approval_id: str, how: claude_dialog.Close) -> None:
        """pepo's answer came too late or was dropped: the row says how the prompt really closed."""
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE worker_approvals SET state=?, closed_by=?, decision=?, outcome_reason=NULL,"
                " reason_delivered=0 WHERE id=?",
                ("expired" if how[0] == "auto" else "answered", how[0], how[1], approval_id),
            )
        self._publish_approval(approval_id)
        self._report_closed(approval_id)

    async def _mail_reason(
        self, a: WorkerApproval, d: sqlite3.Row, decision: str, reason: str, caller: str
    ) -> Message | None:
        """worker-approval-answer.ts mailApprovalReason: the agent's answer had no room for it."""
        now = self._dispatch_row(d["id"])
        if decision == "allow" and (now is None or now["status"] not in ACTIVE_DISPATCH):
            return None  # answering the prompt may let the worker report before this
        return await self.send(
            frm=caller,
            to=f"dispatch:{d['id']}",
            subject=f"{'Allowed' if decision == 'allow' else 'Denied'}: {a.title}",
            body=reason,
            run_id=d["run_id"],
        )

    # ------------------------------------------------------------------ a worker that cannot start

    async def on_worker_blocked(self, dispatch_id: str, agent: dict[str, Any]) -> None:
        """The worker's agent stands at a startup dialog (folder trust, the full-access warning):
        it will never report, so its coordinator is told. Nothing is ever typed into it. The user
        has the agents service's Needs you entry."""
        from pepo.agents.blocked import reason_of

        d = self._dispatch_row(dispatch_id)
        if d is None or not d["supervised"]:
            return
        shown = str(agent.get("last_text") or "waiting on a startup dialog")
        reason = reason_of(shown)
        self._approval_mail(
            d,
            msg_id=f"msg_blocked_{dispatch_id}_{agent.get('id')}_{reason or 'dialog'}",
            subject=approval_text.SUBJECT_BLOCKED,
            body=approval_text.describe_blocked(
                reason,
                worker=self._worker_name(d),
                task_id=d["task_id"],
                dispatch_id=dispatch_id,
                shown=shown,
            ),
            escalation=True,
            payload={"stopReason": "start-blocked", "blocked": reason or "agent-startup-dialog"},
        )


def _carried(a: WorkerApproval) -> dict[str, Any]:
    """The approval as its mail carries it: no detail, which the body quotes already."""
    return a.model_dump(
        mode="json",
        include={
            "id",
            "state",
            "tool",
            "title",
            "allowed_actions",
            "person_only",
            "closed_by",
            "decision",
        },
        exclude_none=True,
    )


def _open_mail_id(approval_id: str) -> str:
    return f"msg_{approval_id}_open"


def _closed_mail_id(approval_id: str) -> str:
    return f"msg_{approval_id}_closed"
