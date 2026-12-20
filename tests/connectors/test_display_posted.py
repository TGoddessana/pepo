"""Contracts v2.6 at the hub: display_text / source on the stored user_message, "posted" events
after the outbox, and the "asked" / "posted" / "post_failed" activity lines."""

from __future__ import annotations

import pytest

from pepo.connectors.hub import ConnectorHub
from pepo.contracts.connectors import ConnectorPostError, Place
from pepo.contracts.ids import now_ms

from .conftest import (
    FakeKinds,
    add_connector,
    chat_events,
    make_bot,
    message,
    retryable,
    wait_until,
)

pytestmark = pytest.mark.filterwarnings("ignore::claude_agent_sdk.CanUseToolShadowedWarning")


@pytest.fixture
async def hub(d):
    kinds = FakeKinds()
    h = ConnectorHub(d, loader=kinds)
    h.kinds = kinds  # type: ignore[attr-defined]
    d.register_service("connectors", h)
    await h.start()
    return h


@pytest.fixture
async def manual(d):
    """A hub without the background sender: tests drive flush(now) themselves."""
    kinds = FakeKinds()
    h = ConnectorHub(d, loader=kinds)
    h.kinds = kinds  # type: ignore[attr-defined]
    d.register_service("connectors", h)
    await h.start(sender=False)
    return h


def chat_of(d, hub, m) -> str:
    t = hub.db.thread(m.place.key)
    return d.store.conn.execute(
        "SELECT chat_session_id FROM bot_chats WHERE id=?", (t.bot_chat_id,)
    ).fetchone()[0]


def place(cid: str) -> Place:
    return Place(connector_id=cid, kind="slack", channel="C1", thread="1.0", label="#eng")


# ------------------------------------------------------------------ display_text and source


async def test_a_member_message_stores_its_words_and_source(d, hub):
    bot_id = await make_bot(d, members=["slack:U123"])
    cid = await add_connector(hub, bot_id)
    m = message(cid, bot_id, text="  !say hello there \n")
    m.place.url = "https://example.slack.com/archives/C1/p1"
    assert await hub.deliver(m) == "started"
    data = chat_events(d, chat_of(d, hub, m), "user_message")[0]["data"]
    assert data["text"].startswith("[pepo: Maya (slack:U123) asked via Slack in #eng.")
    assert data["display_text"] == "!say hello there"
    assert "[pepo:" not in data["display_text"]
    assert data["source"] == {
        "kind": "slack",
        "connector_id": cid,
        "place_label": "#eng",
        "url": "https://example.slack.com/archives/C1/p1",
        "asker_name": "Maya",
        "asker": "slack:U123",
        "is_owner": False,
        "mentioned": True,
    }


async def test_the_owner_and_a_dm_and_an_unmentioned_reply(d, hub):
    bot_id = await make_bot(d, members=["slack:U123"])
    cid = await add_connector(hub, bot_id)
    own = message(cid, bot_id, user="UOWN", name="Ana", text="!say yes", channel="D9", is_dm=True)
    assert await hub.deliver(own) == "started"
    opened = await d.invoke("bot.chat.open", {"bot": bot_id})
    cs = d.store.conn.execute(
        "SELECT chat_session_id FROM bot_chats WHERE id=?", (opened.bot_chat.id,)
    ).fetchone()[0]
    data = chat_events(d, cs, "user_message")[0]["data"]
    assert data["display_text"] == "!say yes"
    assert data["source"]["is_owner"] is True and data["source"]["place_label"] == "DM"
    assert data["text"].startswith("[pepo: your owner wrote via Slack")

    first = message(cid, bot_id, text="!say a")
    await hub.deliver(first)
    await wait_until(lambda: not hub._current)
    reply = message(cid, bot_id, text="!say b", thread=first.place.thread, mentioned=False)
    assert await hub.deliver(reply) in ("started", "queued")
    await wait_until(lambda: len(chat_events(d, chat_of(d, hub, first), "user_message")) == 2)
    users = chat_events(d, chat_of(d, hub, first), "user_message")
    assert users[1]["data"]["source"]["mentioned"] is False


