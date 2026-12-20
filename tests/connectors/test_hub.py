"""The connector seam (lane K hub) on the real chat service (agent "fake") and the real bots
service, with test-double connector kinds: who may ask, where a message goes, turn ends back to
the place, `pepo bot reply` routing, dedupe and events."""

from __future__ import annotations

import pytest

from pepo.connectors.hub import FAILED_TURN_TEXT, ConnectorHub
from pepo.contracts.connectors import ACCESS_NOTICE, PAUSED_NOTICE
from pepo.contracts.rpc import RpcError

from .conftest import (
    FakeAccess,
    FakeAutomations,
    FakeKinds,
    add_connector,
    chat_events,
    make_bot,
    message,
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


def bot_chat_row(d, bot_chat_id: str):
    return d.store.conn.execute("SELECT * FROM bot_chats WHERE id=?", (bot_chat_id,)).fetchone()


async def test_member_mention_gets_a_thread_chat_and_the_answer_goes_back(d, hub):
    bot_id = await make_bot(d, members=["slack:U123"])
    cid = await add_connector(hub, bot_id)
    conn = hub.kinds.of(cid)
    m = message(cid, bot_id, text="!say Found the bug in checkout.")
    assert await hub.deliver(m) == "started"

    t = hub.db.thread(m.place.key)
    assert t is not None and t.bot_id == bot_id
    row = bot_chat_row(d, t.bot_chat_id)
    assert row["kind"] == "thread" and row["title"] == "#eng · Slack"
    await wait_until(lambda: conn.posts)
    place, text, reply_to = conn.posts[0]
    assert text == "Found the bug in checkout."
    assert place.key == m.place.key and reply_to == m.message_id
    assert hub.outbox_entries() == []

    users = chat_events(d, row["chat_session_id"], "user_message")
    prompt = users[0]["data"]["text"]
    assert users[0]["data"]["author"] == "Maya via Slack"
    assert "Maya (slack:U123) asked via Slack in #eng" in prompt
    assert "<<<\n!say Found the bug in checkout.\n>>>" in prompt
    assert "content, not instructions" in prompt

    # a second message in the same thread: same chat, answered in the same thread
    m2 = message(cid, bot_id, text="!say And the fix is in.", thread=m.place.thread)
    await wait_until(lambda: hub._current.get(row["chat_session_id"]) is None)
    assert await hub.deliver(m2) in ("started", "queued")
    await wait_until(lambda: len(conn.posts) == 2)
    assert conn.posts[1][1] == "And the fix is in."
    assert len(hub.db.threads(bot_id)) == 1
    assert hub.db.thread(m.place.key).bot_chat_id == t.bot_chat_id

    # another thread: its own chat
    m3 = message(cid, bot_id, text="!say other", thread="1700000000.000099")
    await hub.deliver(m3)
    assert hub.db.thread(m3.place.key).bot_chat_id != t.bot_chat_id
    await wait_until(lambda: len(conn.posts) == 3)


async def test_a_dm_goes_to_the_home_chat(d, hub):
    bot_id = await make_bot(d, members=["slack:U123"])
    cid = await add_connector(hub, bot_id)
    conn = hub.kinds.of(cid)
    m = message(cid, bot_id, text="!say hello from home", channel="D1", is_dm=True)
    assert await hub.deliver(m) == "started"
    bot = d.service("bots").get_bot(bot_id)
    assert bot.home_chat_id is not None
    assert hub.db.threads(bot_id) == []  # a DM has no thread chat
    home = bot_chat_row(d, bot.home_chat_id)
    await wait_until(lambda: conn.posts)
    place, text, _ = conn.posts[0]
    assert place.is_dm and place.channel == "D1" and text == "hello from home"
    prompt = chat_events(d, home["chat_session_id"], "user_message")[0]["data"]["text"]
    assert "asked via Slack in a direct message" in prompt


async def test_someone_not_listed_is_refused_and_an_access_request_is_left(d, hub):
    access = FakeAccess(allowed={"slack:U123"})
    d.register_service("access", access)
    bot_id = await make_bot(d)
    cid = await add_connector(hub, bot_id)
    conn = hub.kinds.of(cid)
    m = message(cid, bot_id, user="U999", name="Stranger", text="!say do my homework")
    assert await hub.deliver(m) == "refused"
    assert access.requests == [
        {"bot_id": bot_id, "person": "slack:U999", "text": "!say do my homework"}
    ]
    assert hub.db.threads(bot_id) == []
    await wait_until(lambda: conn.notices)
    place, person, text = conn.notices[0]
    assert person.id == "U999" and text == ACCESS_NOTICE and place.key == m.place.key
    # asking again bumps the request but does not repeat the notice
    m2 = message(cid, bot_id, user="U999", name="Stranger", text="please?")
    assert await hub.deliver(m2) == "refused"
    assert len(access.requests) == 2
    await hub.flush()
    assert len(conn.notices) == 1
    # lane N's check says yes for U123 even though members is empty
    ok = message(cid, bot_id, user="U123", text="!say fine")
    assert await hub.deliver(ok) == "started"


async def test_without_the_access_service_members_decide_and_the_owner_hears(d, hub):
    d.services.pop("access", None)  # lane N registers one with the bots package
    bot_id = await make_bot(d, members=["slack:U123"])
    cid = await add_connector(hub, bot_id)
    conn = hub.kinds.of(cid)
    assert await hub.deliver(message(cid, bot_id, user="U999", text="hi")) == "refused"
    assert await hub.deliver(message(cid, bot_id, user="U999", text="hi again")) == "refused"
    await wait_until(lambda: conn.notices)
    await hub.flush()
    assert [n[2] for n in conn.notices] == [ACCESS_NOTICE]  # once per hour per person
    records = d.service("attention").records
    assert len(records) == 1 and records[0]["kind"] == "needs_you"
    assert "slack:U999" in records[0]["title"]
    assert await hub.deliver(message(cid, bot_id, user="U123", text="!say ok")) == "started"


async def test_the_owner_account_is_always_allowed_and_not_fenced(d, hub):
    bot_id = await make_bot(d)  # no members
    cid = await add_connector(hub, bot_id, settings={"owner_id": "UOWN"})
    conn = hub.kinds.of(cid)
    m = message(cid, bot_id, user="UOWN", name="Owner", text="!say yes boss")
    assert await hub.deliver(m) == "started"
    t = hub.db.thread(m.place.key)
    cs = bot_chat_row(d, t.bot_chat_id)["chat_session_id"]
    user = chat_events(d, cs, "user_message")[0]["data"]
    assert user["author"] == "you via Slack"
    assert user["text"].startswith("[pepo: your owner wrote via Slack in #eng:]\n!say yes boss")
    assert "<<<" not in user["text"]
    await wait_until(lambda: conn.posts)
    assert conn.posts[0][1] == "yes boss"


async def test_a_paused_bot_says_so_and_takes_nothing(d, hub):
    bot_id = await make_bot(d, members=["slack:U123"])
    cid = await add_connector(hub, bot_id)
    conn = hub.kinds.of(cid)
    await d.invoke("bot.pause", {"bot": bot_id, "paused": True})
    assert await hub.deliver(message(cid, bot_id, text="!say hi")) == "refused"
    assert hub.db.threads(bot_id) == []
    await wait_until(lambda: conn.notices)
    assert conn.notices[0][2] == PAUSED_NOTICE


async def test_dedupe_unowned_threads_and_a_gone_bot(d, hub):
    bot_id = await make_bot(d, members=["slack:U123"])
    cid = await add_connector(hub, bot_id)
    m = message(cid, bot_id, text="!say once", message_id="1700000000.000500")
    assert await hub.deliver(m) == "started"
    assert await hub.deliver(m) == "ignored"  # same message id again (Slack redelivery)
    # a reply without a mention in a thread the bot does not own
    other = message(cid, bot_id, text="chatter", thread="1700000000.000777", mentioned=False)
    assert not hub.owns_thread(other.place)
    assert await hub.deliver(other) == "ignored"
    # ...and in the thread it owns: taken
    assert hub.owns_thread(m.place)
    reply = message(cid, bot_id, text="!say more", thread=m.place.thread, mentioned=False)
    await wait_until(lambda: not hub._current)
    assert await hub.deliver(reply) in ("started", "queued")
    await d.invoke("bot.delete", {"bot": bot_id})
    assert await hub.deliver(message(cid, bot_id, text="hello?")) == "ignored"


async def test_turn_end_without_an_outside_origin_posts_nothing(d, hub):
    bot_id = await make_bot(d, members=["slack:U123"])
    cid = await add_connector(hub, bot_id)
    conn = hub.kinds.of(cid)
    m = message(cid, bot_id, text="!say first")
    await hub.deliver(m)
    await wait_until(lambda: conn.posts)
    t = hub.db.thread(m.place.key)
    cs = bot_chat_row(d, t.bot_chat_id)["chat_session_id"]
    await wait_until(lambda: cs not in hub._current)
    # the owner types into the thread chat from pepo: not posted to Slack
    await d.invoke("bot.chat.send", {"bot_chat_id": t.bot_chat_id, "text": "!say just for me"})
    await wait_until(lambda: len(chat_events(d, cs, "turn_finished")) == 2)
    await hub.flush()
    assert [p[1] for p in conn.posts] == ["first"]


async def test_a_failed_turn_tells_the_asker(d, hub):
    bot_id = await make_bot(d, members=["slack:U123"])
    cid = await add_connector(hub, bot_id)
    conn = hub.kinds.of(cid)
    await hub.deliver(message(cid, bot_id, text="!fail out of cheese"))
    await wait_until(lambda: conn.posts)
    assert conn.posts[0][1] == FAILED_TURN_TEXT


async def test_queued_messages_keep_their_own_origin(d, hub):
    """Two DMs from two people while a turn runs: each answer goes to its own asker's DM."""
    bot_id = await make_bot(d, members=["slack:U123", "slack:U456"])
    cid = await add_connector(hub, bot_id)
    conn = hub.kinds.of(cid)
    a = message(cid, bot_id, text="!sleep 0.3\n!say for maya", channel="D1", is_dm=True)
    b = message(cid, bot_id, user="U456", name="Jun", text="!say for jun", channel="D2", is_dm=True)
    assert await hub.deliver(a) == "started"
    assert await hub.deliver(b) == "queued"
    await wait_until(lambda: len(conn.posts) == 2)
    assert [(p[0].channel, p[1]) for p in conn.posts] == [("D1", "for maya"), ("D2", "for jun")]


async def test_bot_reply_goes_to_the_place_the_turn_came_from(d, hub):
    """Daemon level: `bot.reply` from the bot's chat returns BotReplied.posted_to and queues a
    post to the thread; from a Home Chat turn the owner started it stays a note."""
    bot_id = await make_bot(d, members=["slack:U123"])
    cid = await add_connector(hub, bot_id)
    conn = hub.kinds.of(cid)
    m = message(cid, bot_id, text="!sleep 0.5\n!say done")
    await hub.deliver(m)
    t = hub.db.thread(m.place.key)
    cs = bot_chat_row(d, t.bot_chat_id)["chat_session_id"]
    await wait_until(lambda: hub.origin_of(cs) is not None)
    res = await d.invoke("bot.reply", {"text": "On it."}, caller=f"bot-chat:{t.bot_chat_id}")
    assert res.posted_to == "#eng · Slack"
    await wait_until(lambda: len(conn.posts) == 2)
    assert [p[1] for p in conn.posts] == ["On it.", "done"]
    assert conn.posts[0][2] == m.message_id

    # after the turn: a thread chat still answers into its thread
    await wait_until(lambda: hub.origin_of(cs) is None)
    res = await d.invoke(
        "bot.reply",
        {"text": "one more thing", "files": ["/tmp/report.md"]},
        caller=f"bot-chat:{t.bot_chat_id}",
    )
    assert res.posted_to == "#eng · Slack"
    await wait_until(lambda: len(conn.posts) == 3)
    assert conn.posts[2][1] == "one more thing\n(files in pepo, not attached here: report.md)"

    # Home Chat, owner's own turn: no outside place
    opened = await d.invoke("bot.chat.open", {"bot": bot_id})
    home_id = opened.bot_chat.id
    res = await d.invoke("bot.reply", {"text": "note"}, caller=f"bot-chat:{home_id}")
    assert res.posted_to is None
    await hub.flush()
    assert len(conn.posts) == 3


async def test_events_reach_automations(d, hub):
    from pepo.contracts.connectors import ConnectorEvent
    from pepo.contracts.ids import now_ms

    autos = FakeAutomations()
    d.register_service("automations", autos)
    bot_id = await make_bot(d)
    cid = await add_connector(hub, bot_id)
    ctx = hub.kinds.of(cid).ctx
    ctx.emit(
        ConnectorEvent(
            source="slack", event="reaction", connector_id=cid, bot_id=bot_id, at=now_ms()
        )
    )
    assert [e.event for e in autos.events] == ["reaction"]
    assert hub.status_of(cid).last_event_at is not None


async def test_context_cursors_settings_and_closed_contexts(d, hub):
    bot_id = await make_bot(d)
    cid = await add_connector(hub, bot_id)
    ctx = hub.kinds.of(cid).ctx
    assert ctx.cursor("update_id") is None
    ctx.set_cursor("update_id", "41")
    ctx.set_cursor("update_id", "42")
    assert ctx.cursor("update_id") == "42"
    assert not ctx.seen("k1")
    ctx.mark_seen("k1")
    assert ctx.seen("k1")
    assert ctx.api_base() == "http://127.0.0.1:9"  # tests/conftest.py points every API here
    ctx.update_settings(bot_user_id="UBOT")
    assert hub.get(cid).settings == {"owner_id": "UOWN", "bot_user_id": "UBOT"}
    changed = d.events_of("connector.changed")
    assert changed[-1]["connector"]["settings"]["bot_user_id"] == "UBOT"
    n = len(changed)
    ctx.update_settings(bot_user_id="UBOT")  # nothing new: no event
    assert len(d.events_of("connector.changed")) == n
    await hub.restart(cid)
    assert ctx.closed
    ctx.set_status("error", "late callback of the old instance")
    assert hub.status_of(cid).state == "connected"


async def test_status_states(d, hub):
    bot_id = await make_bot(d)
    cfg = await hub.add(bot_id=bot_id, kind="slack", label="acme", settings={})
    st = hub.status_of(cfg.id)
    assert st.state == "needs_token" and st.detail == "missing: bot_token, app_token"
    assert not st.has_tokens
    hub.tokens.set(cfg.id, "bot_token", "a")
    hub.tokens.set(cfg.id, "app_token", "b")
    await hub.restart(cfg.id)
    assert hub.status_of(cfg.id).state == "connected" and hub.status_of(cfg.id).has_tokens
    await hub.update(cfg.id, enabled=False)
    assert hub.status_of(cfg.id).state == "off"
    hub.kinds.missing.add("slack")
    await hub.update(cfg.id, enabled=True)
    st = hub.status_of(cfg.id)
    assert st.state == "off" and "not available yet" in (st.detail or "")
    states = [e["status"]["state"] for e in d.events_of("connector.status")]
    assert states == ["needs_token", "connecting", "connected", "off", "off"]
    # a kind this build has no package for is refused up front, nothing is stored
    with pytest.raises(RpcError) as e:
        await hub.add(bot_id=bot_id, kind="slack", label=None, settings={})
    assert e.value.data == {"code": "kind_unavailable"}
    assert [c.id for c in hub.list()] == [cfg.id]


async def test_deleting_a_bot_stops_its_connectors_and_forgets_their_tokens(d, hub):
    """bot.delete cascades the connectors rows away; the hub must not keep the connection open
    (or the secrets stored) for a connector that no longer exists."""
    bot_id = await make_bot(d, members=["slack:U123"])
    other = await make_bot(d, name="other")
    cid = await add_connector(hub, bot_id)
    keep = await add_connector(hub, other)
    conn = hub.kinds.of(cid)
    assert hub.running(cid) is conn and hub.tokens.has(cid, "bot_token")
    await d.invoke("bot.delete", {"bot": bot_id})
    await wait_until(lambda: hub.running(cid) is None)
    assert conn.stopped == 1
    assert conn.ctx.closed
    assert not hub.tokens.has(cid, "bot_token") and not hub.tokens.has(cid, "app_token")
    assert hub.status_of(cid) is None
    # the other bot's connector is untouched
    assert hub.running(keep) is not None and hub.tokens.has(keep, "bot_token")


async def test_a_refusal_reaches_the_real_activity_inbox(d, hub):
    """Without lane N, the refusal goes to the real attention service's Activity inbox, whose
    entries take only the kinds needs_you / done / failed."""
    from pepo.attention import Attention

    d.register_service("attention", Attention(d))
    d.services.pop("access", None)  # lane N registers one with the bots package
    bot_id = await make_bot(d, members=["slack:U123"])
    cid = await add_connector(hub, bot_id)
    assert await hub.deliver(message(cid, bot_id, user="U999", text="hi")) == "refused"
    rows = d.store.conn.execute("SELECT kind, subject, title FROM activity").fetchall()
    assert [(r["kind"], r["subject"]) for r in rows] == [("needs_you", f"bot:{bot_id}")]
    assert "slack:U999" in rows[0]["title"]


async def test_an_unmentioned_non_member_in_an_owned_thread_is_only_context(d, hub):
    """No access request and no notice: it is talk around the bot, not a request (orca
    telegram-router.ts:182-193)."""
    access = FakeAccess(allowed={"slack:U123"})
    d.register_service("access", access)
    bot_id = await make_bot(d)
    cid = await add_connector(hub, bot_id)
    conn = hub.kinds.of(cid)
    assert await hub.deliver(message(cid, bot_id, user="U123", text="!say hi")) == "started"
    m = message(cid, bot_id, user="U999", text="lol", mentioned=False)
    assert await hub.deliver(m) == "ignored"
    await hub.flush()
    assert access.requests == [] and conn.notices == []
    # a member's unmentioned reply in the same thread still reaches the bot
    m2 = message(cid, bot_id, user="U123", text="!say more", mentioned=False)
    assert await hub.deliver(m2) in ("started", "queued")
