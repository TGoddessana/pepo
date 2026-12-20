"""Reading and answering mail: check, inbox, ask, reply.

Ported from orca (stablyai/orca @ 19f0a42, MIT), tmp/orca/src/main/runtime/rpc/methods/
orchestration/messaging/: check-methods.ts and check-direct.ts (a waiting check reserves nothing;
--types only decides what wakes it, the batch is whole), ask-methods.ts, reply-method.ts,
superseded-reply-warning.ts; tmp/orca/src/main/runtime/orchestration/mailbox/questions/
question-answer-delivery.ts (the caller that shows an answer takes its mail) and
db/questions/question-threads.ts:126-140 (one answer per question, the first wins)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Callable
from typing import Any

from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.models import Message
from pepo.contracts.rpc import (
    AskParams,
    AskResult,
    CheckParams,
    ErrorCode,
    Inbox,
    InboxParams,
    RpcError,
    Sent,
)
from pepo.contracts.runtime import DaemonContext
from pepo.contracts.status import MessageType

from . import text
from .core import ACTIVE_DISPATCH, INBOX_LIMIT
from .delivery import DeliveryMixin, MailWaiter, never_gone

log = logging.getLogger("pepo.orchestration")

ALL_LIMIT = 100  # orca: check-worker.ts (getAllMessagesForHandle(address, 100, ...))
ASK_DEFAULT_S = 600  # orca: ORCHESTRATION_ASK_DEFAULT_TIMEOUT_MS
GONE_POLL_S = 1.0  # how soon a waiting check notices that its caller hung up
# orca: receipt-next.ts:13-17
FINISH_MAILBOX = "Finish the rest of your mail."
AWAIT_WORKER_REPORTS = (
    "pepo wakes you when a worker reports. Once every worker you need is started, end your turn."
    " Do not poll."
)
ASKED_NEXT = "End your turn; pepo wakes you with the answer."  # question-answer-delivery.ts:33


class MailboxMixin(DeliveryMixin):
    def __init__(self, daemon: DaemonContext):
        super().__init__(daemon)
        self.gone_poll_s = GONE_POLL_S
        # question id -> the ask calls that wait for its answer now
        self._askers: dict[str, list[MailWaiter]] = {}
        # chat handles whose running turn a send just ended -> when
        self._stopped_for_mail: dict[str, float] = {}

    # ------------------------------------------------------------------ check

    def check(self, caller: str, peek: bool = False) -> list[Message]:
        rows = self.conn.execute(
            f"SELECT * FROM messages WHERE to_handle=? AND {self._unread_sql(caller)} ORDER BY seq",
            (caller,),
        ).fetchall()
        # what waits in the caller's own chat arrives there next
        msgs = [self._msg(r) for r in rows if r["id"] not in self._in_chat]
        if peek or not msgs:
            return msgs
        ids = [m.id for m in msgs]
        at = now_ms()
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE messages SET read=1, delivered_at=COALESCE(delivered_at, ?)"
                f" WHERE id IN ({','.join('?' * len(ids))})",
                (at, *ids),
            )
            c.execute(
                "INSERT INTO deliveries(id, mailbox_handle, message_ids, status, created_at,"
                " acknowledged_at) VALUES (?,?,?,?,?,?)",
                (new_id("delivery"), caller, json.dumps(ids), "acknowledged", at, at),
            )
        if caller.startswith("terminal:"):
            self._awaiting.pop(caller.split(":", 1)[1], None)
        self._disarm(caller)
        return [m.model_copy(update={"read": True}) for m in msgs]

    async def check_command(
        self, caller: str, p: CheckParams, gone: Callable[[], bool] = never_gone
    ) -> Inbox:
        if p.peek and p.all:
            raise RpcError(
                ErrorCode.INVALID_PARAMS,
                "Choose at most one message read mode: --unread, --peek, or --all.",
            )
        types = frozenset(t.value for t in p.types) or None

        def matching(msgs: list[Message]) -> list[Message]:
            return [m for m in msgs if types is None or m.type.value in types]

        if p.all:
            return Inbox(messages=matching(self.recent(caller, ALL_LIMIT)))

        def take() -> list[Message] | None:
            """No await: what the caller gets, or None when nothing wakes it yet."""
            ready = matching(self.check(caller, peek=True))
            if p.peek:
                return ready or None
            if p.wait and not ready:
                return None
            return self.check(caller)  # the whole batch, whatever --types says

        msgs = take()
        if msgs or not p.wait:
            return Inbox(messages=msgs or [], next=None if msgs else self._report_wait(caller))
        waiter = MailWaiter(types, gone)
        self._waiters.setdefault(caller, []).append(waiter)
        end = time.monotonic() + p.timeout_ms / 1000
        try:
            while True:
                left = end - time.monotonic()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        waiter.event.wait(), max(0.0, min(left, self.gone_poll_s))
                    )
                waiter.event.clear()
                if gone():
                    return Inbox(messages=[])  # nobody reads this answer: the mail stays unread
                msgs = take()
                if msgs:
                    return Inbox(messages=msgs)
                if time.monotonic() >= end:
                    return Inbox(messages=[], timed_out=True, next=self._report_wait(caller))
        finally:
            waiters = self._waiters.get(caller, [])
            if waiter in waiters:
                waiters.remove(waiter)
            if not waiters:
                self._waiters.pop(caller, None)
            if not self._closed and self._pending(caller):
                self._spawn(self.deliver(caller))  # what it left is ordinary mail again

    def _report_wait(self, caller: str) -> str | None:
        """An empty check of a coordinator whose workers all run: their reports wake it."""
        rows = self.conn.execute(
            "SELECT id FROM dispatch_contexts WHERE creator_handle=? AND status IN (?,?)",
            (caller, *ACTIVE_DISPATCH),
        ).fetchall()
        if not rows:
            return None
        views = [self.worker_view(r[0]) for r in rows]  # type: ignore[attr-defined]
        return AWAIT_WORKER_REPORTS if all(v.next is None for v in views) else None

    # ------------------------------------------------------------------ inbox

    def recent(self, handle: str, limit: int) -> list[Message]:
        rows = self.conn.execute(
            "SELECT * FROM messages WHERE to_handle=? ORDER BY seq DESC LIMIT ?", (handle, limit)
        ).fetchall()
        return [self._msg(r) for r in reversed(rows)]

    def inbox(
        self,
        handle: str | None,
        unread_only: bool = True,
        *,
        run_id: str | None = None,
        limit: int = INBOX_LIMIT,
    ) -> list[Message]:
        """`handle`: a mailbox; "run:<id>" its coordinator's mail in that Run, whoever coordinated
        it then; "dispatch:<id>" the worker's, wherever it worked."""
        q = "SELECT * FROM messages WHERE 1=1"
        args: list[Any] = []
        kind, _, ref = (handle or "").partition(":")
        if kind == "run":
            run = self.get_run(ref)
            q += (
                " AND run_id=? AND (to_handle=? OR to_handle IN"
                " (SELECT creator_handle FROM dispatch_contexts WHERE run_id=?))"
            )
            args += [ref, run.coordinator_handle or "owner", ref]
        elif kind == "dispatch":
            if self._dispatch_row(ref) is None:
                raise RpcError(ErrorCode.NOT_FOUND, f"dispatch not found: {ref}")
            homes = self._worker_handles(ref)
            q += (
                f" AND (to_handle IN ({','.join('?' * len(homes))})"
                " OR json_extract(payload, '$.addressed_to')=?)"
            )
            args += [*homes, f"dispatch:{ref}"]
        elif handle:
            q += " AND to_handle=?"
            args.append(handle)
        if run_id:
            self.get_run(run_id)
            q += " AND run_id=?"
            args.append(run_id)
        if unread_only:
            q += " AND read=0"
        q += " ORDER BY seq DESC LIMIT ?"
        args.append(limit)
        return [self._msg(r) for r in reversed(self.conn.execute(q, args).fetchall())]

    def inbox_command(self, default: str | None, p: InboxParams) -> Inbox:
        handle = p.handle or (None if p.run_id else default)
        return Inbox(messages=self.inbox(handle, p.unread_only, run_id=p.run_id, limit=p.limit))

    def _worker_handles(self, dispatch_id: str) -> list[str]:
        """Where this worker read its mail: its own terminal or chat, and those of the follow-ups
        that continued it."""
        rows = self.conn.execute(
            "WITH RECURSIVE chain(id) AS (SELECT ?1 UNION SELECT d.id FROM dispatch_contexts d"
            " JOIN chain ON d.follow_up_of = chain.id)"
            " SELECT DISTINCT assignee_handle FROM dispatch_contexts"
            " WHERE id IN (SELECT id FROM chain) AND assignee_handle IS NOT NULL",
            (dispatch_id,),
        ).fetchall()
        return [r[0] for r in rows]

    # ------------------------------------------------------------------ ask

    async def ask_command(
        self, caller: str, p: AskParams, gone: Callable[[], bool] = never_gone
    ) -> AskResult:
        if bool(p.question.strip()) == bool(p.resume):
            raise RpcError(
                ErrorCode.INVALID_PARAMS, "Choose exactly one of --question or --resume."
            )
        timeout_s = p.timeout_s
        if p.resume:
            mid = p.resume
            q = self._question(mid)
            if q is None or (q["asker"] != caller and caller != "owner"):
                raise RpcError(
                    ErrorCode.NOT_FOUND,
                    f"Question {mid} does not belong to this active Dispatch.",
                )
        else:
            mid = await self._ask(caller, p.question, p.options)
            if timeout_s <= 0 and self._finished_worker(caller):
                # it has no turn for an answer to wake, and may close any minute: it waits here
                # (orca: ask-methods.ts:194, orchestration-ask-timeout.ts:1)
                timeout_s = ASK_DEFAULT_S
            if timeout_s <= 0:
                return AskResult(answer=None, message_id=mid, next=ASKED_NEXT)
        answer = await self._await_reply(mid, timeout_s, gone)
        if answer is not None:
            return AskResult(answer=answer, message_id=mid)
        wait_ms = max(1, timeout_s) * 1000
        return AskResult(  # orca: ask-agent-view.ts:81-83
            answer=None,
            timed_out=True,
            message_id=mid,
            next=f"Resume waiting; do not ask again: {text.CLI} orchestration ask --resume {mid}"
            f" --timeout-ms {wait_ms}",
        )

    def _finished_worker(self, caller: str) -> bool:
        d = self.worker_dispatch_of(caller)
        return d is not None and d["status"] not in ACTIVE_DISPATCH

    def _question(self, message_id: str) -> Any | None:
        return self.conn.execute(
            "SELECT * FROM decision_gates WHERE id=? AND kind='ask'", (message_id,)
        ).fetchone()

    async def _ask(self, caller: str, question: str, options: list[str]) -> str:
        worker = self.worker_dispatch_of(caller)
        to = (worker["creator_handle"] or "owner") if worker else "owner"
        mid = new_id("message")
        payload: dict[str, Any] = {"options": options} if options else {}
        if worker is not None:
            payload.update({"dispatch_id": worker["id"], "task_id": worker["task_id"]})
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT INTO decision_gates(id, run_id, task_id, kind, asker, question, options,"
                " created_at) VALUES (?,?,?,'ask',?,?,?,?)",
                (
                    mid,
                    worker["run_id"] if worker else None,
                    worker["task_id"] if worker else None,
                    caller,
                    question,
                    json.dumps(options),
                    now_ms(),
                ),
            )
        self._insert_message(
            frm=caller,
            to=to,
            subject=question[:200],
            body=question if len(question) > 200 else "",
            mtype=MessageType.QUESTION.value,
            priority="normal",
            run_id=worker["run_id"] if worker else None,
            payload=payload or None,
            thread_id=mid,
            msg_id=mid,
        )
        await self.deliver(to)
        return mid

    async def _await_reply(self, mid: str, timeout_s: int, gone: Callable[[], bool]) -> str | None:
        """The answer, from the row: whoever reads it here takes its mail too."""
        waiter = MailWaiter(None, gone)
        self._askers.setdefault(mid, []).append(waiter)
        end = time.monotonic() + max(0, timeout_s)
        try:
            while True:
                q = self._question(mid)
                if q is not None and q["status"] == "resolved" and not gone():
                    self._take_answer(q)
                    return str(q["resolution"] or "")
                if q is None or q["status"] == "timeout":  # reset closed it
                    raise RpcError(
                        ErrorCode.BAD_STATE,
                        f"Question {mid} closed because its Dispatch is inactive.",
                    )
                left = end - time.monotonic()
                if left <= 0 or gone() or self._closed:
                    return None
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(waiter.event.wait(), min(left, self.gone_poll_s))
                waiter.event.clear()
        finally:
            self._askers[mid].remove(waiter)
            if not self._askers[mid]:
                del self._askers[mid]
            if not self._closed:
                q = self._question(mid)
                if q is not None and q["status"] == "resolved" and self._pending(q["asker"]):
                    self._spawn(self.deliver(q["asker"]))  # answered, but not shown here

    def _take_answer(self, q: Any) -> None:
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE messages SET read=1, delivered_at=COALESCE(delivered_at, ?)"
                " WHERE thread_id=? AND to_handle=? AND id != ? AND read=0",
                (now_ms(), q["id"], q["asker"], q["id"]),
            )

    def open_gate(self, asker: str) -> bool:
        """Whether an agent at rest rests on purpose, so its coordinator is not told it stopped: it
        waits for the answer to its own question, or for mail (`check --wait`), or a send ended its
        turn and is its next one (orca: worker-turn-stop-report.ts:150-185 isDeliberateRest)."""
        stopped = self._stopped_for_mail.pop(asker, None)
        if stopped is not None and time.monotonic() - stopped < 5.0:
            return True
        if any(not w.gone() for w in self._waiters.get(asker, ())):
            return True
        return (
            self.conn.execute(
                "SELECT 1 FROM decision_gates WHERE asker=? AND status='pending' AND kind='ask'",
                (asker,),
            ).fetchone()
            is not None
        )

    # ------------------------------------------------------------------ reply

    def _is_recipient(self, caller: str, to_handle: str) -> bool:
        """Mail to "bot:<name|id>" is woken in one of the bot's chats, whose caller is
        "bot-chat:<id>"; that chat answers for the bot."""
        if caller == to_handle:
            return True
        if not (to_handle.startswith("bot:") and caller.startswith("bot-chat:")):
            return False
        bots = self._svc("bots")
        found = bots.bot_of_caller(caller) if bots is not None else None
        return bool(found) and to_handle.split(":", 1)[1] in (found[0].id, found[0].name)

    async def reply(self, caller: str, message_id: str, body: str, mtype: str) -> Sent:
        orig = self.get_message(message_id)
        if caller != "owner" and not self._is_recipient(caller, orig.to_handle):
            raise RpcError(ErrorCode.REFUSED, "only the recipient can reply to this message")
        report = text.finished_report_dispatch(orig)
        if report is not None:
            d = self._dispatch_row(report)
            if d is not None and d["status"] not in ACTIVE_DISPATCH:
                raise RpcError(
                    ErrorCode.BAD_STATE,
                    text.finished_report_reply_refusal(report),
                    {"dispatch_id": report, "effects_applied": False},
                )
        thread = orig.thread_id or orig.id
        answered: Message | None = None
        is_answer = False
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE messages SET read=1, delivered_at=COALESCE(delivered_at, ?) WHERE id=?",
                (now_ms(), orig.id),
            )
        question = self._question(thread) if orig.type == MessageType.QUESTION else None
        if question is not None and orig.id == question["id"]:
            is_answer = True
            if question["status"] == "timeout":
                raise RpcError(
                    ErrorCode.BAD_STATE,
                    f"Question {thread} is closed because its Dispatch is inactive.",
                )
            if question["status"] != "pending":
                answered = self._answer_message(question["id"], question["asker"])
                if question["resolution"] != body or answered is None:
                    raise RpcError(
                        ErrorCode.CONFLICT,
                        f"Question {thread} already has a different answer.",
                        {"answer": question["resolution"]},
                    )
                return Sent(message=answered, next=FINISH_MAILBOX)
            with self.daemon.store.tx() as c:
                c.execute(
                    "UPDATE decision_gates SET status='resolved', resolution=?, resolved_at=?"
                    " WHERE id=? AND status='pending'",
                    (body, now_ms(), thread),
                )
        warning = None if is_answer else self._superseded_warning(orig)
        subject = orig.subject if orig.subject.startswith("Re: ") else f"Re: {orig.subject}"
        sent = self._store_mail(  # no await since the answer was recorded
            frm=caller,
            to=orig.from_handle,
            subject=subject[:200],
            body=body,
            mtype=mtype,
            run_id=orig.run_id,
            thread_id=thread,
            payload={"in_reply_to": orig.id},
        )
        askers = [w for w in self._askers.get(thread, ()) if not w.gone()] if is_answer else []
        if askers:
            for w in askers:
                w.event.set()  # that ask shows the answer and takes its mail; nothing is typed
        elif not sent.passive:
            await self.deliver(sent.to)
        warnings = [warning] if warning else []
        waits = None if askers or sent.passive else self._hold_warning(sent.msg.id, sent.to)
        if waits:
            warnings.append(waits)
        return Sent(
            message=self.get_message(sent.msg.id),
            warnings=warnings,
            next=FINISH_MAILBOX if is_answer else None,
        )

    def _answer_message(self, thread: str, asker: str) -> Message | None:
        row = self.conn.execute(
            "SELECT * FROM messages WHERE thread_id=? AND id != ? AND to_handle=?"
            " ORDER BY seq LIMIT 1",
            (thread, thread, asker),
        ).fetchone()
        return self._msg(row) if row else None

    def _superseded_warning(self, orig: Message) -> str | None:
        """The sender wrote again after the message this answers, and that is not answered yet.
        On the same thread, or anywhere between a worker and its coordinator on one Dispatch.
        orca: superseded-reply-warning.ts:7-59"""
        worker = self.worker_dispatch_of(orig.from_handle) or self.worker_dispatch_of(
            orig.to_handle
        )
        same_task = worker is not None and (
            {orig.from_handle, orig.to_handle}
            == {worker["assignee_handle"], worker["creator_handle"] or "owner"}
        )
        thread = orig.thread_id or orig.id
        row = self.conn.execute(
            "SELECT n.id, COALESCE(n.thread_id, n.id) = ?4 AS same_thread,"
            " (SELECT COUNT(*) FROM messages l WHERE l.to_handle=n.to_handle AND l.seq>=n.seq)"
            " AS since FROM messages n"
            " WHERE n.to_handle=?1 AND n.from_handle=?2 AND n.seq>?3 AND n.type != 'heartbeat'"
            " AND (COALESCE(n.thread_id, n.id) = ?4 OR ?5)"
            " AND json_extract(n.payload, '$.passive') IS NULL"
            " AND NOT EXISTS (SELECT 1 FROM messages a WHERE a.from_handle=n.to_handle"
            "  AND json_extract(a.payload, '$.in_reply_to') = n.id)"
            " ORDER BY n.seq DESC LIMIT 1",
            (orig.to_handle, orig.from_handle, orig.seq, thread, same_task),
        ).fetchone()
        if row is None:
            return None
        where = "on this thread" if row["same_thread"] else "on this task"
        return (
            f"{row['id']} from {orig.from_handle} {where} is newer than the message you answered;"
            f" read it with `{text.CLI} orchestration inbox --terminal {orig.to_handle}"
            f" --limit {row['since']} --full`, and send a correction if your reply no longer fits."
        )

    # implemented in mail.py
    def _store_mail(self, **kw: Any) -> Any:
        raise NotImplementedError

    def _hold_warning(self, message_id: str, handle: str, name: str | None = None) -> str | None:
        raise NotImplementedError
