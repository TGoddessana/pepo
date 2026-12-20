"""bot.item.* handlers, the Needs you source "items", and item mail delivery (lane G).

Loaded by pepo.bots.rpc after core_rpc (lane F), so service("bots") is there when lane F is.
Without it, identity and bot refs fall back to reading the bots / bot_chats tables, and mail waits
in the outbox (bot_item_events.mail = 'owed') until a delivery path exists.

Who may do what (orca: tmp/orca/src/main/bots/bot-items-tables.ts:182-198,309-332):
- a "bot-chat:<id>" caller acts as its bot, from that chat, on its own items;
- the owner adds for a bot (--bot), answers, comments, sets, closes and snoozes;
- any other caller (a worker's terminal or chat) reads and links its work to open items.

Answer delivery (docs/02 section 3; orca: bot-items-owner.ts:52-133, bots-items-mail.ts:129-246):
the owner's answer is a comment owing the item's chat a mail; it moves Needs you to In progress
in the same write. The mail goes out through service("orchestration").send(to="bot:<name>") when
lane I is present, else service("bots").wake(bot_id, text, bot_chat_id=<item's chat>), and is
marked sent on success. Owed mail is retried at daemon start and after every item write.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from pepo.bots.display import pepo_display
from pepo.contracts.models import BotItem, ItemActor
from pepo.contracts.rpc import (
    BotActivityEvent,
    ErrorCode,
    ItemAddParams,
    ItemAnswerParams,
    ItemChangedEvent,
    ItemCloseParams,
    ItemCommentParams,
    ItemLinkParams,
    ItemList,
    ItemListParams,
    ItemRef,
    ItemSetParams,
    ItemShow,
    RpcError,
)
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method
from pepo.contracts.status import ItemErrorCode, ItemLinkKind, ItemStatus

from .items import (
    OWNER,
    ItemStore,
    Mail,
    SetInput,
    WriteOutcome,
    bot_actor,
    pepo_actor,
)
from .items_ask import answers_text, check_answers, question_line
from .items_errors import ItemError, invalid
from .items_mail import MAIL_SENDER, change_mail, is_self_echo

log = logging.getLogger("pepo.bots.items")

SERVICE = "items"


# ------------------------------------------------------------------------------- runtime


class ItemsRuntime:
    """service("items"): the store plus delivery. Lane I may call `link_started_worker`."""

    def __init__(self, daemon: DaemonContext):
        self.daemon = daemon
        self.store = ItemStore(daemon.store)
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._snooze_timer: asyncio.TimerHandle | None = None

    # ---------------------------------------------------------- attention

    def attention_changed(self) -> None:
        if self.daemon.has_service("attention"):
            self.daemon.service("attention").changed()
        self._arm_snooze_timer()

    def _arm_snooze_timer(self) -> None:
        """Needs you hides snoozed items; recompute when the next one comes back."""
        if self._snooze_timer is not None:
            self._snooze_timer.cancel()
            self._snooze_timer = None
        nxt = self.store.next_snooze_end()
        if nxt is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay = max(0.0, (nxt - self.store.now()) / 1000) + 0.05
        self._snooze_timer = loop.call_later(min(delay, 86_400), self.attention_changed)

    def record(self, kind: str, item: BotItem, title: str, notify: bool) -> None:
        if not self.daemon.has_service("attention"):
            return
        try:
            self.daemon.service("attention").record(
                kind=kind, subject=f"item:{item.uid}", title=title, body=item.title, notify=notify
            )
        except Exception:
            log.exception("activity record failed for item %s", item.number)

    # ---------------------------------------------------------- mail

    async def deliver_owed(self) -> int:
        """Send every owed mail it can; returns how many were sent. One drain at a time."""
        sent = 0
        async with self._lock:
            after = 0
            while True:
                mails = self.store.owed_mail(after)
                if not mails:
                    break
                for m in mails:
                    after = max(after, m.action)
                    if await self._deliver(m):
                        self.store.mark_mail_sent(m.event_ids)
                        sent += 1
        return sent

    async def _deliver(self, m: Mail) -> bool:
        msg = change_mail(m.changes)
        if msg is None or is_self_echo(m.owner_bot_id, m.changes):
            return True  # nothing worth a mail, or the bot's own echo, owes nothing
        subject, body = msg
        item = m.changes[0][1]
        d = self.daemon
        payload = {
            "bot_items": [
                {"uid": it.uid, "number": it.number, "event_id": f"e{ev.id}", "kind": ev.kind}
                for ev, it in m.changes
            ],
            "bot_chat_id": m.chat_id or None,
        }
        try:
            if d.has_service("orchestration") and item.owner_name:
                # orca sends item mail as type 'status' (bots-items-mail.ts:207); messages.type
                # has no 'answer'.
                await d.service("orchestration").send(
                    frm=MAIL_SENDER,
                    to=f"bot:{item.owner_name}",
                    subject=subject,
                    body=body,
                    type="status",
                    payload=payload,
                )
                return True
            if d.has_service("bots"):
                await d.service("bots").wake(
                    m.owner_bot_id,
                    f"{subject}\n\n{body}",
                    bot_chat_id=m.chat_id or None,
                    author="pepo",
                    display=pepo_display("mail", subject, body),
                )
                return True
        except Exception as e:  # paused bot, chat gone: stays owed, retried later
            log.info("item mail for %s not delivered yet: %s", m.owner_bot_id, e)
            return False
        return False

    def link_started_worker(
        self, uid: str, dispatch_id: str, bot_id: str | None, bot_chat_id: str | None
    ) -> None:
        """`worker-start --item` (lane I): link the dispatch, maybe move the item to In progress,
        then publish and mail like any other write."""
        before = self.store.get(uid)
        eid = self.store.link_started_worker(uid, dispatch_id, bot_id, bot_chat_id)
        if eid is None:
            return
        item = self.store.get(uid)
        events = self.store.events(uid, after=before.last_event_id)
        self.daemon.publish(
            "bot.item.changed", ItemChangedEvent(item=item, event=events[-1] if events else None)
        )
        self.attention_changed()
        self.spawn(self.deliver_owed())

    def spawn(self, coro: Any) -> None:
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            coro.close()
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def close(self) -> None:
        if self._snooze_timer is not None:
            self._snooze_timer.cancel()
        for t in list(self._tasks):
            t.cancel()


async def setup(daemon: DaemonContext) -> None:
    rt = ItemsRuntime(daemon)
    daemon.register_service(SERVICE, rt)
    if daemon.has_service("attention"):
        daemon.service("attention").add_source("items", rt.store.needs_you_entries)
    rt._arm_snooze_timer()
    rt.spawn(rt.deliver_owed())  # retry what a crash or a paused bot left owed


async def shutdown(daemon: DaemonContext) -> None:
    if daemon.has_service(SERVICE):
        daemon.service(SERVICE).close()


def _rt(cc: CallContext) -> ItemsRuntime:
    if not cc.daemon.has_service(SERVICE):
        raise RpcError(ErrorCode.UNAVAILABLE, "bot items are not set up")
    return cc.daemon.service(SERVICE)


# ------------------------------------------------------------------------------- identity


@dataclass
class Who:
    actor: ItemActor
    bot_id: str | None = None  # the calling bot
    chat_id: str | None = None

    @property
    def is_owner(self) -> bool:
        return self.actor.kind == "owner"


def _who(cc: CallContext) -> Who:
    if cc.is_owner:
        return Who(OWNER)
    if cc.caller.startswith("bot-chat:"):
        d = cc.daemon
        res = None
        if d.has_service("bots"):
            res = d.service("bots").bot_of_caller(cc.caller)
            if res is not None:
                bot, chat = res
                return Who(bot_actor(bot.id, chat.id), bot.id, chat.id)
        else:
            chat_id = cc.caller.split(":", 1)[1]
            row = d.store.conn.execute(
                "SELECT bot_id FROM bot_chats WHERE id=?", (chat_id,)
            ).fetchone()
            if row is not None:
                return Who(bot_actor(row[0], chat_id), row[0], chat_id)
        raise RpcError(ErrorCode.REFUSED, f"{cc.caller} is no bot chat")
    return Who(pepo_actor(cc.caller))


@dataclass
class BotRef:
    id: str
    name: str
    home_chat_id: str | None


def _bot(cc: CallContext, ref: str) -> BotRef:
    d = cc.daemon
    if d.has_service("bots"):
        b = d.service("bots").get_bot(ref)
        return BotRef(b.id, b.name, b.home_chat_id)
    row = d.store.conn.execute(
        "SELECT id, name, home_chat_id FROM bots WHERE id=? OR name=? COLLATE NOCASE", (ref, ref)
    ).fetchone()
    if row is None:
        raise RpcError(ErrorCode.NOT_FOUND, f"No bot {ref}.")
    return BotRef(row[0], row[1], row[2])


async def _home_chat(cc: CallContext, bot: BotRef) -> str:
    d = cc.daemon
    if d.has_service("bots"):
        chat = await d.service("bots").ensure_chat(bot.id, kind="home")
        return chat.id
    return bot.home_chat_id or ""


def _uid(cc: CallContext, number: int | None, bot: str | None, uid: str | None = None) -> str:
    """The item's uid from its number, or its uid (ItemRef.uid: Needs you entries carry it)."""
    rt = _rt(cc)
    if uid is not None:
        if rt.store.row(uid) is None:
            raise ItemError(ItemErrorCode.NOT_FOUND, f"No item {uid}.")
    elif number is not None:
        uid = rt.store.require_number(number)
    else:
        raise invalid("Name the item: a number or a uid.")
    if bot is not None:
        owner = rt.store.row(uid)
        b = _bot(cc, bot)
        if owner is None or owner["owner_bot_id"] != b.id:
            raise ItemError(ItemErrorCode.NOT_FOUND, f"{b.name} has no item {number or uid}.")
    return uid


