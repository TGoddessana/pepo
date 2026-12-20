"""Routing table. Cases translated from tmp/orca/src/main/telegram/telegram-router.test.ts and
telegram-addressing.test.ts. Who may ask is the hub's call in pepo, so where orca's router
refused someone, here the message reaches the hub and the test plays the hub's answer."""

from __future__ import annotations

import json

from pepo.connectors.telegram.addressing import (
    Target,
    display_name_of,
    is_bot_addressed,
    strip_mention,
    target_of_place,
)
from pepo.connectors.telegram.router import BotIdentity, TelegramRouter
from pepo.connectors.telegram.state import ThreadStore
from pepo.contracts.connectors import Place

from .fake_ctx import TOKEN

BOT = BotIdentity(telegram_bot_id="100001001", username="scout_a8f29c10fe_bot", name="Scout")
NOW_MS = 1_700_000_100_000
NOW_S = NOW_MS // 1000
MAYA = {"id": 500001, "is_bot": False, "first_name": "Maya", "username": "mayalin"}
PRIYA = {"id": 700001, "is_bot": False, "first_name": "Priya", "last_name": "Nair"}


def make_router(tmp_path, owned: set[str] | None = None, seen: set[str] | None = None):
    clock = {"now": NOW_MS}
    router = TelegramRouter(
        connector_id="conn_tg",
        identity=lambda: BOT,
        state=ThreadStore(tmp_path / "tg.json"),
        owns_thread=lambda p: p.key in (owned or set()),
        seen=lambda k: k in (seen or set()),
        now=lambda: clock["now"],
    )
    return router, clock


def msg(update_id: int, **m):
    m.setdefault("date", NOW_S)
    return {"update_id": update_id, "message": m}


def test_dm_routes_to_home_with_person_and_no_token(tmp_path):
    router, _ = make_router(tmp_path)
    r = router.route(
        msg(
            1,
            message_id=10,
            chat={"id": 600001, "type": "private"},
            **{"from": {"id": 600001, "is_bot": False, "first_name": "Daniel", "last_name": "Cho"}},
            text="check build",
        )
    )
    assert r.kind == "message" and r.message is not None
    m = r.message
    assert m.is_dm and m.place.is_dm and m.place.thread is None
    assert m.place.channel == "600001" and m.place.label == "DM"
    assert (m.person.kind, m.person.id, m.person.name) == ("telegram", "600001", "Daniel Cho")
    assert m.text == "check build" and m.mentioned
    assert m.external_id == "telegram:100001001:600001:dm"
    assert r.dedupe_key == "m:600001:10"
    assert TOKEN not in json.dumps(m.place.model_dump()) + m.text


def test_dm_start_greets_and_old_dm_is_ignored(tmp_path):
    router, _ = make_router(tmp_path)
    chat = {"id": 500001, "type": "private"}
    r = router.route(msg(1, message_id=1, chat=chat, text="/start", **{"from": MAYA}))
    assert r.kind == "notice" and r.notice is not None
    assert r.notice.text == "Hi Maya! Send me a message anytime to ask Scout."
    old = router.route(
        msg(2, message_id=2, chat=chat, text="hi", date=NOW_S - 86_401, **{"from": MAYA})
    )
    assert (old.kind, old.reason) == ("ignore", "stale")


def test_bots_channel_posts_callbacks_and_duplicates_are_ignored(tmp_path):
    router, _ = make_router(tmp_path, seen={"m:500001:3"})
    chat = {"id": 500001, "type": "private"}
    bot_from = {"id": 1, "is_bot": True, "first_name": "Other"}
    assert router.route(msg(1, message_id=1, chat=chat, text="x", **{"from": bot_from})).kind == (
        "ignore"
    )
    assert router.route({"update_id": 2, "callback_query": {"id": "q"}}).kind == "ignore"
    assert router.route({"update_id": 3, "channel_post": {"message_id": 1}}).kind == "ignore"
    dup = router.route(msg(4, message_id=3, chat=chat, text="again", **{"from": MAYA}))
    assert (dup.kind, dup.reason) == ("ignore", "duplicate")