async def test_queued_messages_keep_their_own_display(d, hub):
    bot_id = await make_bot(d, members=["slack:U123", "slack:U456"])
    cid = await add_connector(hub, bot_id)
    a = message(cid, bot_id, text="!sleep 0.3\n!say for maya", channel="D1", is_dm=True)
    b = message(cid, bot_id, user="U456", name="Jun", text="!say for jun", channel="D2", is_dm=True)
    assert await hub.deliver(a) == "started"
    assert await hub.deliver(b) == "queued"
    opened = await d.invoke("bot.chat.open", {"bot": bot_id})
    cs = d.store.conn.execute(
        "SELECT chat_session_id FROM bot_chats WHERE id=?", (opened.bot_chat.id,)
    ).fetchone()[0]
    await wait_until(lambda: len(chat_events(d, cs, "user_message")) == 2)
    users = [e["data"] for e in chat_events(d, cs, "user_message")]
    assert [u["source"]["asker_name"] for u in users] == ["Maya", "Jun"]
    assert [u["display_text"] for u in users] == ["!sleep 0.3\n!say for maya", "!say for jun"]


async def test_the_owner_typing_into_a_thread_chat_has_no_display_and_no_post(d, hub):
    """bot.chat.send from the TUI: a plain user_message (the screen shows `text`), no "posted"
    event, no outside post."""
    bot_id = await make_bot(d, members=["slack:U123"])
    cid = await add_connector(hub, bot_id)
    conn = hub.kinds.of(cid)
    m = message(cid, bot_id, text="!say first")
    await hub.deliver(m)
    await wait_until(lambda: conn.posts)
    cs = chat_of(d, hub, m)
    await wait_until(lambda: cs not in hub._current)
    t = hub.db.thread(m.place.key)
    await d.invoke("bot.chat.send", {"bot_chat_id": t.bot_chat_id, "text": "!say just for me"})
    await wait_until(lambda: len(chat_events(d, cs, "turn_finished")) == 2)
    await hub.flush()
    assert [p[1] for p in conn.posts] == ["first"]
    users = chat_events(d, cs, "user_message")
    assert "display_text" not in users[1]["data"] and "source" not in users[1]["data"]
    assert len(chat_events(d, cs, "posted")) == 1  # only the first answer


# ------------------------------------------------------------------ posted


async def test_a_post_records_a_posted_event_and_activity(d, hub):
    bot_id = await make_bot(d, members=["slack:U123"])
    cid = await add_connector(hub, bot_id)
    conn = hub.kinds.of(cid)
    m = message(cid, bot_id, text="!say done")
    await hub.deliver(m)
    await wait_until(lambda: conn.posts)
    cs = chat_of(d, hub, m)
    await wait_until(lambda: chat_events(d, cs, "posted"))
    (ev,) = chat_events(d, cs, "posted")
    assert ev["data"]["ok"] is True and ev["data"]["origin"] == "turn_end"
    assert ev["data"]["connector_id"] == cid and ev["data"]["kind"] == "slack"
    assert ev["data"]["place_label"] == "#eng" and ev["data"]["attempts"] == 1
    assert ev["data"]["outbox_id"].startswith("out_") and ev["data"].get("error") is None
    kinds = [x.kind for x in d.service("bot_activity").list(bot_id)]
    assert kinds == ["posted", "asked"]


async def test_a_retry_is_not_recorded_but_the_success_after_it_is(d, manual):
    hub = manual
    bot_id = await make_bot(d)
    cid = await add_connector(hub, bot_id)
    bc = await d.service("bots").ensure_chat(bot_id)
    conn = hub.kinds.of(cid)
    conn.fail_with = [retryable("ratelimited")]
    t0 = now_ms()
    hub.enqueue(cid, place(cid), "one", origin="turn_end", bot_chat_id=bc.id)
    assert await hub.flush(t0) == 0
    assert chat_events(d, bc.chat_session_id, "posted") == []
    assert d.service("bot_activity").list(bot_id) == []
    assert await hub.flush(t0 + 3_000) == 1
    (ev,) = chat_events(d, bc.chat_session_id, "posted")
    assert ev["data"]["ok"] is True and ev["data"]["attempts"] == 2