# ------------------------------------------------------------------------------- after a write


async def _after_write(
    cc: CallContext, out: WriteOutcome, who: Who, before: dict[str, Any] | None
) -> BotItem:
    rt = _rt(cc)
    item = rt.store.get(out.uid)
    if out.event_id is None:
        return item
    events = rt.store.events(item.uid, after=(before or {}).get("last_event_id", 0))
    cc.daemon.publish(
        "bot.item.changed", ItemChangedEvent(item=item, event=events[-1] if events else None)
    )
    rt.attention_changed()
    prev = (before or {}).get("status")
    prev_ask = (before or {}).get("ask")
    if item.status == ItemStatus.NEEDS_YOU and (
        prev != ItemStatus.NEEDS_YOU or (item.ask and item.ask.event_id != prev_ask)
    ):
        line = (
            question_line(item.ask.questions[0].text)
            if item.ask and item.ask.questions
            else question_line(item.ask.context or "")
            if item.ask
            else ""
        )
        who_name = item.owner_name or "a bot"
        rt.record("needs_you", item, f"{who_name} needs you · #{item.number} {line}".strip(), True)
    elif item.status == ItemStatus.DONE and prev != ItemStatus.DONE:
        rt.record("done", item, f"#{item.number} {item.title} · done", False)
    if who.actor.kind == "bot":
        status, text = (
            ("waiting", f"asked you #{item.number}")
            if item.status == ItemStatus.NEEDS_YOU
            else ("working", item.title)
        )
        cc.daemon.publish(
            "bot.activity",
            BotActivityEvent(bot_id=item.owner_bot_id, bot_chat_id=who.chat_id, status=status,
                             text=text),
        )  # fmt: skip
    await rt.deliver_owed()
    return item


