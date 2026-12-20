"""Bot group rooms: who a post wakes, one reserved turn per member, mention hand-offs, Stop.

The flow (docs/02 section 2 flowchart, orca refs per step):
  post      -> audience (contracts.mentions.bot_group_audience; bot-group-delivery.ts:38)
            -> reserve one turn per target (bot-group-turn-reservation.ts:14)
            -> deliver to each member's own chat, in parallel: unseen history + the post
               (bot-group-delivery.ts:225, bot-group-turn-body.ts)
  turn end  -> the member's final text becomes its room line; @names in it (code and quotes
               ignored) wake members that are active, not stopped, not paused
               (bot-group-mention-handoffs.ts:74)
  Stop      -> stopped_through_seq = newest line: chains rooted at or before it end, queued turns
               are dropped, working ones interrupted (bot-group-stop.ts:12)

Turn records live in memory (a daemon restart ends every chat turn anyway); the members row's
`turn` column mirrors them for readers. Talks to lanes E/F only through ChatService and BotService.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Any

from pepo.contracts.mentions import (
    GroupMentionError,
    NamedBot,
    Room,
    blank_markdown_code,
    bot_group_audience,
    bot_group_reply_mentions,
)
from pepo.contracts.models import BotGroup, BotGroupMember, BotGroupMessage
from pepo.contracts.rpc import (
    ErrorCode,
    GroupList,
    GroupMembers,
    GroupMessageEvent,
    GroupPosted,
    RpcError,
)
from pepo.contracts.runtime import BotService, ChatService, DaemonContext
from pepo.contracts.status import GROUP_HISTORY_MAX_MESSAGES, GroupReplyMode

from . import groups_context as ctxmod
from .display import pepo_display
from .groups_store import GroupStore

log = logging.getLogger("pepo.bots.groups")

SERVICE = "bot_groups"


@dataclass
class Turn:
    """One member turn: the room line it serves and the person's post its chain started from."""

    group_id: str
    bot_id: str
    serves_seq: int
    root_seq: int
    handoff_from: str | None = None  # speaker bot id when a reply's @mention woke it
    mention_at: int = 0  # where the speaker's full reply names this member
    speaker_reply: str | None = None  # the speaker's full reply (the room keeps its tail)
    chat_id: str | None = None


@dataclass
class Slot:
    """A member's turn state: `current` is reserved until delivered, then working; while it works
    one more turn may be queued (later wakes fold into it)."""

    current: Turn | None = None
    working: bool = False
    queued: Turn | None = None

    @property
    def state(self) -> str:
        if self.current is None:
            return "idle"
        return "working" if self.working else "reserved"


