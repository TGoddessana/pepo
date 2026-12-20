"""Held mail and how it reaches its agent: deliver, why it waits, the event that tries it again,
and who is told when it can never be read.

Mail is stored first and stays owed until its reader has it. For a terminal that is the line that
names it; for a chat it is the turn that starts with it, not the chat's queue, which a stop, the user's
Esc or the end of a Dispatch empties (orca: tmp/orca/src/main/runtime/orchestration/mailbox/
structured-mail/structured-mail-custody.ts:41-84 structuredMailboxEnded, structuredMailOwed). Mail in
a chat's queue is remembered in memory only (_in_chat), so a daemon that stops owes it again.

Whatever holds it (a prompt, the user's draft, a turn that
hides the prompt), one of these tries again: the agent's next finished turn, the end of a
`check --wait`, or a timer (orca's recheck: tmp/orca/src/main/runtime/terminal/wait/
terminal-wait-settlements.ts:161-218). Mail an agent left behind when it closed is told to its
coordinator (orca: tmp/orca/src/main/runtime/orchestration/workers/reports/
unread-worker-mail-bounce.ts)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from pepo.contracts.ids import now_ms
from pepo.contracts.models import Message
from pepo.contracts.rpc import RpcError
from pepo.contracts.runtime import DaemonContext
from pepo.contracts.status import MessageType

from . import text
from .backends.base import WorkerRef
from .backends.hold import Hold
from .core import ACTIVE_DISPATCH, CHAT_GONE, OrchestratorCore

log = logging.getLogger("pepo.orchestration")

HOLD_RECHECK_S = 2.0  # orca: DIALOG_HOLD_RECHECK_MS, terminal-wait-settlements.ts:36
LATE_RECHECK_S = 30.0  # a paused bot, a service that is not up: nothing tells when that ends
HELD_BOUNCE_MS = 5 * 60_000  # orca: STRANDED_WORKER_MAIL_BOUNCE_MS
RESTART_BOUNCE_S = 60.0  # after a daemon start a worker may first be brought back
# holds that end with the turn itself, so there is nothing to report about them
TURN_HOLDS = ("unread", "unverified", "stopping", "busy")


@dataclass(eq=False)
class MailWaiter:
    """A `check --wait` (or ask --wait) blocked on a mailbox. `gone`: its caller hung up, so it
    must not take mail any more."""

    types: frozenset[str] | None
    gone: Callable[[], bool]
    event: asyncio.Event = field(default_factory=asyncio.Event)

    def takes(self, mtype: str) -> bool:
        return not self.gone() and (self.types is None or mtype in self.types)


def never_gone() -> bool:
    return False


# A worker's unthreaded status to its coordinator is recorded and wakes no one. The stored payload
# says so, with the Dispatch it is about; _msg takes the mark off again for readers.
PASSIVE = "passive"
PASSIVE_SQL = f"(json_extract(payload, '$.{PASSIVE}') IS NOT NULL)"
REDELIVER_S = 0.5  # after a stop ended the turn, so that whoever stopped the chat is done with it


@dataclass
class ChatMail:
    """One message on its way through a chat's queue."""

    id: str
    handle: str  # the mailbox it was sent to
    text: str
    dispatch_id: str | None  # the running Dispatch it was queued for, when the reader is a worker
    chat_id: str | None = None  # known once the chat has stored it
    seq: int | None = None