def test_group_chain_recent_context_and_migration(tmp_path):
    router, _ = make_router(tmp_path)
    group = {"id": -500, "type": "group", "title": "Ops"}
    chatter = router.route(
        msg(
            10,
            message_id=100,
            chat=group,
            text="Staging latency jumped to 800ms.",
            **{"from": MAYA},
        )
    )
    assert (chatter.kind, chatter.reason) == ("ignore", "not_addressed")
    assert chatter.heard is not None and not chatter.heard.mentioned

    mention = router.route(
        msg(
            11,
            message_id=101,
            chat=group,
            text="@scout_a8f29c10fe_bot check logs",
            entities=[{"type": "mention", "offset": 0, "length": 21}],
            **{"from": MAYA},
        )
    )
    assert mention.kind == "message" and mention.message is not None
    m = mention.message
    assert m.external_id == "telegram:100001001:-500:chain:101"
    assert m.place.thread == "chain:101" and not m.place.is_dm and m.place.label == "Ops"
    assert m.raw_text == "@scout_a8f29c10fe_bot check logs"
    assert m.text.endswith("check logs")
    assert "Staging latency jumped to 800ms." in m.text and "<recent_context>" in m.text
    assert m.is_new_thread and m.mentioned
    router.accepted(m)  # the hub took it

    mig = router.route(msg(12, message_id=102, chat=group, migrate_to_chat_id=-100500))
    assert mig.kind == "migrated"
    assert mig.migrated == [
        ("telegram:100001001:-500:chain:101", "telegram:100001001:-100500:chain:101")
    ]

    follow = router.route(
        msg(
            13,
            message_id=103,
            chat={"id": -100500, "type": "supergroup", "title": "Ops"},
            text="check redis too",
            reply_to_message={
                "message_id": 101,
                "chat": {"id": -100500, "type": "supergroup"},
                "date": NOW_S,
            },
            **{"from": {"id": 500001, "is_bot": False, "first_name": "Maya"}},
        )
    )
    assert follow.kind == "message" and follow.message is not None
    assert follow.message.external_id == "telegram:100001001:-100500:chain:101"
    assert follow.message.text == "check redis too"  # a bound thread gets no ring context
    assert not follow.message.mentioned and not follow.message.is_new_thread
    assert follow.message.place.url == "https://t.me/c/500/101"


def test_forum_topics_root_anchor_teammate_buffer_and_non_forum_reply(tmp_path):
    router, _ = make_router(tmp_path)
    forum = {"id": -100999, "type": "supergroup", "is_forum": True, "title": "QA Forum"}
    root_anchor = router.route(
        msg(
            20,
            message_id=201,
            message_thread_id=200,
            is_topic_message=True,
            chat=forum,
            text="just opening this topic",
            reply_to_message={
                "message_id": 200,
                "chat": forum,
                "from": {"id": 100001001, "is_bot": True, "first_name": "Scout"},
                "date": NOW_S - 10,
            },
            **{"from": MAYA},
        )
    )
    assert root_anchor.kind == "ignore"

    topic_mention = router.route(
        msg(
            21,
            message_id=202,
            message_thread_id=200,
            is_topic_message=True,
            chat=forum,
            text="@scout_a8f29c10fe_bot triage topic 1",
            **{"from": MAYA},
        )
    )
    assert topic_mention.kind == "message" and topic_mention.message is not None
    assert topic_mention.message.place.thread == "topic:200"
    assert topic_mention.message.text.endswith("triage topic 1")
    router.accepted(topic_mention.message)

    # Someone the hub will not take, in the bound topic and without a mention: the hub refuses,
    # the router keeps it as teammate context.
    teammate = router.route(
        msg(
            22,
            message_id=203,
            message_thread_id=200,
            is_topic_message=True,
            chat=forum,
            text="I saw the same crash on Linux.",
            **{"from": PRIYA},
        )
    )
    assert teammate.kind == "message" and teammate.message is not None
    assert not teammate.message.mentioned
    router.refused(teammate.message)

    follow = router.route(
        msg(
            23,
            message_id=204,
            message_thread_id=200,
            is_topic_message=True,
            chat=forum,
            text="can you reproduce that?",
            **{"from": MAYA},
        )
    )
    assert follow.kind == "message" and follow.message is not None
    assert follow.message.external_id == "telegram:100001001:-100999:topic:200"
    assert "Priya Nair: I saw the same crash on Linux." in follow.message.text
    assert "<teammate_context>" in follow.message.text
    assert follow.message.text.endswith("can you reproduce that?")
    router.accepted(follow.message)
    again = router.route(
        msg(
            24,
            message_id=205,
            message_thread_id=200,
            is_topic_message=True,
            chat=forum,
            text="and now?",
            **{"from": MAYA},
        )
    )
    assert again.message is not None and "teammate_context" not in again.message.text

    # A non-forum supergroup reply to a bot message carries message_thread_id == reply id and
    # still counts as a reply to the bot.
    non_forum = router.route(
        msg(
            25,
            message_id=305,
            message_thread_id=300,
            chat={"id": -100888, "type": "supergroup", "is_forum": False, "title": "Ops"},
            text="thanks, also check cache",
            reply_to_message={
                "message_id": 300,
                "chat": {"id": -100888, "type": "supergroup", "is_forum": False},
                "from": {"id": 100001001, "is_bot": True, "first_name": "Scout"},
                "date": NOW_S,
            },
            **{"from": MAYA},
        )
    )
    assert non_forum.kind == "message" and non_forum.message is not None
    assert non_forum.message.place.thread == "chain:305"
    assert non_forum.message.mentioned


def test_bound_topic_message_to_someone_else_is_ignored(tmp_path):
    owned = {
        Place(connector_id="conn_tg", kind="telegram", channel="-100999", thread="topic:200").key
    }
    router, _ = make_router(tmp_path, owned=owned)
    forum = {"id": -100999, "type": "supergroup", "is_forum": True, "title": "QA"}
    r = router.route(
        msg(
            1,
            message_id=210,
            message_thread_id=200,
            is_topic_message=True,
            chat=forum,
            text="@priya can you look?",
            **{"from": MAYA},
        )
    )
    assert (r.kind, r.reason) == ("ignore", "addresses_other")
    # owns_thread alone (no state file entry) makes the topic bound
    r2 = router.route(
        msg(
            2,
            message_id=211,
            message_thread_id=200,
            is_topic_message=True,
            chat=forum,
            text="status?",
            **{"from": MAYA},
        )
    )
    assert r2.kind == "message"


