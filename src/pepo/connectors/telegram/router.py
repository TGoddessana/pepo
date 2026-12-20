"""Decide what one Telegram update means for the bot: a DM, a group thread message, or nothing.

Ported from tmp/orca/src/main/telegram/telegram-router.ts (MIT, see THIRD_PARTY_NOTICES.md), with
one big change: orca's router also decided who may ask (telegram-router.ts:239-273). In pepo that
is the hub's job (ConnectorContext.deliver checks bot.members and the owner), so this router only
says who spoke; the connector reports back whether the hub took the message (`accepted` /
`refused`) and the router keeps thread bindings and teammate context from that answer.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from pepo.contracts.connectors import Person, Place

from .addressing import (
    Target,
    addresses_other,
    display_name_of,
    get_real_reply,
    is_bot_addressed,
    strip_mention,
    target_of_place,
)
from .api_types import as_dict
from .recent_context import RecentContext, RecentMessage
from .state import ThreadStore, TrackedThread

# tmp/orca/src/main/telegram/telegram-router.ts:22-24
DM_MAX_AGE_S = 86_400
GROUP_MAX_AGE_S = 1_800
ANDROID_TOPIC_WINDOW_MS = 10_000
TEAMMATE_CONTEXT_MAX = 20  # tmp/orca/src/main/telegram/telegram-router.ts:190


@dataclass(frozen=True)
class BotIdentity:
    telegram_bot_id: str
    username: str
    name: str


@dataclass
class Heard:
    """A fresh human message the bot can see (the source of automation events)."""

    place: Place
    person: Person
    text: str
    message_id: str
    at: int
    mentioned: bool


@dataclass
class Routed:
    """A message for the hub (IncomingMessage material)."""

    place: Place
    person: Person
    text: str
    message_id: str
    at: int
    mentioned: bool
    target: Target
    external_id: str
    is_dm: bool
    is_new_thread: bool
    raw_text: str = ""  # what the person wrote, without context blocks
    bound: TrackedThread | None = None


@dataclass
class Notice:
    target: Target
    text: str
    reply_to: int | None = None


@dataclass
class Route:
    kind: Literal["ignore", "message", "notice", "migrated"]
    reason: str = ""
    heard: Heard | None = None
    message: Routed | None = None
    notice: Notice | None = None
    dedupe_key: str | None = None
    migrated: list[tuple[str, str]] | None = None


class TelegramRouter:
    def __init__(
        self,
        *,
        connector_id: str,
        identity: Callable[[], BotIdentity],
        state: ThreadStore,
        recent: RecentContext | None = None,
        owns_thread: Callable[[Place], bool] | None = None,
        seen: Callable[[str], bool] | None = None,
        now: Callable[[], int] | None = None,
    ):
        self.connector_id = connector_id
        self._identity = identity
        self.state = state
        self.recent = recent or RecentContext()
        self._owns_thread = owns_thread or (lambda _p: False)
        self._seen = seen or (lambda _k: False)
        self._now = now or (lambda: int(time.time() * 1000))
        self._private_topics: dict[str, tuple[int, int]] = {}
        self._teammate_ctx: dict[str, list[str]] = {}

    # ------------------------------------------------------------------ places

    def place_for(self, target: Target, chat: dict[str, Any] | None = None) -> Place:
        chat = as_dict(chat)
        is_dm = target.kind == "dm" or chat.get("type") == "private"
        title = chat.get("title") or (f"@{chat['username']}" if chat.get("username") else None)
        return Place(
            connector_id=self.connector_id,
            kind="telegram",
            channel=str(target.chat_id),
            thread=target.thread,
            is_dm=is_dm,
            label="DM" if is_dm else (title or str(target.chat_id)),
            url=None if is_dm else _message_url(chat, target),
        )

    # ------------------------------------------------------------------ routing

    def route(self, update: dict[str, Any]) -> Route:
        """tmp/orca/src/main/telegram/telegram-router.ts:41-68. Callback queries (inline
        buttons) and channel posts are ignored: pepo posts no buttons."""
        msg = update.get("message")
        if update.get("callback_query") is not None or update.get("channel_post") is not None:
            return Route("ignore", "not_a_message")
        if not isinstance(msg, dict):
            return Route("ignore", "not_a_message")
        return self._route_message(msg, self._now())

    def _route_message(self, msg: dict[str, Any], now: int) -> Route:
        """tmp/orca/src/main/telegram/telegram-router.ts:70-237"""
        me = self._identity()
        chat = as_dict(msg.get("chat"))
        chat_id = chat.get("id")
        if not isinstance(chat_id, int):
            return Route("ignore", "no_chat")
        migrate_to = msg.get("migrate_to_chat_id")
        if isinstance(migrate_to, int):
            moved = self.state.migrate_chat(chat_id, migrate_to)
            self.recent.migrate_chat(chat_id, migrate_to)
            return Route("migrated", "chat_migrated", migrated=moved)
        frm = msg.get("from")
        if (
            not isinstance(frm, dict)
            or frm.get("is_bot")
            or str(frm.get("id")) == me.telegram_bot_id
        ):
            return Route("ignore", "from_bot")
        message_id = msg.get("message_id")
        if not isinstance(message_id, int):
            return Route("ignore", "no_message_id")
        dedupe_key = f"m:{chat_id}:{message_id}"
        if self._seen(dedupe_key):
            return Route("ignore", "duplicate")
        sender_id = str(frm.get("id"))
        sender_name = display_name_of(frm)
        person = Person(kind="telegram", id=sender_id, name=sender_name)
        raw_text = str(msg.get("text") or msg.get("caption") or "").strip()
        date = msg.get("date") if isinstance(msg.get("date"), int) else now // 1000
        age_s = now // 1000 - date
        at = date * 1000

        if chat.get("type") == "private":
            if age_s > DM_MAX_AGE_S:
                return Route("ignore", "stale", dedupe_key=dedupe_key)
            topic_key = str(chat_id)
            thread_raw = msg.get("message_thread_id")
            if msg.get("forum_topic_created") and isinstance(thread_raw, int):
                self._private_topics[topic_key] = (thread_raw, now)
                return Route("ignore", "topic_created", dedupe_key=dedupe_key)
            thread_id = (
                thread_raw if msg.get("is_topic_message") and isinstance(thread_raw, int) else None
            )
            recent = self._private_topics.get(topic_key) if thread_id is None else None
            # Android sends the first message of a new private topic without its thread id
            # (tmp/orca/src/main/telegram/telegram-router.ts:116-121).
            if recent and now - recent[1] <= ANDROID_TOPIC_WINDOW_MS:
                thread_id = recent[0]
                del self._private_topics[topic_key]
            target = (
                Target(chat_id=chat_id, kind="topic", thread_id=thread_id)
                if thread_id
                else Target(chat_id=chat_id, kind="dm")
            )
            place = self.place_for(target, chat)
            heard = Heard(place, person, raw_text, str(message_id), at, True)
            if raw_text == "/start":
                # tmp/orca/src/main/telegram/telegram-router.ts:125-133
                return Route(
                    "notice",
                    "start",
                    heard=None,
                    notice=Notice(
                        target,
                        f"Hi {sender_name}! Send me a message anytime to ask {me.name}.",
                    ),
                    dedupe_key=dedupe_key,
                )
            if not raw_text:
                return Route("ignore", "empty", heard=None, dedupe_key=dedupe_key)
            return Route(
                "message",
                heard=heard,
                message=Routed(
                    place=place,
                    person=person,
                    text=raw_text,
                    message_id=str(message_id),
                    at=at,
                    mentioned=True,
                    target=target,
                    external_id=target.external_id(me.telegram_bot_id),
                    is_dm=True,
                    is_new_thread=False,
                    raw_text=raw_text,
                ),
                dedupe_key=dedupe_key,
            )

        if chat.get("type") not in ("group", "supergroup"):
            return Route("ignore", "chat_type", dedupe_key=dedupe_key)
        if age_s > GROUP_MAX_AGE_S:
            return Route("ignore", "stale", dedupe_key=dedupe_key)
        thread_raw = msg.get("message_thread_id")
        is_topic = bool(chat.get("is_forum") and isinstance(thread_raw, int) and thread_raw != 1)
        topic_id: int | None = thread_raw if is_topic else None  # type: ignore[assignment]
        self.recent.push(
            chat_id,
            topic_id,
            RecentMessage(
                message_id=message_id,
                sender_name=sender_name,
                sender_username=frm.get("username"),
                text=raw_text,
                timestamp_s=date,
            ),
        )
        addressed = is_bot_addressed(msg, me.telegram_bot_id, me.username)
        reply = get_real_reply(msg)
        bound = self._find_bound(chat_id, topic_id, reply)
        chat_place = self.place_for(Target(chat_id=chat_id, kind="chain"), chat)
        heard = Heard(chat_place, person, raw_text, str(message_id), at, addressed)
        if not addressed and bound is None:
            return Route("ignore", "not_addressed", heard=heard, dedupe_key=dedupe_key)
        if (
            is_topic
            and not addressed
            and bound is not None
            and addresses_other(msg, me.telegram_bot_id, me.username)
        ):
            return Route("ignore", "addresses_other", heard=heard, dedupe_key=dedupe_key)
        root = bound.root_message_id if bound and bound.root_message_id else message_id
        target = (
            Target(chat_id=chat_id, kind="topic", thread_id=topic_id)
            if is_topic and topic_id is not None
            else Target(chat_id=chat_id, kind="chain", root_message_id=root)
        )
        external_id = target.external_id(me.telegram_bot_id)
        text = strip_mention(raw_text, me.username)
        ring = (
            None
            if bound is not None
            else self.recent.format_context_block(chat_id, topic_id, message_id)
        )
        buffered = self._teammate_ctx.get(external_id) or []
        team = (
            "<teammate_context>\n" + "\n".join(buffered) + "\n</teammate_context>"
            if buffered
            else None
        )
        context = "\n".join(b for b in (ring, team) if b)
        full = "\n\n".join(p for p in (context, text) if p).strip()
        if not full:
            return Route("ignore", "empty", heard=heard, dedupe_key=dedupe_key)
        return Route(
            "message",
            heard=heard,
            message=Routed(
                place=self.place_for(target, chat),
                person=person,
                text=full,
                message_id=str(message_id),
                at=at,
                mentioned=addressed,
                target=target,
                external_id=external_id,
                is_dm=False,
                is_new_thread=bound is None,
                raw_text=raw_text,
                bound=bound,
            ),
            dedupe_key=dedupe_key,
        )

    def _find_bound(
        self, chat_id: int, topic_id: int | None, reply: dict[str, Any] | None
    ) -> TrackedThread | None:
        """A thread the bot already answers: by topic, or by the message replied to. The hub's
        external_threads (owns_thread) counts too, so a lost state file does not orphan threads.
        tmp/orca/src/main/telegram/telegram-router.ts:173-178"""
        me = self._identity()
        if topic_id is not None:
            found = self.state.find_by_topic(chat_id, topic_id)
            if found is None:
                t = Target(chat_id=chat_id, kind="topic", thread_id=topic_id)
                if self._owns_thread(self.place_for(t)):
                    found = TrackedThread(
                        t.external_id(me.telegram_bot_id), chat_id, "topic", topic_id
                    )
            return found
        if reply is None or not isinstance(reply.get("message_id"), int):
            return None
        rid = reply["message_id"]
        found = self.state.find_by_reply(chat_id, rid)
        if found is None:
            t = Target(chat_id=chat_id, kind="chain", root_message_id=rid)
            if self._owns_thread(self.place_for(t)):
                found = TrackedThread(
                    t.external_id(me.telegram_bot_id), chat_id, "chain", root_message_id=rid
                )
        return found

    # ------------------------------------------------------------------ outcome

    def accepted(self, routed: Routed) -> None:
        """The hub took the message: remember the group thread, drop the teammate buffer.
        tmp/orca/src/main/telegram/telegram-router.ts:204-218"""
        self._teammate_ctx.pop(routed.external_id, None)
        if routed.is_dm:
            return
        t = routed.target
        mid = int(routed.message_id)
        self.state.bind(
            TrackedThread(
                conversation_id=routed.external_id,
                chat_id=t.chat_id,
                kind=t.kind,
                thread_id=t.thread_id,
                root_message_id=t.root_message_id,
                message_ids=[t.root_message_id or mid, mid] if t.kind == "chain" else [mid],
                updated_at=self._now(),
            )
        )

    def refused(self, routed: Routed) -> None:
        """The hub did not take an unmentioned message in a bound topic (someone not allowed to
        ask): keep it as teammate context for the next accepted message there.
        tmp/orca/src/main/telegram/telegram-router.ts:182-193"""
        if routed.is_dm or routed.mentioned or routed.bound is None:
            return
        if routed.target.kind != "topic" or not routed.raw_text:
            return
        prev = self._teammate_ctx.get(routed.external_id, [])
        line = f"- {routed.person.name or routed.person.id}: {routed.raw_text}"
        self._teammate_ctx[routed.external_id] = [*prev, line][-TEAMMATE_CONTEXT_MAX:]

    def sent(self, place: Place, message_ids: list[int]) -> None:
        """The bot posted into a chain: replies to those messages continue it.
        tmp/orca/src/main/telegram/telegram-bridge-delivery.ts:217. orca only adds to a thread it
        already tracks (telegram-state-store.ts:171-182); pepo also starts tracking a chain the
        hub owns (a lost state file), but never one it does not: a post there (an access notice
        to someone refused) must not turn replies to that person into messages for the bot."""
        me = self._identity()
        try:
            t = target_of_place(place)
        except ValueError:
            return
        if t.kind != "chain" or t.root_message_id is None:
            return
        ext = t.external_id(me.telegram_bot_id)
        if not any(th.conversation_id == ext for th in self.state.threads()):
            if not self._owns_thread(place):
                return
            self.state.bind(
                TrackedThread(
                    ext,
                    t.chat_id,
                    "chain",
                    root_message_id=t.root_message_id,
                    message_ids=[t.root_message_id or 0],
                    updated_at=self._now(),
                )
            )
        for mid in message_ids:
            self.state.add_message(ext, mid, self._now())


def _message_url(chat: dict[str, Any], target: Target) -> str | None:
    """A t.me link to the thread's first message, when Telegram has one for this chat."""
    ref = target.root_message_id or target.thread_id
    if not ref:
        return None
    if chat.get("username"):
        return f"https://t.me/{chat['username']}/{ref}"
    cid = str(target.chat_id)
    if cid.startswith("-100"):
        return f"https://t.me/c/{cid[4:]}/{ref}"
    return None