async def test_final_failures_record_a_failed_posted_event(d, manual):
    hub = manual
    bot_id = await make_bot(d)
    cid = await add_connector(hub, bot_id)
    bc = await d.service("bots").ensure_chat(bot_id)
    cs = bc.chat_session_id
    conn = hub.kinds.of(cid)

    # not retryable, with a secret in the error
    conn.fail_with = [
        ConnectorPostError("slack: not_in_channel xoxb-123456789012-abcdefghijkl", retryable=False)
    ]
    hub.enqueue(cid, place(cid), "never", origin="bot_reply", bot_chat_id=bc.id)
    await hub.flush()
    # too old
    from pepo.contracts.connectors import OUTBOX_MAX_AGE_MS

    old = hub.enqueue(cid, place(cid), "stale", origin="turn_end", bot_chat_id=bc.id)
    hub.outbox.write(old.model_copy(update={"created_at": now_ms() - OUTBOX_MAX_AGE_MS - 1}))
    await hub.flush()
    # connector gone
    hub.enqueue(cid, place(cid), "orphan", origin="result", bot_chat_id=bc.id)
    await hub.remove(cid)
    await hub.flush()

    evs = [e["data"] for e in chat_events(d, cs, "posted")]
    assert [e["ok"] for e in evs] == [False, False, False]
    assert [e["origin"] for e in evs] == ["bot_reply", "turn_end", "result"]
    assert "not_in_channel" in evs[0]["error"] and "xoxb-123456789012" not in evs[0]["error"]
    assert "a day" in evs[1]["error"] and "removed" in evs[2]["error"]
    assert all(len(e["error"]) <= 300 for e in evs)
    failed = [x for x in d.service("bot_activity").list(bot_id) if x.kind == "post_failed"]
    assert len(failed) == 3 and failed[-1].place_label == "#eng"


async def test_notices_and_untied_posts_record_nothing(d, manual):
    hub = manual
    bot_id = await make_bot(d)
    cid = await add_connector(hub, bot_id)
    bc = await d.service("bots").ensure_chat(bot_id)
    hub.enqueue(cid, place(cid), "ignored notice", origin="notice", bot_chat_id=bc.id)
    hub.enqueue(cid, place(cid), "no chat", origin="result")
    assert await hub.flush() == 2
    assert chat_events(d, bc.chat_session_id, "posted") == []
    assert d.service("bot_activity").list(bot_id) == []


async def test_bot_reply_during_an_owner_typed_turn_falls_back_to_the_thread(d, hub):
    """Documents what is, not what should be: the owner's own turn in a thread chat has no
    origin, so `pepo bot reply` from it posts to the chat's thread (hub.reply_from_chat falls
    back to external_threads), without a reply_to, and that post is a "posted" bot_reply event."""
    bot_id = await make_bot(d, members=["slack:U123"])
    cid = await add_connector(hub, bot_id)
    conn = hub.kinds.of(cid)
    m = message(cid, bot_id, text="!say first")
    await hub.deliver(m)
    await wait_until(lambda: conn.posts)
    cs = chat_of(d, hub, m)
    await wait_until(lambda: cs not in hub._current)
    t = hub.db.thread(m.place.key)
    await d.invoke("bot.chat.send", {"bot_chat_id": t.bot_chat_id, "text": "!sleep 0.4\n!say mine"})
    await wait_until(lambda: len(chat_events(d, cs, "turn_started")) == 2)
    assert hub.origin_of(cs) is None
    res = await d.invoke("bot.reply", {"text": "psst"}, caller=f"bot-chat:{t.bot_chat_id}")
    assert res.posted_to == "#eng · Slack"
    await wait_until(lambda: [p[1] for p in conn.posts] == ["first", "psst"])
    assert conn.posts[1][2] is None  # no reply_to
    await wait_until(lambda: len(chat_events(d, cs, "turn_finished")) == 2)
    await hub.flush()
    assert [p[1] for p in conn.posts] == ["first", "psst"]  # the turn's own answer stays home
    origins = [e["data"]["origin"] for e in chat_events(d, cs, "posted")]
    assert origins == ["turn_end", "bot_reply"]


async def test_attempts_count_only_the_tries_made(d, manual):
    """An entry dropped without a try this pass (too old, connector gone) reports the tries it
    had, not one more."""
    from pepo.contracts.connectors import OUTBOX_MAX_AGE_MS

    hub = manual
    bot_id = await make_bot(d)
    cid = await add_connector(hub, bot_id)
    bc = await d.service("bots").ensure_chat(bot_id)
    old = hub.enqueue(cid, place(cid), "stale", origin="turn_end", bot_chat_id=bc.id)
    hub.outbox.write(
        old.model_copy(
            update={"created_at": now_ms() - OUTBOX_MAX_AGE_MS - 1, "attempts": 4, "next_try_at": 0}
        )
    )
    await hub.flush()
    hub.enqueue(cid, place(cid), "orphan", origin="result", bot_chat_id=bc.id)
    await hub.remove(cid)
    await hub.flush()
    evs = [e["data"] for e in chat_events(d, bc.chat_session_id, "posted")]
    assert [(e["ok"], e["attempts"]) for e in evs] == [(False, 4), (False, 0)]