def test_stale_group_message_and_unknown_chat_type(tmp_path):
    router, _ = make_router(tmp_path)
    group = {"id": -1, "type": "supergroup", "title": "Ops"}
    old = router.route(
        msg(
            1,
            message_id=1,
            chat=group,
            text="@scout_a8f29c10fe_bot hi",
            date=NOW_S - 1801,
            **{"from": MAYA},
        )
    )
    assert (old.kind, old.reason) == ("ignore", "stale")
    chan = router.route(
        msg(2, message_id=2, chat={"id": -2, "type": "channel"}, text="x", **{"from": MAYA})
    )
    assert (chan.kind, chan.reason) == ("ignore", "chat_type")


def test_private_topic_android_window(tmp_path):
    router, clock = make_router(tmp_path)
    chat = {"id": 500001, "type": "private"}
    created = router.route(
        msg(
            1,
            message_id=1,
            chat=chat,
            message_thread_id=77,
            forum_topic_created={"name": "Deploys"},
            text="",
            **{"from": MAYA},
        )
    )
    assert (created.kind, created.reason) == ("ignore", "topic_created")
    clock["now"] += 5_000
    r = router.route(msg(2, message_id=2, chat=chat, text="first in topic", **{"from": MAYA}))
    assert r.message is not None and r.message.place.thread == "topic:77" and r.message.is_dm


def test_sent_messages_continue_the_chain(tmp_path):
    place = Place(connector_id="conn_tg", kind="telegram", channel="-42", thread="chain:9")
    router, _ = make_router(tmp_path, owned={place.key})
    router.sent(place, [500, 501])
    group = {"id": -42, "type": "supergroup", "title": "Ops"}
    r = router.route(
        msg(
            1,
            message_id=600,
            chat=group,
            text="and the cache?",
            reply_to_message={"message_id": 501, "chat": group, "date": NOW_S},
            **{"from": MAYA},
        )
    )
    assert r.message is not None and r.message.place.thread == "chain:9"


# ------------------------------------------------------------------ addressing


def test_is_bot_addressed_matches_whole_username():
    def m(text):
        return {"message_id": 1, "date": 1, "chat": {"id": -1, "type": "supergroup"}, "text": text}

    assert not is_bot_addressed(m("hi @scout_bot_backup"), "100001001", "scout_bot")
    assert is_bot_addressed(m("hi @Scout_Bot, status?"), "100001001", "scout_bot")
    cmd = m("/status@scout_bot")
    cmd["entities"] = [{"type": "bot_command", "offset": 0, "length": 17}]
    assert is_bot_addressed(cmd, "100001001", "scout_bot")


def test_entity_offsets_count_utf16_units():
    text = "\U0001f600 @scout_bot go"
    m = {
        "message_id": 1,
        "chat": {"id": -1, "type": "supergroup"},
        "text": text,
        "entities": [{"type": "mention", "offset": 3, "length": 10}],
    }
    assert is_bot_addressed(m, "1", "scout_bot")


def test_strip_mention_display_name_and_place_targets():
    assert strip_mention("@Scout_Bot check logs", "scout_bot") == "check logs"
    assert strip_mention("hey @scout_bot, check", "scout_bot") == "hey , check"
    assert display_name_of({"first_name": "Daniel", "last_name": "Cho"}) == "Daniel Cho"
    assert display_name_of({"first_name": "", "username": "dc"}) == "@dc"
    assert display_name_of(None) == "Someone"

    def place(thread):
        return Place(connector_id="c", kind="telegram", channel="-5", thread=thread)

    assert target_of_place(place("topic:7")) == Target(-5, "topic", thread_id=7)
    assert target_of_place(place("chain:9")) == Target(-5, "chain", root_message_id=9)
    assert target_of_place(place("7")) == Target(-5, "topic", thread_id=7)
    assert target_of_place(place(None)) == Target(-5, "dm")


def test_a_post_into_a_chain_nobody_owns_does_not_start_tracking_it(tmp_path):
    """An access notice to a refused person replies to their message: a teammate answering that
    person afterwards is not talking to the bot (orca binds only accepted threads)."""
    router, _ = make_router(tmp_path)  # the hub owns no thread
    place = Place(connector_id="conn_tg", kind="telegram", channel="-42", thread="chain:9")
    router.sent(place, [500])
    assert router.state.threads() == []
    group = {"id": -42, "type": "supergroup", "title": "Ops"}
    r = router.route(
        msg(
            1,
            message_id=600,
            chat=group,
            text="I'll ask the owner for you",
            reply_to_message={"message_id": 9, "chat": group, "date": NOW_S, "from": PRIYA},
            **{"from": MAYA},
        )
    )
    assert r.kind == "ignore" and r.reason == "not_addressed"
