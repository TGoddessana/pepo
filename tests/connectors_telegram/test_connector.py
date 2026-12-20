"""TelegramConnector against the fake Bot API with an in-memory ConnectorContext.
Poll cases follow tmp/orca/src/main/telegram/telegram-poller.test.ts."""

from __future__ import annotations

import asyncio
import logging
import time

import pytest

import pepo.connectors.telegram as telegram
from pepo.connectors.telegram.connector import (
    CONFLICT_DETAIL,
    NEEDS_TOKEN_DETAIL,
    PRIVACY_DETAIL,
    REJECTED_DETAIL,
    TelegramConnector,
)
from pepo.contracts.connectors import ConnectorPostError, Person, Place

from .fake_ctx import TOKEN, USERNAME, FakeCtx

MAYA = 500001


def connector(ctx: FakeCtx, tmp_path, **kw) -> TelegramConnector:
    kw.setdefault("poll_timeout_s", 1)
    kw.setdefault("base_backoff_s", 0.02)
    return TelegramConnector(ctx, state_path=tmp_path / "tg-state.json", **kw)


async def wait_until(pred, timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


def dm_place(chat: int = MAYA) -> Place:
    return Place(connector_id="conn_tg0000000001", kind="telegram", channel=str(chat), is_dm=True)


@pytest.fixture
async def running():
    started: list[TelegramConnector] = []

    def track(c: TelegramConnector) -> TelegramConnector:
        started.append(c)
        return c

    yield track
    for c in started:
        await c.stop()


async def test_make_and_missing_token(tmp_path):
    ctx = FakeCtx.make(token=None)
    c = telegram.make(ctx)
    assert isinstance(c, TelegramConnector)
    await c.start()
    assert ctx.statuses[-1] == ("needs_token", NEEDS_TOKEN_DETAIL)
    status = await c.check()
    assert (status.state, status.has_tokens) == ("needs_token", False)
    with pytest.raises(ConnectorPostError) as e:
        await c.post(dm_place(), "hi")
    assert e.value.retryable


async def test_dm_delivered_offset_kept_across_restart_and_429_backoff(fake_tg, tmp_path, running):
    fake_tg.inject_error(TOKEN, "getUpdates", status=429, description="Too Many", retry_after=0)
    ctx = FakeCtx.make()
    c = running(connector(ctx, tmp_path))
    await c.start()
    first = fake_tg.dm(TOKEN, user_id=MAYA, text="hello", first_name="Maya")
    await wait_until(lambda: len(ctx.delivered) == 1)
    m = ctx.delivered[0]
    assert (m.text, m.person.id, m.person.name, m.place.is_dm) == ("hello", "500001", "Maya", True)
    assert m.message_id == str(first["message_id"]) and m.mentioned
    assert ctx.config.settings == {"bot_username": USERNAME, "telegram_bot_id": "100001001"}
    await wait_until(lambda: ctx.cursors.get("update_offset") is not None)
    assert ("connecting", "Retrying: Rate limited (1s)") in ctx.statuses
    assert ctx.state == "connected" and ctx.statuses[-1][1] == f"@{USERNAME}"
    # picked-up reaction
    await wait_until(lambda: bool(fake_tg.calls_of("setMessageReaction")))
    react = fake_tg.calls_of("setMessageReaction")[0].body
    assert react["message_id"] == first["message_id"]
    await c.stop()
    assert ctx.state == "off"

    # Restart with the same cursors: the first message is not delivered again.
    c2 = running(connector(ctx, tmp_path))
    await c2.start()
    fake_tg.dm(TOKEN, user_id=MAYA, text="second")
    await wait_until(lambda: len(ctx.delivered) == 2)
    await asyncio.sleep(0.1)
    assert [d.text for d in ctx.delivered] == ["hello", "second"]
    offset = int(ctx.cursors["update_offset"])
    polls = [cl.body.get("offset") for cl in fake_tg.calls_of("getUpdates")]
    assert offset - 1 in polls or offset in polls


async def test_saved_offset_and_failing_handler_retried_three_times_then_skipped(
    fake_tg, tmp_path, running, caplog
):
    caplog.set_level(logging.DEBUG)
    fake_tg.push_update(
        TOKEN, {"update_id": 100, "message": {"message_id": 1, "text": "handled before restart"}}
    )
    ctx = FakeCtx.make()
    ctx.cursors["update_offset"] = "101"  # saved by an earlier run
    boom = {"n": 0}

    def policy(msg):
        if msg.text == "boom":
            boom["n"] += 1
            raise RuntimeError(f"handler failed with {TOKEN}")
        return "started"

    ctx.policy = policy
    c = running(connector(ctx, tmp_path))
    await c.start()
    fake_tg.dm(TOKEN, user_id=MAYA, text="boom")
    fake_tg.dm(TOKEN, user_id=MAYA, text="after-boom")
    await wait_until(lambda: [d.text for d in ctx.delivered] == ["after-boom"])
    assert boom["n"] == 3
    assert c.last_error is not None and TOKEN not in c.last_error
    assert ctx.state == "connected"
    assert TOKEN not in caplog.text
    assert "skipped update" in caplog.text


async def test_409_halts_401_halts_and_start_again_resumes(fake_tg, tmp_path, running):
    ctx = FakeCtx.make()
    fake_tg.inject_error(TOKEN, "getUpdates", status=409, description="Conflict: other getUpdates")
    c = running(connector(ctx, tmp_path))
    await c.start()
    await wait_until(lambda: ctx.state == "error")
    assert ctx.statuses[-1] == ("error", CONFLICT_DETAIL)
    await wait_until(lambda: c._task is not None and c._task.done())

    await c.start()  # a halted poller restarts without stop()
    fake_tg.dm(TOKEN, user_id=MAYA, text="resumed")
    await wait_until(lambda: len(ctx.delivered) == 1)
    assert ctx.state == "connected"
    await c.stop()

    fake_tg.inject_error(TOKEN, "getUpdates", status=401, description="Unauthorized")
    await c.start()
    await wait_until(lambda: ctx.state == "error")
    assert ctx.statuses[-1] == ("error", REJECTED_DETAIL)


async def test_rejected_token_on_connect_and_check(fake_tg, tmp_path, running):
    ctx = FakeCtx.make(token="123456:" + "q" * 35)
    c = running(connector(ctx, tmp_path))
    await c.start()
    await wait_until(lambda: ctx.state == "error")
    assert ctx.statuses[-1] == ("error", REJECTED_DETAIL)
    status = await c.check()
    assert (status.state, status.detail, status.has_tokens) == ("error", REJECTED_DETAIL, True)

    good = FakeCtx.make()
    status = await running(connector(good, tmp_path)).check()
    assert (status.state, status.detail) == ("connected", f"@{USERNAME}")
    assert status.kind == "telegram" and status.connector_id == good.config.id


async def test_group_privacy_on_is_named_in_the_status(fake_tg, tmp_path, running):
    """Hands-on check 2026-12-12: with BotFather's group privacy on, Telegram did not send the
    bot a group message that @mentioned it. The status says so, and how to turn it off."""
    fake_tg._bot(TOKEN).info["can_read_all_group_messages"] = False
    ctx = FakeCtx.make()
    c = running(connector(ctx, tmp_path))
    status = await c.check()
    assert (status.state, status.detail) == ("connected", f"@{USERNAME} · {PRIVACY_DETAIL}")
    await c.start()
    await wait_until(lambda: ctx.state == "connected")
    assert ctx.statuses[-1] == ("connected", f"@{USERNAME} · {PRIVACY_DETAIL}")
    fake_tg._bot(TOKEN).info["can_read_all_group_messages"] = True
    status = await c.check()
    assert status.detail == f"@{USERNAME}"


async def test_network_errors_back_off_without_token_in_status_or_logs(tmp_path, running, caplog):
    caplog.set_level(logging.DEBUG)
    ctx = FakeCtx.make()  # conftest points the API at a closed port
    c = running(connector(ctx, tmp_path, request_timeout_s=1))
    await c.start()
    await wait_until(lambda: len(ctx.statuses) >= 2)
    assert ctx.statuses[0] == ("connecting", None)
    assert ctx.statuses[-1][0] == "connecting"
    assert ctx.statuses[-1][1] is not None and ctx.statuses[-1][1].startswith("Retrying:")
    blob = repr(ctx.statuses) + caplog.text + repr(ctx.events)
    assert TOKEN not in blob and TOKEN.split(":")[1] not in blob


async def test_group_mention_thread_events_and_answer_continues_chain(fake_tg, tmp_path, running):
    ctx = FakeCtx.make()
    c = running(connector(ctx, tmp_path))
    await c.start()
    fake_tg.group_message(TOKEN, chat_id=-100500, user_id=MAYA, text="Staging latency is 800ms")
    root = fake_tg.mention(TOKEN, chat_id=-100500, user_id=MAYA, text="check logs")
    await wait_until(lambda: len(ctx.delivered) == 1)
    m = ctx.delivered[0]
    assert m.place.thread == f"chain:{root['message_id']}" and m.place.channel == "-100500"
    assert m.text.endswith("check logs") and "Staging latency is 800ms" in m.text
    await wait_until(lambda: len(ctx.events) == 3)
    assert [e.event for e in ctx.events] == ["message", "message", "mentioned"]
    assert ctx.events[2].place is not None and ctx.events[2].place.thread == m.place.thread
    assert all(e.source == "telegram" for e in ctx.events)

    # The hub posts the answer as a reply to the asking message.
    mid = await c.post(m.place, "**Found it**: redis timeouts", reply_to=m.message_id)
    sent = fake_tg.sent(TOKEN)[-1]
    assert sent["chat_id"] == -100500 and sent["parse_mode"] == "HTML"
    assert sent["text"] == "<b>Found it</b>: redis timeouts"
    assert sent["reply_parameters"]["message_id"] == root["message_id"]
    assert sent["link_preview_options"] == {"is_disabled": True}

    # Someone replies to the bot's answer: same chain, no mention needed.
    fake_tg.group_message(
        TOKEN,
        chat_id=-100500,
        user_id=MAYA,
        text="and the cache?",
        reply_to_message={"message_id": int(mid), "chat": {"id": -100500, "type": "supergroup"}},
    )
    await wait_until(lambda: len(ctx.delivered) == 2)
    assert ctx.delivered[1].place.key == m.place.key
    assert ctx.delivered[1].text == "and the cache?"


async def test_refused_person_and_start_greeting(fake_tg, tmp_path, running):
    ctx = FakeCtx.make()
    ctx.policy = lambda msg: "refused" if msg.person.id == "700001" else "started"
    c = running(connector(ctx, tmp_path))
    await c.start()
    fake_tg.dm(TOKEN, user_id=700001, text="/start", first_name="Priya")
    await wait_until(lambda: len(fake_tg.sent(TOKEN)) == 1)
    assert fake_tg.sent_texts(TOKEN) == ["Hi Priya! Send me a message anytime to ask Scout."]
    fake_tg.dm(TOKEN, user_id=700001, text="let me in", first_name="Priya")
    await wait_until(lambda: ctx.results == ["refused"])
    assert not fake_tg.calls_of("setMessageReaction")  # refused: no "picked up" reaction


async def test_post_places_splitting_and_error_mapping(fake_tg, tmp_path):
    ctx = FakeCtx.make()
    c = connector(ctx, tmp_path)
    try:
        await c.post(dm_place(), "hi there")
        topic = Place(connector_id="c", kind="telegram", channel="-100999", thread="topic:200")
        await c.post(topic, "in the topic")
        sent = fake_tg.sent(TOKEN)
        assert "message_thread_id" not in sent[0] and "reply_parameters" not in sent[0]
        assert sent[1]["message_thread_id"] == 200 and "reply_parameters" not in sent[1]

        long = "\n\n".join(f"Paragraph {i}: " + "word " * 150 for i in range(12))
        before = len(fake_tg.sent(TOKEN))
        first = await c.post(dm_place(), long, reply_to="77")
        chunks = fake_tg.sent(TOKEN)[before:]
        assert len(chunks) >= 2 and all(len(ch["text"]) <= 4096 for ch in chunks)
        assert chunks[0]["reply_parameters"]["message_id"] == 77
        assert all("reply_parameters" not in ch for ch in chunks[1:])
        assert first == str(fake_tg.sent_messages(TOKEN)[before]["message_id"])

        fake_tg.inject_error(
            TOKEN, "sendMessage", status=400, description="Bad Request: can't parse entities"
        )
        await c.post(dm_place(), "**bold")
        assert "parse_mode" not in fake_tg.sent(TOKEN)[-1]

        cases = [
            (400, "Bad Request: chat not found", False),
            (403, "Forbidden: bot was kicked", False),
            (401, "Unauthorized", False),
            (429, "Too Many Requests", True),
            (502, "Bad Gateway", True),
        ]
        for status, desc, retryable in cases:
            fake_tg.inject_error(TOKEN, "sendMessage", status=status, description=desc)
            with pytest.raises(ConnectorPostError) as e:
                await c.post(dm_place(), "x")
            assert e.value.retryable is retryable, (status, desc)
            assert TOKEN not in str(e.value)

        with pytest.raises(ConnectorPostError) as e:
            await c.post(Place(connector_id="c", kind="telegram", channel="#eng"), "x")
        assert not e.value.retryable

        # A group that became a supergroup: sent once more to the new chat.
        fake_tg.inject_error(
            TOKEN,
            "sendMessage",
            status=400,
            description="Bad Request: group chat was upgraded to a supergroup chat",
            migrate_to_chat_id=-100777,
        )
        await c.post(Place(connector_id="c", kind="telegram", channel="-777"), "moved")
        assert fake_tg.sent(TOKEN)[-1]["chat_id"] == -100777

        await c.notice(dm_place(), Person(kind="telegram", id="1"), "Please ask my owner.")
        assert fake_tg.sent_texts(TOKEN)[-1] == "Please ask my owner."
    finally:
        await c.stop()


async def test_network_failure_on_post_is_retryable(tmp_path):
    ctx = FakeCtx.make()
    c = connector(ctx, tmp_path, request_timeout_s=1)
    try:
        with pytest.raises(ConnectorPostError) as e:
            await c.post(dm_place(), "hi")
        assert e.value.retryable and TOKEN not in str(e.value)
    finally:
        await c.stop()


async def test_a_failing_cursor_write_is_retried_not_fatal(fake_tg, tmp_path, running):
    ctx = FakeCtx.make()
    real_set = ctx.set_cursor
    fails = {"n": 1}

    def flaky(name, value):
        if fails["n"]:
            fails["n"] -= 1
            raise OSError("database is locked")
        real_set(name, value)

    ctx.set_cursor = flaky  # type: ignore[method-assign]
    c = running(connector(ctx, tmp_path))
    await c.start()
    fake_tg.dm(TOKEN, user_id=MAYA, text="hello")
    await wait_until(lambda: ctx.cursors.get("update_offset") is not None)
    assert ("connecting", "Retrying: database is locked") in ctx.statuses
    assert [d.text for d in ctx.delivered] == ["hello"]  # the replay was deduped
    assert ctx.state == "connected"


async def test_a_failure_after_the_hub_took_a_message_does_not_deliver_it_again(
    fake_tg, tmp_path, running
):
    """The hub already started a turn; a later step (an event listener, the thread file) failing
    makes the poller retry the update, which must not hand the same message over again."""
    ctx = FakeCtx.make()
    real_emit = ctx.emit
    fails = {"n": 1}

    def flaky(ev):
        if fails["n"]:
            fails["n"] -= 1
            raise RuntimeError("automation listener broke")
        real_emit(ev)

    ctx.emit = flaky  # type: ignore[method-assign]
    c = running(connector(ctx, tmp_path))
    await c.start()
    fake_tg.dm(TOKEN, user_id=MAYA, text="hello")
    await wait_until(lambda: ctx.cursors.get("update_offset") is not None)
    await asyncio.sleep(0.1)
    assert [d.text for d in ctx.delivered] == ["hello"]