def _before(cc: CallContext, uid: str) -> dict[str, Any]:
    it = _rt(cc).store.get(uid)
    return {
        "status": it.status,
        "last_event_id": it.last_event_id,
        "ask": it.ask.event_id if it.ask else None,
    }


# ------------------------------------------------------------------------------- handlers


@rpc_method("bot.item.add")
async def item_add(cc: CallContext, p: ItemAddParams) -> BotItem:
    who = _who(cc)
    if who.is_owner:
        if not p.bot:
            raise invalid("--bot names the bot to add the item for.")
        bot = _bot(cc, p.bot)
        owner_bot_id, chat_id = bot.id, await _home_chat(cc, bot)
    elif who.bot_id is not None:
        if p.bot is not None and _bot(cc, p.bot).id != who.bot_id:
            # orca's `--for bot:<name>` request mail is not ported yet.
            raise ItemError(ItemErrorCode.NOT_OWNER, "A bot adds items for itself only.")
        owner_bot_id, chat_id = who.bot_id, who.chat_id or ""
    else:
        raise ItemError(ItemErrorCode.NOT_OWNER, "Only a bot's chat or its owner adds items.")
    out = _rt(cc).store.add(
        owner_bot_id=owner_bot_id,
        chat_id=chat_id,
        title=p.title,
        description=p.description,
        done_means=p.done_means,
        status=ItemStatus(p.status),
        actor=who.actor,
        links=p.links,  # one write, so one mail (orca `bot item add --link`)
    )
    return await _after_write(cc, out, who, None)