class DeliveryMixin(OrchestratorCore):
    def __init__(self, daemon: DaemonContext):
        super().__init__(daemon)
        self.hold_recheck_s = HOLD_RECHECK_S
        self.late_recheck_s = LATE_RECHECK_S
        self.held_bounce_ms = HELD_BOUNCE_MS
        self._waiters: dict[str, list[MailWaiter]] = {}  # mailbox handle -> blocked checks
        self._rechecks: dict[str, asyncio.TimerHandle] = {}
        self._pty_hooked = False
        self._in_chat: dict[str, ChatMail] = {}  # message id -> where it waits
        self._reading: dict[str, ChatMail] = {}  # chat id -> the mail its last turn started with
        self._dropped: dict[str, set[str]] = {}  # chat id -> mailboxes whose mail a stop dropped
        daemon.add_listener(["chat.event"], self._chat_event)

    # ------------------------------------------------------------------ stored mail

    def _msg(self, row: Any) -> Message:
        m = super()._msg(row)
        if m.payload and PASSIVE in m.payload:
            m.payload = {k: v for k, v in m.payload.items() if k != PASSIVE} or None
        return m

    @staticmethod
    def _unread_sql(handle: str) -> str:
        """Mail its reader has not seen. A terminal was only told that mail waits; a chat got every
        delivered message whole, except the passive notes, which woke no one."""
        if handle.startswith(("chat:", "bot:", "bot-chat:")):
            return f"read=0 AND (delivered_at IS NULL OR {PASSIVE_SQL})"
        return "read=0"

    def _pending(self, handle: str) -> list[Message]:
        rows = self.conn.execute(
            "SELECT * FROM messages WHERE to_handle=? AND read=0 AND delivered_at IS NULL"
            " ORDER BY seq",
            (handle,),
        ).fetchall()
        return [self._msg(r) for r in rows]

    def _mark_delivered(self, handle: str, ids: list[str]) -> None:
        """A message moved to another mailbox meanwhile (run-use, rehome_mail) is that one's to
        deliver."""
        if not ids:
            return
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE messages SET delivered_at=?"
                f" WHERE to_handle=? AND id IN ({','.join('?' * len(ids))})",
                (now_ms(), handle, *ids),
            )

    # ------------------------------------------------------------------ deliver

    def hold_of(self, ref: WorkerRef | None) -> Hold | None:
        """What mail to this agent waits for now; None when nothing does."""
        if ref is None:
            return None
        return self.backends.of(ref).hold(ref)  # type: ignore[attr-defined]

    def waiter_takes(self, handle: str, mtype: str) -> bool:
        return any(w.takes(mtype) for w in self._waiters.get(handle, ()))

    async def deliver(self, handle: str) -> int:
        """Wake `handle` for its held mail. Returns how many messages were handed over."""
        self._hook_pty()
        async with self._lock(handle):
            ref = self.ref_for_handle(handle)
            if ref is not None and ref.mode == "terminal":
                rested = getattr(self.backends.of(ref), "rested", None)
                if rested is not None:
                    rested(ref)
            self._gate_chat()
            pending = self._owed(handle)
            if not pending:
                self._disarm(handle)
                return 0
            taken = False
            for w in self._waiters.get(handle, ()):
                if any(w.takes(m.type.value) for m in pending):
                    w.event.set()  # that check returns the whole batch; nothing is typed
                    taken = True
            if taken:
                return 0
            # messages handed over so far; on an error the rest stays held for the next wake
            done: list[str] = []
            try:
                if ref is not None:
                    await self.backends.of(ref).wake(ref, pending, done)
                elif handle.partition(":")[0] in ("bot", "bot-chat"):
                    await self._wake_bot(handle, pending, done)
                elif handle == "owner":
                    done += self._wake_owner(pending)
            except RpcError as e:
                log.info("mail to %s held: %s", handle, e.message)
            except Exception:
                # the mail is stored; its sender must not see an error for a failed wake
                log.exception("waking %s failed; its mail stays held", handle)
            self._mark_delivered(handle, done)
            left = [m for m in pending if m.id not in done and m.id not in self._in_chat]
        if left:
            await self._held(handle, ref, left)
        else:
            self._disarm(handle)
        return len(done)

    async def _wake_bot(self, handle: str, pending: list[Message], done: list[str]) -> None:
        bots = self._svc("bots")
        if bots is None:
            return
        kind, _, ref = handle.partition(":")
        bot_chat_id = None
        if kind == "bot-chat":
            found = bots.bot_of_caller(handle)
            if not found:
                return
            bot, bc = found
            bot_chat_id = bc.id
        else:
            bot = bots.get_bot(ref)
        for m in pending:
            # bot item mail names the item's own chat, and lands there while it takes mail, else
            # in the Home Chat; other bot: mail goes to the Home Chat
            # orca: tmp/orca/src/main/bots/bot-mail-chat.ts:15-27 (botMailSession)
            target = bot_chat_id or (m.payload or {}).get("bot_chat_id") or None
            banner = text.format_message_banner(m)
            display = text.mail_display(m)
            with self.through_chat(m, handle, banner, done, bots):
                try:
                    await bots.wake(
                        bot.id, banner, bot_chat_id=target, author="pepo", display=display
                    )
                except RpcError as e:
                    if target is None or target == bot_chat_id or e.code not in CHAT_GONE:
                        raise
                    # the item's chat was closed or removed since: its Home Chat takes the mail
                    await bots.wake(
                        bot.id, banner, bot_chat_id=None, author="pepo", display=display
                    )

    def _wake_owner(self, pending: list[Message]) -> list[str]:
        att = self._svc("attention")
        if att is None:
            return [m.id for m in pending]  # nothing to wake; the inbox still lists them
        for m in pending:
            mtype = m.type.value
            outcome = (m.payload or {}).get("outcome")
            if mtype in ("question", "escalation", "decision_gate"):
                kind = "needs_you"
            elif outcome == "failed":
                kind = "failed"
            else:
                kind = "done"
            att.record(kind=kind, subject=f"message:{m.id}", title=m.subject, body=m.body or None)
        return [m.id for m in pending]

    # ------------------------------------------------------------------ mail in a chat's queue

    def _owed(self, handle: str) -> list[Message]:
        """Held mail that can be handed over now: not what waits in a chat's queue already, nor
        what a finished chat worker can only take as its next Task (followup.py)."""
        held = [m for m in self._pending(handle) if m.id not in self._in_chat]
        if handle.startswith("chat:") and held:
            d = self.worker_dispatch_of(handle)
            if d is not None and d["supervised"] and d["status"] not in ACTIVE_DISPATCH:
                return [m for m in held if not for_a_task(m)]
        return held

    @contextlib.contextmanager
    def through_chat(
        self, m: Message, handle: str, banner: str, done: list[str], bots: Any = None
    ) -> Iterator[None]:
        """Around the send of one message into a chat. It is delivered when its turn starts
        (_chat_event); a service that shows no queue has taken it with the send."""
        d = self.worker_dispatch_of(handle, active_only=True)
        mail = ChatMail(m.id, handle, banner, d["id"] if d is not None else None)
        self._in_chat[m.id] = mail
        try:
            yield
        except BaseException:
            self._in_chat.pop(m.id, None)
            raise
        if mail.seq is not None or self._queued_by_bots(bots, handle, banner):
            return
        if self._in_chat.pop(m.id, None) is not None:
            done.append(m.id)

    def _queued_by_bots(self, bots: Any, handle: str, banner: str) -> bool:
        """BotService keeps a busy bot's messages itself; its chat stores them later."""
        queued = getattr(bots, "queued", None)
        return queued is not None and any(banner in queued(c) for c in self._chats_of(handle))

    def _chats_of(self, handle: str) -> list[str]:
        kind, _, ref = handle.partition(":")
        if kind == "bot-chat":
            sql = "SELECT chat_session_id FROM bot_chats WHERE id=?"
        else:
            sql = (
                "SELECT bc.chat_session_id FROM bot_chats bc JOIN bots b ON b.id = bc.bot_id"
                " WHERE b.id=?1 OR b.name=?1 COLLATE NOCASE"
            )
        return [r[0] for r in self.conn.execute(sql, (ref,))]

    def _gate_chat(self) -> None:
        chat = self._svc("chat")
        if chat is not None and getattr(chat, "queue_gate", self) is None:
            chat.queue_gate = self._still_owed

    def _mail_at(self, chat_id: str, seq: int) -> ChatMail | None:
        return next(
            (w for w in self._in_chat.values() if w.chat_id == chat_id and w.seq == seq), None
        )

    def _still_owed(self, chat_id: str, seq: int) -> bool:
        """ChatManager.queue_gate: the last look before a turn takes the mail. Not when it was read
        or moved meanwhile (run-use, rehome_mail), nor when the Dispatch it was sent to ended or is
        being stopped: it is held mail again."""
        w = self._mail_at(chat_id, seq)
        if w is None:
            return True
        row = self.conn.execute("SELECT * FROM messages WHERE id=?", (w.id,)).fetchone()
        owed = row is not None and not row["read"] and row["delivered_at"] is None
        here = owed and row["to_handle"] == w.handle
        if here and w.dispatch_id is not None:
            d = self._dispatch_row(w.dispatch_id)
            here = (
                d is not None
                and d["status"] in ACTIVE_DISPATCH
                and d["worker_state"] not in ("stopping", "stop_unknown")
            )
        if here:
            return True
        self._in_chat.pop(w.id, None)
        if owed and not self._closed:
            self._spawn(self.deliver(row["to_handle"]))
        return False

    def _chat_event(self, topic: str, data: Any) -> None:
        """daemon.add_listener(["chat.event"]); in the same step as the chat's own change."""
        ev = data.get("event") or {}
        if self._closed or ev.get("kind") not in (
            "user_message",
            "turn_started",
            "turn_finished",
            "system",
        ):
            return
        chat_id, d = ev["chat_id"], ev.get("data") or {}
        if ev["kind"] == "user_message":
            for w in self._in_chat.values():
                if w.seq is None and w.text == d.get("text"):
                    w.chat_id, w.seq = chat_id, ev["seq"]
                    return
        elif ev["kind"] == "turn_started":
            self._reading.pop(chat_id, None)
            w = self._mail_at(chat_id, d.get("message") or 0)
            if w is not None:
                del self._in_chat[w.id]
                self._reading[chat_id] = w
                self._mark_delivered(w.handle, [w.id])
        elif ev["kind"] == "turn_finished":
            w = self._reading.pop(chat_id, None)
            if w is not None and (d.get("not_sent") or d.get("unread")):
                with self.daemon.store.tx() as c:
                    c.execute("UPDATE messages SET delivered_at=NULL WHERE id=?", (w.id,))
                if d.get("not_sent"):
                    self._in_chat[w.id] = w  # back at the head of the queue
                else:
                    self._dropped.setdefault(chat_id, set()).add(w.handle)
            for handle in self._dropped.pop(chat_id, ()):
                self._disarm(handle)
                self._arm(handle, REDELIVER_S)
        else:
            for seq in d.get("messages") or ():
                w = self._mail_at(chat_id, seq)
                if w is not None:
                    del self._in_chat[w.id]
                    self._dropped.setdefault(chat_id, set()).add(w.handle)
                    self._arm(w.handle, self.late_recheck_s)  # if its turn never ends

    # ------------------------------------------------------------------ mail that stays held

    async def _held(self, handle: str, ref: WorkerRef | None, left: list[Message]) -> None:
        hold = self.hold_of(ref)
        if hold is not None and hold.kind == "unsupported":
            return  # only its own check reads it; the sender was told
        if hold is not None and hold.kind == "gone":
            self._disarm(handle)
            await self._bounce(handle, "ended", "")
            return
        terminal = ref is not None and ref.mode == "terminal"
        self._arm(handle, self.hold_recheck_s if terminal else self.late_recheck_s)
        if (
            hold is not None
            and hold.kind not in TURN_HOLDS
            and now_ms() - left[0].created_at > self.held_bounce_ms
        ):
            await self._bounce(handle, "held", text.describe_hold(handle, hold) or "")

    def _arm(self, handle: str, delay: float) -> None:
        if self._closed or handle in self._rechecks:
            return

        def again() -> None:
            self._rechecks.pop(handle, None)
            if not self._closed:
                self._spawn(self.deliver(handle))

        self._rechecks[handle] = asyncio.get_running_loop().call_later(delay, again)

    def _disarm(self, handle: str) -> None:
        timer = self._rechecks.pop(handle, None)
        if timer is not None:
            timer.cancel()

    async def _bounce(self, handle: str, kind: str, reason: str) -> None:
        """Tell the worker's coordinator, once per batch, about mail the worker has not read. An
        agent that is no worker has only the user to tell."""
        rows = self.conn.execute(
            f"SELECT * FROM messages WHERE to_handle=? AND {self._unread_sql(handle)} AND type != ?"
            f" AND NOT {PASSIVE_SQL}"
            " AND id NOT LIKE 'msg_undelivered_%' ORDER BY seq",
            (handle, MessageType.HEARTBEAT.value),
        ).fetchall()
        if not rows:
            return
        d = self.worker_dispatch_of(handle)
        if kind == "held" and (d is None or d["status"] not in ACTIVE_DISPATCH):
            return
        latest = rows[-1]
        digest = hashlib.sha256(json.dumps([handle, kind, latest["id"]]).encode()).hexdigest()[:24]
        mid = f"msg_undelivered_{digest}"
        if self.conn.execute("SELECT 1 FROM messages WHERE id=?", (mid,)).fetchone():
            return
        to = (d["creator_handle"] if d is not None else None) or "owner"
        coordinator = self.hold_of(self.ref_for_handle(to))
        if to == handle or (coordinator is not None and coordinator.kind == "gone"):
            to = "owner"
        who = f"The worker of task {d['task_id']}" if d is not None and kind != "held" else handle
        if d is not None and kind == "held":
            who = f"the worker of task {d['task_id']}"
        did = d["id"] if d is not None else None
        self._insert_message(
            frm=f"dispatch:{did}" if did else handle,
            to=to,
            subject=text.BOUNCE_SUBJECTS[kind if d is not None else "closed"],
            body=text.describe_bounce(kind, who, did, len(rows), latest["subject"], reason),
            mtype=MessageType.ESCALATION.value,
            priority="high",
            run_id=d["run_id"] if d is not None else latest["run_id"],
            payload={
                **({"dispatch_id": did} if did else {}),
                "undelivered": kind,
                "unread_count": len(rows),
                "latest_message_id": latest["id"],
            },
            thread_id=None,
            msg_id=mid,
        )
        await self.deliver(to)

    def _hook_pty(self) -> None:
        """A terminal that closes leaves its unread mail behind: look at it then, not at the next
        send (PtyService.add_exit_listener)."""
        pty = self._svc("pty")
        if self._pty_hooked or pty is None:
            return
        self._pty_hooked = True
        listen = getattr(pty, "add_exit_listener", None)
        if listen is not None:
            listen(self._terminal_exited)

    def _terminal_exited(self, terminal_id: str, exit_code: int | None) -> None:
        if not self._closed:
            self._spawn(self._bounce(f"terminal:{terminal_id}", "ended", ""))
            self._spawn(self.settle_plain_exit(terminal_id))  # type: ignore[attr-defined]

    # ------------------------------------------------------------------ moves and restarts

    def rehome_mail(self, old_handle: str, new_handle: str) -> int:
        """A worker moved to a new terminal (reopened, or a fresh agent took over): its mail
        follows it, so nothing waits on a closed terminal, replies to what it wrote reach it, and
        its own workers report to it. Returns how many unread messages moved."""
        if old_handle == new_handle:
            return 0
        with self.daemon.store.tx() as c:
            moved = c.execute(
                "UPDATE messages SET to_handle=?, delivered_at=NULL WHERE to_handle=?"
                f" AND {self._unread_sql(old_handle)}"
                f" AND NOT {PASSIVE_SQL}",
                (new_handle, old_handle),
            ).rowcount
            for table, column in (
                ("messages", "to_handle"),
                ("messages", "from_handle"),
                ("decision_gates", "asker"),
                ("dispatch_contexts", "creator_handle"),
                ("runs", "coordinator_handle"),
            ):
                c.execute(
                    f"UPDATE {table} SET {column}=? WHERE {column}=?", (new_handle, old_handle)
                )
        self._disarm(old_handle)
        if moved and not self._closed:
            self._spawn(self.deliver(new_handle))
        return moved

    async def redrive(self) -> None:
        """Deliver mail held for handles that can take it now (daemon start, late services)."""
        self._hook_pty()
        rows = self.conn.execute(
            "SELECT DISTINCT to_handle FROM messages WHERE read=0 AND delivered_at IS NULL"
        ).fetchall()
        for r in rows:
            hold = self.hold_of(self.ref_for_handle(r[0]))
            if hold is not None and hold.kind == "gone":
                # its worker may be brought back first, and then the mail moves with it
                self._arm(r[0], RESTART_BOUNCE_S)
                continue
            await self.deliver(r[0])

    # implemented in mail.py
    def _insert_message(self, **kw: Any) -> Message:
        raise NotImplementedError


def for_a_task(m: Message) -> bool:
    """Mail sent to a Dispatch that only work can answer (worker_records.FOLLOW_UP_TYPES)."""
    to = (m.payload or {}).get("addressed_to")
    return (
        isinstance(to, str)
        and to.startswith("dispatch:")
        and m.type.value in ("status", "dispatch", "handoff")
    )
