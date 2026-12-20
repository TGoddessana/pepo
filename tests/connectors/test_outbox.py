"""The outbox: files on disk before the first try, retries with backoff, drops, order per
connector, and a new hub (daemon restart) sending what an old one left."""

from __future__ import annotations

import os
import stat

import pytest

from pepo.connectors.hub import ConnectorHub
from pepo.connectors.outbox import Outbox, retry_delay_ms
from pepo.contracts.connectors import (
    OUTBOX_MAX_AGE_MS,
    OUTBOX_RETRY_DELAYS_MS,
    ConnectorPostError,
    Place,
)
from pepo.contracts.ids import now_ms

from .conftest import FakeKinds, add_connector, make_bot, message, retryable, wait_until

pytestmark = pytest.mark.filterwarnings("ignore::claude_agent_sdk.CanUseToolShadowedWarning")


def place(cid: str, thread: str = "1.0") -> Place:
    return Place(connector_id=cid, kind="slack", channel="C1", thread=thread, label="#eng")


async def manual_hub(d, kinds: FakeKinds | None = None) -> ConnectorHub:
    """A hub without the background sender: tests drive flush(now) themselves."""
    h = ConnectorHub(d, loader=kinds or FakeKinds())
    d.register_service("connectors", h)
    await h.start(sender=False)
    return h


def test_retry_delays_follow_the_table_then_stay_at_ten_minutes():
    assert [retry_delay_ms(n) for n in range(0, 8)] == [
        0,
        *OUTBOX_RETRY_DELAYS_MS,
        OUTBOX_RETRY_DELAYS_MS[-1],
        OUTBOX_RETRY_DELAYS_MS[-1],
    ]


async def test_entries_are_private_files_written_before_the_first_try(d):
    hub = await manual_hub(d)
    bot_id = await make_bot(d)
    cid = await add_connector(hub, bot_id)
    e = hub.enqueue(cid, place(cid), "hello", origin="turn_end", reply_to="1.0")
    path = d.paths.outbox / f"{e.id}.json"
    assert path.exists()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(d.paths.outbox).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(d.paths.connectors).st_mode) == 0o700
    assert [x.id for x in hub.outbox_entries()] == [e.id]
    res = await d.invoke("connectors.outbox", {})
    assert [x.id for x in res.entries] == [e.id]
    assert await hub.flush() == 1
    assert not path.exists()


async def test_retryable_failures_back_off_and_hold_later_posts(d):
    kinds = FakeKinds()
    hub = await manual_hub(d, kinds)
    bot_id = await make_bot(d)
    cid = await add_connector(hub, bot_id)
    conn = kinds.of(cid)
    conn.fail_with = [retryable("slack chat.postMessage: ratelimited")]
    t0 = now_ms()
    first = hub.enqueue(cid, place(cid), "one", origin="turn_end")
    hub.enqueue(cid, place(cid), "two", origin="turn_end")
    assert await hub.flush(t0) == 0
    entries = hub.outbox_entries()
    assert [e.text for e in entries] == ["one", "two"]
    assert entries[0].attempts == 1
    assert entries[0].next_try_at == t0 + OUTBOX_RETRY_DELAYS_MS[0]
    assert entries[0].last_error == "slack chat.postMessage: ratelimited"
    assert entries[1].attempts == 0  # held behind "one", not tried
    assert await hub.flush(t0 + 1000) == 0  # not due yet
    assert await hub.flush(t0 + OUTBOX_RETRY_DELAYS_MS[0]) == 2
    assert [p[1] for p in conn.posts] == ["one", "two"]
    assert hub.outbox.get(first.id) is None


async def test_non_retryable_and_too_old_entries_are_dropped(d, caplog):
    kinds = FakeKinds()
    hub = await manual_hub(d, kinds)
    bot_id = await make_bot(d)
    cid = await add_connector(hub, bot_id)
    conn = kinds.of(cid)
    conn.fail_with = [ConnectorPostError("slack chat.postMessage: not_in_channel", retryable=False)]
    hub.enqueue(cid, place(cid), "never", origin="turn_end")
    old = hub.enqueue(cid, place(cid), "stale", origin="turn_end")
    hub.outbox.write(old.model_copy(update={"created_at": now_ms() - OUTBOX_MAX_AGE_MS - 1}))
    hub.enqueue(cid, place(cid), "fine", origin="turn_end")
    with caplog.at_level("WARNING", logger="pepo.connectors"):
        assert await hub.flush() == 1
    assert [p[1] for p in conn.posts] == ["fine"]
    assert hub.outbox_entries() == []
    assert "not_in_channel" in caplog.text and "older than a day" in caplog.text


async def test_posts_wait_while_the_connector_is_not_connected(d):
    kinds = FakeKinds()
    kinds.connect = False
    hub = await manual_hub(d, kinds)
    bot_id = await make_bot(d)
    cid = await add_connector(hub, bot_id)
    hub.enqueue(cid, place(cid), "later", origin="turn_end")
    assert await hub.flush() == 0
    assert len(hub.outbox_entries()) == 1
    kinds.of(cid).ctx.set_status("connected")
    assert await hub.flush() == 1


async def test_entries_of_a_removed_connector_are_dropped(d):
    hub = await manual_hub(d)
    bot_id = await make_bot(d)
    cid = await add_connector(hub, bot_id)
    hub.enqueue(cid, place(cid), "orphan", origin="turn_end")
    await hub.remove(cid)
    await hub.flush()
    assert hub.outbox_entries() == []


async def test_a_new_hub_sends_what_the_old_one_left(d):
    """Daemon restart: the turn ended and its answer was queued while Slack was down; the next
    daemon's hub finds the file and sends it once the connector connects."""
    kinds = FakeKinds()
    kinds.connect = False
    hub = ConnectorHub(d, loader=kinds)
    d.register_service("connectors", hub)
    await hub.start()  # with the background sender
    bot_id = await make_bot(d, members=["slack:U123"])
    cid = await add_connector(hub, bot_id)
    m = message(cid, bot_id, text="!say answer after restart")
    assert await hub.deliver(m) == "started"
    await wait_until(lambda: hub.outbox_entries())
    entry = hub.outbox_entries()[0]
    assert entry.origin == "turn_end" and entry.text == "answer after restart"
    assert entry.reply_to == m.message_id
    await hub.stop()
    assert kinds.of(cid).posts == []

    kinds2 = FakeKinds()  # connects at once
    hub2 = ConnectorHub(d, loader=kinds2)
    d.register_service("connectors", hub2)
    await hub2.start()
    conn = kinds2.of(cid)
    await wait_until(lambda: conn.posts)
    assert conn.posts[0][1] == "answer after restart"
    assert conn.posts[0][0].key == m.place.key
    assert hub2.outbox_entries() == []


def test_a_broken_file_is_moved_aside(tmp_path):
    box = Outbox(tmp_path / "outbox")
    box._ensure_dir()
    (box.dir / "out_bad.json").write_text("{not json")
    assert box.entries() == []
    assert (box.dir / "out_bad.bad").exists()