@rpc_method("bot.item.set")
async def item_set(cc: CallContext, p: ItemSetParams) -> BotItem:
    who = _who(cc)
    uid = _uid(cc, p.number, p.bot)
    before = _before(cc, uid)
    ch = SetInput(
        status=p.status,
        title=p.title,
        description=p.description,
        done_means=p.done_means,
        note=p.note,
        reason=p.reason,
        comment=p.comment,
        ask=p.ask,
        force=p.force,
        expected_version=p.expected_version,
    )
    out = _rt(cc).store.set(uid, ch, who.actor)
    return await _after_write(cc, out, who, before)


async def _close(cc: CallContext, p: ItemCloseParams, to: ItemStatus) -> BotItem:
    who = _who(cc)
    uid = _uid(cc, p.number, p.bot)
    before = _before(cc, uid)
    out = _rt(cc).store.close(uid, to, who.actor, note=p.note, reason=p.reason, force=p.force)
    return await _after_write(cc, out, who, before)


@rpc_method("bot.item.done")
async def item_done(cc: CallContext, p: ItemCloseParams) -> BotItem:
    return await _close(cc, p, ItemStatus.DONE)


@rpc_method("bot.item.cancel")
async def item_cancel(cc: CallContext, p: ItemCloseParams) -> BotItem:
    return await _close(cc, p, ItemStatus.CANCELED)


@rpc_method("bot.item.comment")
async def item_comment(cc: CallContext, p: ItemCommentParams) -> BotItem:
    who = _who(cc)
    uid = _uid(cc, p.number, p.bot)
    before = _before(cc, uid)
    store = _rt(cc).store
    if who.is_owner:
        out = store.owner_comment(uid, p.text)
    else:
        out = store.comment(uid, p.text, who.actor)
    return await _after_write(cc, out, who, before)


@rpc_method("bot.item.link")
async def item_link(cc: CallContext, p: ItemLinkParams) -> BotItem:
    who = _who(cc)
    uid = _uid(cc, p.number, p.bot)
    before = _before(cc, uid)
    ref = p.ref if p.kind == ItemLinkKind.URL else f"{p.kind.value}:{p.ref}"
    out = _rt(cc).store.link(uid, [ref], who.actor)
    return await _after_write(cc, out, who, before)


@rpc_method("bot.item.list")
async def item_list(cc: CallContext, p: ItemListParams) -> ItemList:
    who = _who(cc)
    bot_id = _bot(cc, p.bot).id if p.bot else who.bot_id
    items = _rt(cc).store.list(
        bot_id=bot_id, statuses=p.status, include_closed=p.include_closed, limit=p.limit
    )
    return ItemList(items=items)


@rpc_method("bot.item.show")
async def item_show(cc: CallContext, p: ItemRef) -> ItemShow:
    uid = _uid(cc, p.number, p.bot, p.uid)
    store = _rt(cc).store
    return ItemShow(item=store.get(uid), events=store.events(uid))


@rpc_method("bot.item.answer")
async def item_answer(cc: CallContext, p: ItemAnswerParams) -> BotItem:
    """The owner answers a Needs you ask (and/or snoozes the item)."""
    who = _who(cc)
    if not who.is_owner:
        raise ItemError(ItemErrorCode.NOT_OWNER, "Only the owner answers an item's question.")
    uid = _uid(cc, p.number, p.bot)
    store = _rt(cc).store
    item = store.get(uid)
    before = _before(cc, uid)
    ask = None
    if item.ask is not None and item.ask.questions:
        ask = {"questions": [q.model_dump(mode="json") for q in item.ask.questions]}
    check_answers(ask, p.answers)
    text = answers_text(ask, p.answers)
    if p.comment and p.comment.strip():
        text = f"{text}\n\n{p.comment}" if text else p.comment
    if not text and p.snooze_until is None:
        raise invalid("Answer at least one question, comment, or snooze.")
    out = WriteOutcome(uid, None, unchanged=True)
    if text:
        if item.status != ItemStatus.NEEDS_YOU:
            raise ItemError(
                ItemErrorCode.ITEM_CHANGED, f"Item {item.number} is no longer waiting on you."
            )
        extra = {"picks": p.answers} if p.answers else None
        question = item.ask.event_id if item.ask and item.ask.questions else None
        out = store.owner_comment(uid, text, question_event_id=question, extra=extra)
    if p.snooze_until is not None:
        until = p.snooze_until if p.snooze_until > 0 else None
        snoozed = store.snooze(uid, until)
        if snoozed.event_id is not None:
            out = snoozed if out.event_id is None else out
    return await _after_write(cc, out, who, before)
