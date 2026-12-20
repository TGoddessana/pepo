"""Slack connector against tests/fakes/slack.py (Web API + Socket Mode on 127.0.0.1), with the
real hub (connectors.* RPC), the real bots service and the real chat service on agent "fake".
No real Slack, no real Claude, no real token."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest

from pepo.connectors.slack.api import SlackError
from pepo.contracts.connectors import ACCESS_NOTICE, POST_MAX_CHARS, Place
from tests.fakes.slack import FakeSlack

from .conftest import FakeAutomations, make_bot, wait_until

pytestmark = pytest.mark.filterwarnings("ignore::claude_agent_sdk.CanUseToolShadowedWarning")


@pytest.fixture
async def slack(monkeypatch):
    fake = FakeSlack()
    await fake.start()
    monkeypatch.setenv("PEPO_SLACK_API_URL", fake.api_url)
    yield fake
    await fake.stop()


async def connect(d, slack: FakeSlack, *, members=("slack:U123",)) -> tuple[str, str]:
    """A bot with a Slack connector whose tokens are set through the RPC, connected."""
    await d.setup_modules("connectors")
    bot_id = await make_bot(d, members=list(members))
    cfg = await d.invoke(
        "connectors.add",
        {"bot": bot_id, "kind": "slack", "label": "acme", "settings": {"owner_id": "UOWN"}},
    )
    st = await d.invoke(
        "connectors.set-token",
        {"connector_id": cfg.id, "key": "bot_token", "value": slack.bot_token},
    )
    assert st.state == "needs_token" and st.detail == "missing: app_token"
    await d.invoke(
        "connectors.set-token",
        {"connector_id": cfg.id, "key": "app_token", "value": slack.app_token},
    )
    hub = d.service("connectors")
    await slack.wait_connected()
    await wait_until(lambda: hub.status_of(cfg.id).state == "connected")
    return bot_id, cfg.id


async def test_mention_thread_reply_and_dm_end_to_end(d, slack):
    bot_id, cid = await connect(d, slack)
    hub = d.service("connectors")
    cfg = hub.get(cid)
    assert cfg.settings["bot_user_id"] == "UBOT" and cfg.settings["team_id"] == "T1"
    assert cfg.settings["team_name"] == "acme"

    ts = slack.next_ts()
    eid = await slack.mention("U123", "!say Found it: the retry loop.", channel="C1", ts=ts)
    await slack.wait_ack(eid)
    post = await slack.wait_post(lambda p: p["thread_ts"] == ts)
    assert post["channel"] == "C1" and post["text"] == "Found it: the retry loop."
    place = Place(connector_id=cid, kind="slack", workspace="T1", channel="C1", thread=ts)
    t = hub.db.thread(place.key)
    assert t is not None and t.place.label == "#eng"
    cs = d.store.conn.execute(
        "SELECT chat_session_id FROM bot_chats WHERE id=?", (t.bot_chat_id,)
    ).fetchone()[0]
    prompt = json.loads(
        d.store.conn.execute(
            "SELECT data FROM chat_events WHERE chat_id=? AND kind='user_message'", (cs,)
        ).fetchone()[0]
    )["text"]
    assert "Maya (slack:U123) asked via Slack in #eng" in prompt
    assert "<@UBOT>" not in prompt  # the bot's own mention is stripped

    # a reply in that thread without a mention: still the bot's thread
    await wait_until(lambda: hub.origin_of(cs) is None)
    await slack.thread_reply("U123", "!say Also the timeout.", channel="C1", thread_ts=ts)
    await slack.wait_post(lambda p: p["text"] == "Also the timeout.")
    assert slack.posts[-1]["thread_ts"] == ts

    # a DM: the Home Chat, answered in the DM
    await slack.dm("U123", "!say hi from the DM", channel="D7")
    post = await slack.wait_post(lambda p: p["channel"] == "D7")
    assert post["text"] == "hi from the DM" and post["thread_ts"] is None
    bot = d.service("bots").get_bot(bot_id)
    assert bot.home_chat_id is not None
    assert len(hub.db.threads(bot_id)) == 1


async def test_what_the_connector_ignores(d, slack):
    bot_id, cid = await connect(d, slack)
    autos = FakeAutomations()
    d.register_service("automations", autos)
    n = len(slack.posts)
    # the bot's own message, another bot's, an edit, a plain channel message, a reply in a
    # thread the bot does not own, a channel copy of a mention (app_mention brings it)
    await slack.push_event(
        {
            "type": "message",
            "user": "UBOT",
            "text": "!say me",
            "ts": slack.next_ts(),
            "channel": "C1",
        }
    )
    await slack.push_event(
        {"type": "message", "bot_id": "B2", "user": "U5", "text": "x", "ts": "1.1", "channel": "C1"}
    )
    await slack.push_event(
        {
            "type": "message",
            "subtype": "message_changed",
            "channel": "C1",
            "ts": slack.next_ts(),
            "message": {"user": "U123", "text": "!say edited"},
        }
    )
    await slack.push_event(
        {
            "type": "message",
            "channel_type": "channel",
            "user": "U123",
            "text": "!say lunch?",
            "ts": slack.next_ts(),
            "channel": "C1",
        }
    )
    await slack.thread_reply("U123", "!say not yours", channel="C1", thread_ts="1600000000.000001")
    last = await slack.push_event(
        {
            "type": "message",
            "channel_type": "channel",
            "user": "U123",
            "text": "<@UBOT> !say copy",
            "ts": slack.next_ts(),
            "channel": "C1",
        }
    )
    await slack.wait_ack(last)
    # handled after the ack: human messages still become events for automations
    await wait_until(lambda: len(autos.events) == 3)
    await d.service("connectors").flush()
    assert len(slack.posts) == n
    assert d.service("connectors").db.threads(bot_id) == []
    assert [e.event for e in autos.events] == ["message", "message", "message"]
    # reactions are events only
    eid = await slack.push_event(
        {
            "type": "reaction_added",
            "user": "U123",
            "reaction": "eyes",
            "item": {"type": "message", "channel": "C1", "ts": "1.0"},
        }
    )
    await slack.wait_ack(eid)
    await wait_until(lambda: len(autos.events) == 4)
    ev = autos.events[-1]
    assert ev.event == "reaction" and ev.data["reaction"] == "eyes"
    assert ev.person.name == "Maya" and ev.place.label == "#eng"


async def test_a_stranger_gets_an_ephemeral_notice(d, slack):
    bot_id, cid = await connect(d, slack)
    await slack.mention("U999", "!say let me in", channel="C1")
    post = await slack.wait_post(lambda p: p["method"] == "chat.postEphemeral")
    assert post["user"] == "U999" and post["text"] == ACCESS_NOTICE
    # a DM from a stranger: Slack refuses ephemeral there, so the notice is a reply
    await slack.dm("U777", "hello?", channel="D9")
    post = await slack.wait_post(lambda p: p["channel"] == "D9")
    assert post["method"] == "chat.postMessage" and post["text"] == ACCESS_NOTICE


async def test_reconnects_after_a_disconnect_and_a_drop(d, slack):
    _, cid = await connect(d, slack)
    hub = d.service("connectors")
    hub.running(cid).backoff_s = (0.05,)
    assert slack.connections_opened == 1
    await slack.disconnect()
    await wait_until(lambda: slack.connections_opened == 2)
    await slack.wait_connected()
    await slack.drop()
    await wait_until(lambda: slack.connections_opened == 3)
    await slack.wait_connected()
    await wait_until(lambda: hub.status_of(cid).state == "connected")
    eid = await slack.mention("U123", "!say still here")
    await slack.wait_ack(eid)
    await slack.wait_post(lambda p: p["text"] == "still here")
    # Socket Mode turned off for the app: wait, do not loop
    hub.running(cid).backoff_s = (60.0,)
    await slack.disconnect("link_disabled")
    await wait_until(lambda: "Socket Mode is off" in (hub.status_of(cid).detail or ""))
    assert hub.status_of(cid).state == "connecting"
    assert slack.connections_opened == 3


async def test_post_errors_retry_or_drop_and_long_posts_split(d, slack):
    _, cid = await connect(d, slack)
    hub = d.service("connectors")
    conn = hub.running(cid)
    place = Place(connector_id=cid, kind="slack", channel="C1", thread="1.0")
    slack.fail("chat.postMessage", "not_in_channel")
    with pytest.raises(SlackError) as e:
        await conn.post(place, "x")
    assert not e.value.retryable and str(e.value) == "slack chat.postMessage: not_in_channel"
    for err in ("ratelimited", "http_500", "http_429", "internal_error"):
        slack.fail("chat.postMessage", err)
        with pytest.raises(SlackError) as e:
            await conn.post(place, "x")
        assert e.value.retryable, err
    n = len(slack.posts)
    long = ("word " * 9000).strip()  # 44999 chars
    ts = await conn.post(place, long)
    pieces = slack.posts[n:]
    assert len(pieces) == 2 and ts == pieces[0]["ts"]
    assert all(len(p["text"]) <= POST_MAX_CHARS["slack"] for p in pieces)
    assert " ".join(p["text"] for p in pieces) == long
    # through the outbox: a retryable failure stays, then goes
    slack.fail("chat.postMessage", "ratelimited")
    hub.enqueue(cid, place, "after a limit", origin="turn_end")
    await wait_until(lambda: hub.outbox_entries() and hub.outbox_entries()[0].attempts == 1)
    await hub.flush(hub.outbox_entries()[0].next_try_at)
    assert slack.posts[-1]["text"] == "after a limit"


async def test_bad_tokens_stop_with_an_error_and_test_reports(d, slack):
    _, cid = await connect(d, slack)
    hub = d.service("connectors")
    st = await d.invoke("connectors.test", {"connector_id": cid})
    assert st.state == "connected" and st.detail == "acme as scout"
    await d.invoke(
        "connectors.set-token",
        {"connector_id": cid, "key": "bot_token", "value": "xoxb-wrong-token-000000000"},
    )
    await wait_until(lambda: hub.status_of(cid).state == "error")
    assert hub.status_of(cid).detail == "invalid_auth: check the tokens (pepo connectors set-token)"
    st = await d.invoke("connectors.test", {"connector_id": cid})
    assert st.state == "error" and "invalid_auth" in (st.detail or "")


async def test_tokens_never_leave_the_store(d, slack, caplog):
    caplog.set_level(logging.DEBUG, logger="pepo")
    _, cid = await connect(d, slack)
    await slack.mention("U123", "!say done")
    await slack.wait_post(lambda p: p["text"] == "done")
    slack.fail("chat.postMessage", "http_500")
    d.service("connectors").enqueue(
        cid, Place(connector_id=cid, kind="slack", channel="C1"), "x", origin="turn_end"
    )
    await wait_until(lambda: d.service("connectors").outbox_entries()[0].attempts >= 1)
    blob = json.dumps(d.events) + caplog.text
    for p in d.paths.outbox.glob("*.json"):
        blob += p.read_text()
    res = await d.invoke("connectors.list", {})
    blob += res.model_dump_json()
    assert slack.bot_token not in blob and slack.app_token not in blob
    stored = (d.paths.secrets / "tokens.json").read_text()
    assert slack.bot_token in stored  # only here


async def test_a_redelivered_event_is_handled_once(d, slack):
    """Slack redelivers an envelope it thinks was not acked (retry_attempt, same event_id), e.g.
    around a reconnect. The hub dedupes messages it delivers, but events go to automations too,
    so the connector must not emit the same event twice."""
    await connect(d, slack)
    autos = FakeAutomations()
    d.register_service("automations", autos)
    payload = {
        "team_id": slack.team_id,
        "type": "event_callback",
        "event_id": "EvSame1",
        "event": {
            "type": "reaction_added",
            "user": "U123",
            "reaction": "eyes",
            "item": {"type": "message", "channel": "C1", "ts": "1700000000.000001"},
        },
    }
    await slack.wait_ack(await slack.push(payload))
    await slack.wait_ack(await slack.push(payload))  # the redelivery
    await slack.wait_ack(await slack.push({**payload, "event_id": "EvOther2"}))
    await wait_until(lambda: len(autos.events) >= 2)
    await asyncio.sleep(0.2)
    assert len(autos.events) == 2


async def test_a_quick_thread_reply_after_a_mention_is_not_lost(d, slack):
    """Events are handled in the order Slack sent them: a reply typed right after the mention
    must find the thread the mention opened, even when looking up the first one is slower."""
    bot_id, cid = await connect(d, slack)
    hub = d.service("connectors")
    conn = hub.running(cid)
    real = conn._user_name
    calls = 0

    async def slow_first(user: str):
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(0.3)
        return await real(user)

    conn._user_name = slow_first
    ts = slack.next_ts()
    await slack.mention("U123", "!say first", channel="C1", ts=ts)
    await slack.thread_reply("U123", "!say second", channel="C1", thread_ts=ts)
    await slack.wait_post(lambda p: p["text"] == "first")
    await slack.wait_post(lambda p: p["text"] == "second")