@dataclass
class GroupRuntime:
    daemon: DaemonContext
    db: GroupStore = field(init=False)
    slots: dict[tuple[str, str], Slot] = field(default_factory=dict)
    locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    chat_locks: dict[tuple[str, str], asyncio.Lock] = field(default_factory=dict)
    tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    hooked: bool = False

    def __post_init__(self) -> None:
        self.db = GroupStore(self.daemon.store)

    # ---------------------------------------------------------------- services

    def chat(self) -> ChatService | None:
        return self.daemon.service("chat") if self.daemon.has_service("chat") else None

    def bots(self) -> BotService | None:
        return self.daemon.service("bots") if self.daemon.has_service("bots") else None

    def hook(self) -> None:
        """Listen for member turn ends once ChatService exists (it may arrive after setup)."""
        chat = self.chat()
        if chat is not None and not self.hooked:
            chat.on_turn_end(self.on_turn_end)
            self.hooked = True

    def _need_bots(self) -> BotService:
        self.hook()
        bots = self.bots()
        if bots is None:
            raise RpcError(ErrorCode.UNAVAILABLE, "bots are not available")
        return bots

    def _lock(self, group_id: str) -> asyncio.Lock:
        return self.locks.setdefault(group_id, asyncio.Lock())

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def idle(self) -> None:
        """Wait until no delivery or hand-off is in flight (tests, shutdown)."""
        while self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)

    async def close(self) -> None:
        for task in list(self.tasks):
            task.cancel()
        await self.idle()

    def _publish(self, msg: BotGroupMessage) -> None:
        group = self.db.get(msg.group_id)
        self.daemon.publish("bot.group.message", GroupMessageEvent(message=msg, group=group))

    @staticmethod
    def _room(group: BotGroup) -> Room:
        return Room(
            member_ids=tuple(m.bot_id for m in group.members),
            reply_mode=group.reply_mode,
            default_bot_id=group.default_bot_id,
        )

    @staticmethod
    def _member(group: BotGroup, bot_id: str) -> BotGroupMember | None:
        return next((m for m in group.members if m.bot_id == bot_id), None)

    def _bot_list(self) -> list[Any]:
        bots = self.bots()
        return list(bots.list_bots()) if bots is not None else []

    def _set_turn(self, group_id: str, bot_id: str) -> None:
        slot = self.slots.get((group_id, bot_id)) or Slot()
        self.db.set_member(group_id, bot_id, turn=slot.state)

    # ---------------------------------------------------------------- RPC operations

    async def create(
        self,
        name: str,
        bot_refs: list[str],
        reply_mode: GroupReplyMode,
        default_bot: str | None,
    ) -> BotGroup:
        bots = self._need_bots()
        ids = list(dict.fromkeys(bots.get_bot(ref).id for ref in bot_refs))
        default_id = bots.get_bot(default_bot).id if default_bot else None
        if default_id is not None and default_id not in ids:
            raise RpcError(ErrorCode.INVALID_PARAMS, "the default bot must be a member")
        if reply_mode == GroupReplyMode.BOT and default_id is None and ids:
            default_id = ids[0]
        return self.db.create(name, ids, reply_mode, default_id)

    def list(self) -> GroupList:
        self.hook()
        return GroupList(groups=self.db.list())

    async def members(self, ref: str, add: list[str], remove: list[str]) -> GroupMembers:
        group = self.db.get(ref)
        if add or remove:
            bots = self._need_bots()
            busy: list[str] = []
            async with self._lock(group.id):
                for r in add:
                    self.db.add_member(group.id, bots.get_bot(r).id)
                for r in remove:
                    bid = bots.get_bot(r).id
                    chat_id = self._cancel(group.id, bid)
                    if chat_id:
                        busy.append(chat_id)
                    self.db.remove_member(group.id, bid)
                    self.slots.pop((group.id, bid), None)
            await self._interrupt(busy)
            group = self.db.get(group.id)
        else:
            self.hook()
        return GroupMembers(group=group, messages=self.db.messages(group.id))

    async def post(self, ref: str, text: str) -> GroupPosted:
        """A person's post: store it, reserve a turn for each member it reaches, deliver.
        orca: tmp/orca/src/main/bots/bot-group-delivery.ts:38-127"""
        bots = self._need_bots()
        text = text.strip()
        if not text:
            raise RpcError(ErrorCode.INVALID_PARAMS, "message text is required")
        group = self.db.get(ref)
        if not group.members:
            raise RpcError(ErrorCode.REFUSED, "this group has no members")  # groupEmptyBeforeSend
        all_bots = list(bots.list_bots())
        named = [NamedBot(b.id, b.name) for b in all_bots]
        try:
            audience = bot_group_audience(text, self._room(group), named)
        except GroupMentionError as e:
            raise RpcError(ErrorCode.REFUSED, str(e), {"code": e.code}) from None
        paused = {b.id for b in all_bots if b.paused}
        if audience and self.chat() is None:
            raise RpcError(ErrorCode.UNAVAILABLE, "chat sessions are not available")
        woke = [b for b in audience if b not in paused]  # paused bots are skipped
        async with self._lock(group.id):
            msg = self.db.append(group.id, "owner", text, mentions=woke)
            for bid in woke:
                self._reserve(Turn(group.id, bid, serves_seq=msg.seq, root_seq=msg.seq))
        self._publish(msg)
        return GroupPosted(message=msg, woke=woke)

    async def stop(self, ref: str, bot_ref: str | None = None) -> None:
        """A person's Stop: the cutoff and the cancels are one room operation.
        orca: tmp/orca/src/main/bots/bot-group-stop.ts:12-70"""
        self.hook()
        group = self.db.get(ref)
        bot_id = None
        if bot_ref:
            bot_id = self._need_bots().get_bot(bot_ref).id
        busy: list[str] = []
        async with self._lock(group.id):
            self.db.stop(group.id, bot_id)
            for m in group.members:
                if bot_id is None or m.bot_id == bot_id:
                    chat_id = self._cancel(group.id, m.bot_id)
                    if chat_id:
                        busy.append(chat_id)
            msg = self.db.append(group.id, "pepo", "Stopped.")
        self._publish(msg)
        await self._interrupt(busy)

    # ---------------------------------------------------------------- turns

    def _reserve(self, turn: Turn) -> None:
        """One turn per target: a member that is idle gets this turn and its delivery starts; one
        still waiting for delivery takes the newer turn instead; one working queues it, later
        wakes folding into the queued one (history is read at delivery, so nothing is lost).
        Call with the group's lock held."""
        key = (turn.group_id, turn.bot_id)
        slot = self.slots.setdefault(key, Slot())
        if slot.current is None:
            slot.current = turn
            self._set_turn(*key)
            self._spawn(self._deliver(*key))
        elif not slot.working:
            slot.current = turn
        else:
            slot.queued = turn

    def _active(self, group: BotGroup, bot_id: str, root_seq: int) -> bool:
        """A member that is still in the room and has no Stop after the chain's root post.
        orca: bot-group-mention-handoffs.ts:93-99, bot-group-delivery.ts:178-186"""
        m = self._member(group, bot_id)
        return m is not None and m.stopped_through_seq < root_seq

    def _drop(self, key: tuple[str, str]) -> None:
        """The current turn will not run: start the queued one, if any."""
        slot = self.slots.get(key)
        if slot is None:
            return
        slot.current, slot.working, slot.queued = slot.queued, False, None
        if slot.current is not None:
            self._spawn(self._deliver(*key))
        self._set_turn(*key)

    def _cancel(self, group_id: str, bot_id: str) -> str | None:
        """Drop a member's reserved and queued turns; returns the chat to interrupt when its turn
        is working. Call with the lock held, interrupt after releasing it (the interrupt may end
        the turn and run on_turn_end at once)."""
        key = (group_id, bot_id)
        slot = self.slots.get(key)
        if slot is None:
            return None
        slot.queued = None
        if slot.current is not None and not slot.working:
            slot.current = None
            self._set_turn(*key)
        elif slot.current is not None and slot.current.chat_id:
            return slot.current.chat_id
        return None

    async def _interrupt(self, chat_ids: list[str]) -> None:
        chat = self.chat()
        if chat is None:
            return
        for chat_id in chat_ids:
            try:
                await chat.interrupt(chat_id)
            except Exception:
                log.exception("group stop: interrupt failed")

    async def _ensure_chat(self, group: BotGroup, bot_id: str) -> str:
        """The member's room chat, created once. Serialized per member: a Stop and a new post
        while the first chat is being created leave two delivery tasks for one member, and both
        must use the same chat (a turn on an unknown chat never ends the member's turn)."""
        key = (group.id, bot_id)
        async with self.chat_locks.setdefault(key, asyncio.Lock()):
            fresh = self.db.find(group.id) or group
            member = self._member(fresh, bot_id)
            if member is not None and member.chat_session_id:
                return member.chat_session_id
            bot_chat = await self._need_bots().ensure_chat(
                bot_id, kind="chat", title=f"group:{group.name}"
            )
            chat_id = bot_chat.chat_session_id
            self.db.set_member(group.id, bot_id, chat_session_id=chat_id)
            return chat_id

    async def _deliver(self, group_id: str, bot_id: str) -> None:
        """Send a member its reserved turn. orca: bot-group-delivery.ts:225-275"""
        key = (group_id, bot_id)
        prev_seen: int | None = None
        try:
            group = self.db.find(group_id)
            slot = self.slots.get(key)
            if group is None or slot is None or slot.current is None or slot.working:
                return
            chat_id = await self._ensure_chat(group, bot_id)
            async with self._lock(group_id):
                group = self.db.find(group_id)
                turn = slot.current
                if group is None or turn is None or slot.working:
                    return
                bot = next((b for b in self._bot_list() if b.id == bot_id), None)
                if bot is None or bot.paused or not self._active(group, bot_id, turn.root_seq):
                    self._drop(key)
                    return
                body = self._body(group, bot, turn)
                member = self._member(group, bot_id)
                prev_seen = member.seen_through_seq if member else 0
                seen = max(prev_seen, turn.serves_seq)
                turn.chat_id = chat_id
                original = self.db.message(turn.root_seq)
                display = pepo_display(
                    "group", group.name, original.text if original is not None else ""
                )
                slot.working = True
                self.db.set_member(group_id, bot_id, turn="working", seen_through_seq=seen)
            chat = self.chat()
            if chat is None:
                raise RpcError(ErrorCode.UNAVAILABLE, "chat sessions are not available")
            await chat.send(chat_id, body, author="pepo", display=display)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("group turn delivery failed")
            async with self._lock(group_id):
                slot = self.slots.get(key)
                if slot is not None and slot.current is not None:
                    self._drop(key)
                if prev_seen is not None:
                    # A turn that never ran is not where the member's unseen history starts.
                    # orca: tmp/orca/src/shared/bots/bot-group.ts:166-170 (`!turn.error`)
                    self.db.set_member(group_id, bot_id, seen_through_seq=prev_seen)
                name = next((b.name for b in self._bot_list() if b.id == bot_id), bot_id)
                msg = self.db.append(group_id, "pepo", f"{name} could not take its turn: {e}")
            self._publish(msg)

    def _body(self, group: BotGroup, bot: Any, turn: Turn) -> str:
        names = {b.id: b.name for b in self._bot_list()}
        member = self._member(group, bot.id)
        seen = member.seen_through_seq if member else 0
        page = self.db.messages(group.id, GROUP_HISTORY_MAX_MESSAGES, through_seq=turn.serves_seq)
        original = self.db.message(turn.root_seq)
        if original is None:
            raise RpcError(ErrorCode.NOT_FOUND, "the room post this turn serves is gone")
        if turn.handoff_from is None:
            # the post itself is the instruction, not history
            lines = ctxmod.unseen_history(
                [m for m in page if m.seq != turn.serves_seq],
                bot_id=bot.id,
                seen_through_seq=seen,
                bot_names=names,
            )
            context = ctxmod.fit_context(lines)
            handoff_from = None
        else:
            lines = ctxmod.unseen_history(
                page, bot_id=bot.id, seen_through_seq=seen, bot_names=names
            )
            speaker = {
                "kind": "bot",
                "id": turn.handoff_from,
                "name": names.get(turn.handoff_from, turn.handoff_from),
            }
            full = turn.speaker_reply or ""
            line = ctxmod.naming_reply_line(
                speaker, full, ctxmod.saved_reply(full), turn.mention_at
            )
            context = ctxmod.with_naming_reply(lines, line)
            handoff_from = speaker["name"]
        return ctxmod.turn_body(
            room_name=group.name,
            bot_name=bot.name,
            context=context,
            original=original,
            handoff_from=handoff_from,
        )

    async def on_turn_end(self, chat_id: str, outcome: str) -> None:
        """A member's turn ended: its final text is its room line; @names in it hand off.
        orca: tmp/orca/src/main/bots/bot-group-mention-handoffs.ts:74-160"""
        found = self.db.member_of_chat(chat_id)
        if found is None:
            return
        key = found
        group_id, bot_id = key
        msg: BotGroupMessage | None = None
        async with self._lock(group_id):
            slot = self.slots.get(key)
            if slot is None or slot.current is None or not slot.working:
                return  # a turn the room did not start (someone used the member chat directly)
            turn = slot.current
            group = self.db.find(group_id)
            full = None
            if str(outcome) == "success":
                full = ctxmod.final_reply(self.db.turn_events(chat_id))
            if group is not None and full:
                targets = self._handoffs(group, turn, full)
                msg = self.db.append(
                    group_id,
                    "bot",
                    ctxmod.saved_reply(full),
                    bot_id=bot_id,
                    mentions=[t for t, _ in targets],
                )
                for target, at in targets:
                    self._reserve(
                        Turn(
                            group_id,
                            target,
                            serves_seq=msg.seq,
                            root_seq=turn.root_seq,
                            handoff_from=bot_id,
                            mention_at=at,
                            speaker_reply=full,
                        )
                    )
            self._drop(key)
        if msg is not None:
            self._publish(msg)

    def _handoffs(self, group: BotGroup, turn: Turn, full: str) -> list[tuple[str, int]]:
        """Members the reply names that may take a turn: in the room, no Stop since the chain's
        root, not paused; nobody when the speaker itself was stopped."""
        if not self._active(group, turn.bot_id, turn.root_seq):
            return []
        bots = self._bot_list()
        paused = {b.id for b in bots if b.paused}
        named = bot_group_reply_mentions(
            blank_markdown_code(full),
            self._room(group),
            [NamedBot(b.id, b.name) for b in bots],
            turn.bot_id,
        )
        return [
            (bid, at)
            for bid, at in named
            if self._active(group, bid, turn.root_seq) and bid not in paused
        ]
