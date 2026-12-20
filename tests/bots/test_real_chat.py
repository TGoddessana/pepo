"""Bots on lane E's real chat service with the fake Claude transport (no tokens): the bot wake
queue and group replies agree with how ChatService.send and on_turn_end really behave."""

from __future__ import annotations

import asyncio
import json
import shutil

import pytest

from pepo.bots import groups_context as ctxmod
from pepo.bots.groups_store import GroupStore
from pepo.contracts.testing import FakeDaemon
from tests.chat.conftest import FakeAttention, wait_until
from tests.pty._server import short_socket_dir

pytestmark = pytest.mark.filterwarnings("ignore::claude_agent_sdk.CanUseToolShadowedWarning")


@pytest.fixture
async def d(tmp_path, monkeypatch):
    sock = short_socket_dir()
    monkeypatch.setenv("PEPO_SOCKET", str(sock / "s.sock"))
    monkeypatch.setenv("PEPO_NO_NOTIFY", "1")
    monkeypatch.delenv("PEPO_CHAT_FAKE", raising=False)
    daemon = FakeDaemon.open(tmp_path)
    daemon.register_service("attention", FakeAttention())
    await daemon.setup_modules("chat", "bots")
    yield daemon
    import pepo.bots.rpc as bots_rpc
    import pepo.chat.rpc as chat_rpc

    await bots_rpc.shutdown(daemon)
    await chat_rpc.shutdown(daemon)
    daemon.store.conn.close()
    shutil.rmtree(sock, ignore_errors=True)


def chat_events(d: FakeDaemon, chat_id: str, kind: str | None = None) -> list[dict]:
    rows = d.store.conn.execute(
        "SELECT kind, data FROM chat_events WHERE chat_id=? ORDER BY seq", (chat_id,)
    ).fetchall()

    return [
        {"kind": r["kind"], "data": json.loads(r["data"])}
        for r in rows
        if kind is None or r["kind"] == kind
    ]


async def make_bot(d: FakeDaemon, name: str) -> str:
    bot = await d.invoke(
        "bot.create", {"name": name, "agent": "fake", "permission_mode": "bypassPermissions"}
    )
    return bot.id


async def test_wake_queue_holds_the_next_message_until_the_real_turn_ends(d):
    """ChatService.send returns once the message is stored and the turn is scheduled, before the
    turn starts; the bot marks the chat running before it calls send, so a second wake waits in
    the bot's queue and goes as the next turn after on_turn_end."""
    svc = d.service("bots")
    bot_id = await make_bot(d, "scout")
    await svc.wake(bot_id, "!sleep 0.3\n!say one")
    bc = await svc.ensure_chat(bot_id)
    cs = bc.chat_session_id
    assert d.service("chat").status(cs).value == "idle"  # send returned before the turn started
    assert svc.status_of(cs) == "working"
    await svc.wake(bot_id, "!say two")
    assert svc.queued(cs) == ["!say two"]  # held by the bot, not queued in the chat
    await wait_until(lambda: len(chat_events(d, cs, "turn_finished")) == 2)
    await wait_until(lambda: cs not in svc._running)
    assert [e["data"]["text"] for e in chat_events(d, cs, "assistant_text")] == ["one", "two"]
    users = chat_events(d, cs, "user_message")
    assert [u["data"].get("queued") for u in users] == [None, None]
    kinds = [e["kind"] for e in chat_events(d, cs) if e["kind"] != "status"]
    assert kinds.index("turn_finished") < [i for i, k in enumerate(kinds) if k == "user_message"][1]
    assert svc.queued(cs) == [] and svc.status_of(cs) == "done"


async def test_turn_events_are_stored_before_on_turn_end(d):
    """Lane E appends every event of a turn (turn_finished last) before it calls on_turn_end, and
    a queued next turn may start before an async callback runs; turn_events still reads the turn
    that ended."""
    chat = d.service("chat")
    seen_sync: list[list[str]] = []
    replies: list[str | None] = []

    def sync_cb(chat_id: str, outcome: str) -> None:
        seen_sync.append([e["kind"] for e in chat_events(d, chat_id) if e["kind"] != "status"])

    async def slow_cb(chat_id: str, outcome: str) -> None:
        await asyncio.sleep(0.05)  # like waiting on a group room's lock
        replies.append(ctxmod.final_reply(GroupStore(d.store).turn_events(chat_id)))

    chat.on_turn_end(sync_cb)
    chat.on_turn_end(slow_cb)
    c = await chat.start(cwd=str(d.paths.home), agent="fake")
    await chat.send(c.id, "!say one")
    await chat.send(c.id, "!sleep 0.2\n!say two")  # queued in the chat behind the first turn
    await wait_until(lambda: len(replies) == 2)
    assert replies == ["one", "two"]
    first = seen_sync[0]
    assert first[-1] == "turn_finished" and "assistant_text" in first
    assert first.count("turn_started") == 1  # the next turn had not started yet


async def test_group_reply_comes_from_the_real_member_turn(d):
    bot_id = await make_bot(d, "scout")
    g = await d.invoke("bot.group.create", {"name": "room", "bots": ["scout"]})
    await d.invoke("bot.group.post", {"group_id": g.id, "text": "@scout hello there"})
    rt = d.service("bot_groups")
    await wait_until(lambda: any(m.author == "bot" for m in rt.db.messages(g.id)))
    (line,) = [m for m in rt.db.messages(g.id) if m.author == "bot"]
    assert line.bot_id == bot_id and line.text.startswith("echo: ")
    assert "hello there" in line.text
