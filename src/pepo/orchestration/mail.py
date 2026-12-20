"""Agent mail (runtime.MailService): who a send reaches, what it may not do, and what it says
afterwards. delivery.py hands stored mail over; mailbox.py reads and answers it; bot_mail.py is
`--to bot:<name>`.

Ported from orca (stablyai/orca @ 19f0a42, MIT), tmp/orca/src/main/runtime/rpc/methods/
orchestration/messaging/: send-methods.ts, send-point-to-point.ts, send-params.ts (which options
go together), send-dispatch-target.ts and worker-follow-up.ts (a finished worker takes the message
as a new Task), finished-worker-mail.ts, send-delivery-admission.ts and send-delivery-hold.ts
(--delivery immediate, and why mail waits), worker-turn-interrupt.ts (--interrupt), send-group.ts.

Everything from the decision to the stored row runs without an await: a worker cannot finish, and a
prompt cannot open, between "this is mail for a working worker" and the mail."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any

from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.models import Message
from pepo.contracts.rpc import (
    ErrorCode,
    OrchestrationMessageEvent,
    RpcError,
    SendParams,
    Sent,
)
from pepo.contracts.status import (
    MessagePriority,
    MessageType,
)

from . import text
from .backends.hold import Hold
from .bot_mail import BotMailMixin
from .core import ACTIVE_DISPATCH, HANDLE_KINDS, _json
from .delivery import PASSIVE

log = logging.getLogger("pepo.orchestration")

# orca: orchestration-params.ts:10-24 isDispatchMutationMessageType
LIFECYCLE_TYPES = ("worker_done", "heartbeat", "escalation", "decision_gate")
# rpc.Sent.interrupt (orca: orchestration-params.ts:31-36 SendInterruptStatus)
INTERRUPT_UNAVAILABLE = "unavailable; sent as normal mail"
STOP_REQUESTED = "stop requested"
STOPPED_TURN = "stopped current turn"
# orca: receipt-next.ts:17 and finished-worker-mail.ts:105
DONE_NEXT = "Recorded. End your turn."
FINISHED_NEXT = (
    "Delivered to your coordinator as a message; your finished task is unchanged. End your turn."
)


@dataclass
class StoredMail:
    msg: Message
    to: str
    passive: bool = False
    next: str | None = None
    warnings: list[str] = field(default_factory=list)


def _invalid(message: str) -> RpcError:
    return RpcError(ErrorCode.INVALID_PARAMS, message, {"effects_applied": False})


class MailMixin(BotMailMixin):
    # ------------------------------------------------------------------ recipients

    def resolve_recipient(self, frm: str, to: str | None) -> str:
        """A concrete mailbox handle: terminal:, chat:, bot:, bot-chat: or owner."""
        to = (to or "").strip()
        if not to or to == "coordinator":
            d = self.worker_dispatch_of(frm)
            if d is None:
                raise RpcError(
                    ErrorCode.INVALID_PARAMS,
                    "no recipient: pass --to (only a dispatched worker may omit it)",
                )
            return d["creator_handle"] or "owner"
        if to == "owner":
            return "owner"
        kind, _, ref = to.partition(":")
        if kind == "task":  # orca: send-params-checks.ts:22-27
            raise _invalid(
                "Task recipients are intentionally unsupported; use run:<id> or dispatch:<id>."
            )
        if kind not in HANDLE_KINDS or not ref:
            raise RpcError(
                ErrorCode.INVALID_PARAMS,
                f"bad recipient {to!r}: use dispatch:<id>, run:<id>, terminal:<id>, chat:<id>,"
                " bot:<name>, owner or a group (@all, @idle, @<agent>, @worktree:<id>)",
            )
        if kind == "dispatch":
            d = self._dispatch_row(ref)
            if d is None:
                raise RpcError(ErrorCode.NOT_FOUND, f"dispatch not found: {ref}")
            if not d["assignee_handle"]:
                raise RpcError(ErrorCode.BAD_STATE, f"dispatch {ref} has no worker yet")
            return d["assignee_handle"]
        if kind == "run":
            return self.get_run(ref).coordinator_handle or "owner"
        if kind == "terminal":
            row = self.conn.execute("SELECT 1 FROM terminals WHERE id=?", (ref,)).fetchone()
            if row is None:
                raise RpcError(ErrorCode.NOT_FOUND, f"terminal not found: {ref}")
        return to

    def _run_of(
        self, to: str, to_h: str, worker: sqlite3.Row | None, named: str | None
    ) -> str | None:
        """The Run a message belongs to: the one it names, its worker's, else the recipient's."""
        if named is not None:
            return named
        kind, _, ref = to.partition(":")
        if kind == "run":
            return ref
        if kind == "dispatch":
            d = self._dispatch_row(ref)
            return d["run_id"] if d is not None else None
        if worker is not None:
            return worker["run_id"]
        d = self.worker_dispatch_of(to_h)
        return d["run_id"] if d is not None else None

    def _finished_dispatch(
        self, frm: str, payload: dict[str, Any], mtype: MessageType
    ) -> sqlite3.Row | None:
        """The Dispatch a worker finished and still talks about: the one its message names, else
        the last one it was given. orca: finished-worker-mail.ts:27-64"""
        if mtype == MessageType.HEARTBEAT:
            return None
        did = payload.get("dispatch_id")
        d = self._dispatch_row(did) if isinstance(did, str) else self.worker_dispatch_of(frm)
        if d is None or d["status"] in ACTIVE_DISPATCH or d["assignee_handle"] != frm:
            return None
        if mtype == MessageType.WORKER_DONE:
            # orca: finished-worker-mail.ts:111-129 refuseStaleWorkerDone
            now = self.worker_dispatch_of(frm, active_only=True)
            if now is not None:
                raise RpcError(
                    ErrorCode.BAD_STATE,
                    f"Dispatch {d['id']} (task {d['task_id']}) is already {d['status']}. Your open"
                    f" Dispatch is {now['id']} (task {now['task_id']}). Nothing was sent. If this"
                    f" report is for task {now['task_id']}, send it again with --task-id"
                    f" {now['task_id']} --dispatch-id {now['id']}. If it is about task"
                    f" {d['task_id']}, send it with `--type status` instead.",
                    {"task_id": now["task_id"], "dispatch_id": now["id"]},
                )
        return d

    # ------------------------------------------------------------------ store

    def _store_mail(
        self,
        *,
        frm: str,
        to: str,
        subject: str,
        body: str = "",
        mtype: str = "status",
        priority: str = "normal",
        run_id: str | None = None,
        payload: dict[str, Any] | None = None,
        thread_id: str | None = None,
    ) -> StoredMail:
        """Check, store and settle one message. No await inside."""
        kind = MessageType(mtype)
        MessagePriority(priority)
        payload = dict(payload or {})
        was_report = kind == MessageType.WORKER_DONE
        finished = self._finished_dispatch(frm, payload, kind)
        if finished is not None:
            # ordinary mail to that Dispatch's coordinator: no report or escalation reopens a Task
            # orca: finished-worker-mail.ts:66-110
            if kind.value in LIFECYCLE_TYPES:
                kind = MessageType.STATUS
            if to in ("", "coordinator", f"dispatch:{finished['id']}"):
                to = finished["creator_handle"] or "owner"
        to_h = self.resolve_recipient(frm, to)
        worker = self.worker_dispatch_of(frm)
        self._check_bot_request(frm, to_h, kind.value, worker, payload.get("bot_chat_id"))
        run_id = self._run_of(to, to_h, worker, run_id)
        if to and to != to_h and to != "coordinator":
            payload.setdefault("addressed_to", to)
        report = None
        if kind == MessageType.WORKER_DONE:
            if worker is None and not payload.get("dispatch_id"):
                raise RpcError(ErrorCode.INVALID_PARAMS, "worker_done needs --dispatch-id")
            outcome = payload.setdefault("outcome", "succeeded")
            if outcome not in ("succeeded", "failed"):
                raise RpcError(ErrorCode.INVALID_PARAMS, "--outcome is succeeded or failed")
            # A refused report must not be stored: held mail is delivered with the next wake.
            report = self._report_dispatch(frm, payload)  # type: ignore[attr-defined]
            if report is not None:
                # the reader finds the worker's follow-up by these (text.finished_report_dispatch)
                payload.setdefault("dispatch_id", report["id"])
                payload.setdefault("task_id", report["task_id"])
        # orca: agent-status-rule.ts:11, an active worker's unthreaded status is passive.
        passive = (
            kind == MessageType.STATUS
            and thread_id is None
            and finished is None
            and worker is not None
            and worker["status"] in ACTIVE_DISPATCH
            and to_h == (worker["creator_handle"] or "owner")
        )
        if passive and worker is not None:
            payload[PASSIVE] = worker["id"]
        msg = self._insert_message(
            frm=frm,
            to=to_h,
            subject=subject,
            body=body,
            mtype=kind.value,
            priority=priority,
            run_id=run_id,
            payload=payload or None,
            thread_id=thread_id,
            delivered=passive,
        )
        nxt = None
        if report is not None:
            self._settle_report(report, msg)  # type: ignore[attr-defined]
            nxt = DONE_NEXT
        elif finished is not None and was_report:
            nxt = FINISHED_NEXT
        elif passive and worker is not None:
            nxt = text.passive_note_next(worker["task_id"])
        return StoredMail(msg=msg, to=to_h, passive=passive, next=nxt)

    async def send(
        self,
        *,
        frm: str,
        to: str,
        subject: str,
        body: str = "",
        type: str = "status",
        priority: str = "normal",
        run_id: str | None = None,
        payload: dict[str, Any] | None = None,
        thread_id: str | None = None,
    ) -> Message:
        """runtime.MailService: one recipient, plain mail."""
        stored = self._store_mail(
            frm=frm,
            to=to,
            subject=subject,
            body=body,
            mtype=type,
            priority=priority,
            run_id=run_id,
            payload=payload,
            thread_id=thread_id,
        )
        if not stored.passive:
            await self.deliver(stored.to)
        return self.get_message(stored.msg.id)

    def _insert_message(
        self,
        *,
        frm: str,
        to: str,
        subject: str,
        body: str,
        mtype: str,
        priority: str,
        run_id: str | None,
        payload: dict[str, Any] | None,
        thread_id: str | None,
        delivered: bool = False,
        msg_id: str | None = None,
    ) -> Message:
        mid = msg_id or new_id("message")
        at = now_ms()
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT INTO messages(id, run_id, from_handle, to_handle, subject, body, type,"
                " priority, thread_id, payload, created_at, delivered_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    mid,
                    run_id,
                    frm,
                    to,
                    subject,
                    body,
                    mtype,
                    priority,
                    thread_id,
                    _json(payload),
                    at,
                    at if delivered else None,
                ),
            )
        msg = self.get_message(mid)
        self.daemon.publish("orchestration.message", OrchestrationMessageEvent(message=msg))
        return msg

    # ------------------------------------------------------------------ the send command

    def _check_send_params(self, p: SendParams) -> None:
        """orca: send-params.ts:66-122 and orchestration-params.ts:38-54"""
        mtype, to = p.type.value, p.to.strip()
        worker = to.startswith("dispatch:") and len(to) > len("dispatch:")
        lifecycle = mtype in LIFECYCLE_TYPES
        if lifecycle and self.is_group(to):
            raise _invalid(
                f"{mtype} messages belong to one exact Dispatch and cannot target a group address."
            )
        if p.interrupt:
            if lifecycle:
                raise _invalid(f"--interrupt cannot be used with --type {mtype}.")
            if not worker:
                raise _invalid("--interrupt requires --to dispatch:<id>.")
        if p.for_message is not None:
            if not p.for_message.strip():
                raise _invalid("--for needs a message id.")
            if lifecycle:
                raise _invalid(f"--for cannot be used with --type {mtype}.")
            if not worker:
                raise _invalid("--for requires --to dispatch:<id>.")
        if p.delivery == "immediate":
            if p.interrupt:
                raise _invalid("--delivery immediate cannot be combined with --interrupt.")
            if lifecycle:
                raise _invalid(f"--delivery immediate cannot be used with --type {mtype}.")
            if p.item is not None:
                raise _invalid("--delivery immediate cannot be combined with --item.")
            if not worker:
                raise _invalid("--delivery immediate requires --to dispatch:<id>.")
        bot = to.lower().startswith("bot:")
        if p.chat is not None and not bot:
            raise _invalid("--chat names one of a bot's chats, so send it with --to bot:<name>.")
        if p.item is not None and not bot and not worker:
            raise _invalid("--item names one of a bot's items, so send it with --to bot:<name>.")
        if p.files:
            if worker and p.item is not None:  # orca: worker-follow-up.ts:76-82
                raise _invalid(
                    "--file goes with --to bot:<name> --item <n>. A worker's new work names its"
                    " files in --body. Nothing was sent."
                )
            if not bot or p.item is None:  # orca: bot-item-mail-files.ts:43-48
                raise _invalid(
                    "--file goes with --to bot:<name> --item <n>: the files go to that item's chat,"
                    " or the Home Chat once that chat is closed. Nothing was sent."
                )

    async def send_command(self, caller: str, p: SendParams) -> Sent:
        """The send command: every option of SendParams."""
        self._check_send_params(p)
        to = p.to.strip()
        if self.is_group(to):
            return await self._send_group(caller, p)
        if to.lower().startswith("bot:"):
            return await self._send_to_bot(caller, p)
        if to.startswith("dispatch:"):
            return await self._send_to_dispatch(caller, p, to.split(":", 1)[1])
        return await self._finish_send(self._store_params(caller, p, to))

    def _store_params(self, caller: str, p: SendParams, to: str) -> StoredMail:
        return self._store_mail(
            frm=caller,
            to=to,
            subject=p.subject,
            body=p.body,
            mtype=p.type.value,
            priority=p.priority.value,
            run_id=p.run_id,
            payload=p.payload,
            thread_id=p.thread_id,
        )

    async def _finish_send(
        self, stored: StoredMail, name: str | None = None, interrupt: str | None = None
    ) -> Sent:
        if not stored.passive:
            await self.deliver(stored.to)
            waits = self._hold_warning(stored.msg.id, stored.to, name)
            if waits:
                stored.warnings.append(waits)
        return Sent(
            message=self.get_message(stored.msg.id),
            interrupt=interrupt,
            warnings=stored.warnings,
            next=stored.next,
        )

    def _hold_warning(self, message_id: str, handle: str, name: str | None = None) -> str | None:
        """Why this message is not with its reader yet. orca: send-delivery-hold.ts:100-140"""
        row = self.conn.execute(
            "SELECT read, delivered_at FROM messages WHERE id=?", (message_id,)
        ).fetchone()
        ref = self.ref_for_handle(handle)
        held = (
            row is not None
            and not row["read"]
            and row["delivered_at"] is None
            and message_id not in self._in_chat
        )
        if row is None or self.waiter_takes(handle, MessageType.STATUS.value):
            return None
        if not held and (ref is None or ref.mode != "chat"):
            return None
        hold = self.hold_of(ref)
        if hold is not None:
            return text.describe_hold(name or handle, hold)
        if held and ref is None and handle != "owner":
            return (
                f"Queued. {name or handle} takes no mail right now; {text.CLI} tries again later."
            )
        return None

    # ------------------------------------------------------------------ --to dispatch:<id>

    async def _send_to_dispatch(self, caller: str, p: SendParams, did: str) -> Sent:
        named = self._dispatch_row(did)
        if named is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"dispatch not found: {did}")
        if named["assignee_handle"] == caller:  # a worker about its own Task: its coordinator's
            return await self._finish_send(self._store_params(caller, p, f"dispatch:{did}"))
        plan = self._plan(did, p)
        if plan is not None and plan.kind == "start":
            steered = await self._follow_up(caller, p, plan)
            if isinstance(steered, Sent):
                return steered
            did, plan = steered, None  # another send gave this worker its follow-up first
        mailed = await self._mail_to_worker(caller, p, did)
        if mailed is None:  # it finished while this waited for its terminal
            return await self._send_to_dispatch(caller, p, did)
        stored, d, status = mailed
        name = f"dispatch:{d['id']}"
        if not p.interrupt or status is not None:
            return await self._finish_send(stored, name, status)
        # a chat: queued first, so it is the next turn the moment this one ends
        sent = await self._finish_send(stored, name)
        sent.interrupt = await self._stop_chat_turn(d)
        return sent

    def _plan(self, did: str, p: SendParams) -> Any:
        """What a send to this Dispatch is: a finished worker's new Task, or mail. --delivery
        immediate is for live workers only and never brings one back (orca: send-methods.ts)."""
        if p.delivery == "immediate":
            return None
        return self.plan_follow_up(did, p.type.value)  # type: ignore[attr-defined]

    async def _follow_up(self, caller: str, p: SendParams, plan: Any) -> Sent | str:
        """The worker's new Task, or the Dispatch a racing send already gave it."""
        try:
            started = await self.start_follow_up(  # type: ignore[attr-defined]
                caller,
                plan,
                subject=p.subject,
                body=p.body,
                item=p.item,
                for_message=p.for_message,
            )
        except RpcError as e:
            running = e.data.get("follow_up")
            if e.code != ErrorCode.CONFLICT or not running:
                raise
            return str(running)
        return Sent(
            message=None,
            follow_up=started,
            interrupt=INTERRUPT_UNAVAILABLE if p.interrupt else None,
            warnings=list(started.warnings),
            next=started.next,
        )

    async def _mail_to_worker(
        self, caller: str, p: SendParams, did: str
    ) -> tuple[StoredMail, sqlite3.Row, str | None] | None:
        """Store mail for a working worker, and for --interrupt press its terminal's Esc. The
        status is None for a chat, whose turn is stopped after the mail is queued. None: the
        worker finished meanwhile, so the message is its next Task."""
        lock: asyncio.Lock | None = None
        try:
            while True:
                plan = self._plan(did, p)
                if plan is not None and plan.kind == "start" and lock is not None:
                    return None
                if plan is not None and plan.kind == "steer":
                    did = plan.dispatch_id
                d = self._deliverable(did, p)
                handle = d["assignee_handle"]
                wanted = self._lock(handle)
                if p.interrupt and handle.startswith("terminal:") and lock is not wanted:
                    # a key is pressed there: no line of pepo's may be half typed. The worker may
                    # finish during this wait, so everything is decided again after it.
                    if lock is not None:
                        lock.release()
                        lock = None
                    await wanted.acquire()
                    lock = wanted
                    continue
                break
            # no await from the decision above to the stored row
            ref = self.ref_for_dispatch(did)
            taken = self.waiter_takes(handle, p.type.value)
            if p.delivery == "immediate" and not taken:
                self._admit_immediate(did, ref)
            stored = self._store_params(caller, p, f"dispatch:{did}")
            if p.for_message is not None:
                stored.warnings += self._link_question(caller, did, p.for_message)
            if lock is None or ref is None:
                return stored, d, None
            status = "unavailable"
            if d["status"] == "dispatched" and not taken:
                status = await self.backends.of(ref).interrupt(ref)
            return stored, d, STOP_REQUESTED if status == "requested" else INTERRUPT_UNAVAILABLE
        finally:
            if lock is not None:
                lock.release()

    def _deliverable(self, did: str, p: SendParams) -> sqlite3.Row:
        """The Dispatch, when its worker still reads mail; else why not and what to do."""
        d = self._dispatch_row(did)
        if d is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"dispatch not found: {did}")
        if p.item is not None:  # orca: worker-follow-up.ts:88-98 assertFollowUpForItem
            raise _invalid(
                "--item gives a finished worker a follow-up for that item, and this one can't take"
                " one now: it is still working, or another send just gave it work. Wait for its"
                f" report, or start one with `{text.CLI} orchestration worker-start --item"
                f" {p.item}`. Nothing was sent."
            )
        if d["status"] not in ACTIVE_DISPATCH:
            # orca: recipient-routing.ts:33-64 assertDispatchMailboxDeliverable
            raise RpcError(
                ErrorCode.BAD_STATE,
                f"Dispatch {did} is {d['status']}; its worker will never read that mailbox."
                f" {text.REPORT_FOLLOW_UP} {text.follow_up_command(did)}. Only --type status,"
                " dispatch or handoff continues a worker; status is the default.",
                {"dispatch_id": did, "effects_applied": False},
            )
        if not d["assignee_handle"]:
            raise RpcError(ErrorCode.BAD_STATE, f"dispatch {did} has no worker yet")
        return d

    def _admit_immediate(self, did: str, ref: Any) -> None:
        """orca: send-delivery-admission.ts:95-150"""
        hold = self.hold_of(ref) if ref is not None else Hold("gone")
        if hold is None:
            row = self.caller_agent(ref.handle)
            busy = row is not None and row["state"] == "working"
            if ref.mode == "chat":
                chat = self.conn.execute(
                    "SELECT status FROM chat_sessions WHERE id=?", (ref.chat_id,)
                ).fetchone()
                busy = busy or (chat is not None and chat["status"] == "working")
            hold = Hold("busy") if busy else None
        if hold is not None:
            raise RpcError(
                ErrorCode.BAD_STATE,
                text.describe_immediate_refusal(f"dispatch:{did}", hold),
                {"code": "recipient_busy", "hold": hold.kind, "effects_applied": False},
            )

    async def _stop_chat_turn(self, d: sqlite3.Row) -> str:
        ref = self.ref_for_dispatch(d["id"])
        if ref is None or d["status"] != "dispatched":
            return INTERRUPT_UNAVAILABLE
        self._stopped_for_mail[ref.handle] = time.monotonic()
        status = await self.backends.of(ref).interrupt(ref)
        if status != "requested":
            self._stopped_for_mail.pop(ref.handle, None)
            return INTERRUPT_UNAVAILABLE
        return STOPPED_TURN

    def _link_question(self, caller: str, did: str, message_id: str) -> list[str]:
        """--for: the question this worker is to answer. Never a refusal: the mail goes out.
        orca: worker-question-link.ts:100-150, send-question-link.ts"""
        row = self.conn.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
        if row is None or row["type"] != MessageType.QUESTION.value:
            why = f"{message_id} is not a question pepo holds"
        elif not self._is_recipient(caller, row["to_handle"]):
            why = f"{message_id} was not sent to you"
        else:
            return []
        return [f"dispatch:{did} is not linked to that question: {why}."]

    # ------------------------------------------------------------------ groups

    async def _send_group(self, caller: str, p: SendParams) -> Sent:
        """One message per recipient, stored together before anyone is woken (send-group.ts)."""
        to = p.to.strip()
        handles = self.group_handles(caller, to, p.run_id)  # type: ignore[attr-defined]
        if not handles:
            return Sent(message=None, warnings=[self.group_miss(caller, to, p.run_id)])  # type: ignore[attr-defined]
        stored = []
        with self.daemon.store.tx():
            for handle in handles:
                d = self.worker_dispatch_of(handle, active_only=True)
                name = f"dispatch:{d['id']}" if d is not None else handle
                stored.append((self._store_params(caller, p, name), name))
        sent = await asyncio.gather(*(self._finish_send(s, name) for s, name in stored))
        return Sent(
            message=None,
            messages=[x.message for x in sent if x.message is not None],
            warnings=[w for x in sent for w in x.warnings],
        )
