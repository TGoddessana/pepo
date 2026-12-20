"""Daemon level: a real bot (bot.* handlers on a FakeDaemon), the connector's cursors and seen
keys in the real connector_cursors table, and a stand-in for lane K's hub that hands a Telegram
DM to the Home Chat and a group mention to a new thread chat. Restarting the connector neither
replays nor skips."""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any

import pytest

from pepo.bots.core_testing import FakeChatService
from pepo.connectors.telegram.connector import TelegramConnector
from pepo.contracts.connectors import (
    API_BASE_DEFAULT,
    API_BASE_ENV,
    ConnectorConfig,
    ConnectorEvent,
    ConnectorState,
    IncomingMessage,
    Place,
)
from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import BotDetail
from pepo.contracts.testing import FakeDaemon

from .fake_ctx import TOKEN, USERNAME, MemTokens


class DbCtx:
    """ConnectorContext over the daemon's store; deliver plays a minimal hub."""

    def __init__(self, d: FakeDaemon, config: ConnectorConfig):
        self.d = d
        self.config = config
        self.tokens = MemTokens()
        self.tokens.set(config.id, "bot_token", TOKEN)
        self.threads: dict[str, str] = {}  # Place.key -> bot_chat id
        self.events: list[ConnectorEvent] = []
        self.states: list[str] = []

    def api_base(self) -> str:
        return os.environ.get(API_BASE_ENV["telegram"]) or API_BASE_DEFAULT["telegram"]

    async def deliver(self, msg: IncomingMessage) -> str:
        bots = self.d.service("bots")
        label = f"{msg.person.name} via Telegram"
        if msg.place.is_dm:
            await bots.wake(msg.bot_id, msg.text, author=label)
            return "started"
        chat_id = self.threads.get(msg.place.key)
        if chat_id is None:
            bc = await bots.ensure_chat(msg.bot_id, kind="thread", title=msg.place.label)
            chat_id = self.threads[msg.place.key] = bc.id
        await bots.wake(msg.bot_id, msg.text, bot_chat_id=chat_id, author=label)
        return "started"

    def emit(self, ev: ConnectorEvent) -> None:
        self.events.append(ev)

    def owns_thread(self, place: Place) -> bool:
        return place.key in self.threads

    def set_status(self, state: ConnectorState, detail: str | None = None) -> None:
        self.states.append(state)

    def update_settings(self, **learned: Any) -> None:
        settings = {**self.config.settings, **learned}
        with self.d.store.tx() as c:
            c.execute(
                "UPDATE connectors SET settings=?, updated_at=? WHERE id=?",
                (json.dumps(settings), now_ms(), self.config.id),
            )
        self.config = self.config.model_copy(update={"settings": settings})

    def _get(self, name: str) -> str | None:
        r = self.d.store.conn.execute(
            "SELECT value FROM connector_cursors WHERE connector_id=? AND name=?",
            (self.config.id, name),
        ).fetchone()
        return r[0] if r else None

    def _put(self, name: str, value: str) -> None:
        with self.d.store.tx() as c:
            c.execute(
                "INSERT INTO connector_cursors(connector_id, name, value, updated_at)"
                " VALUES (?,?,?,?) ON CONFLICT(connector_id, name)"
                " DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (self.config.id, name, value, now_ms()),
            )

    def seen(self, key: str) -> bool:
        return self._get(f"seen:{key}") is not None

    def mark_seen(self, key: str) -> None:
        self._put(f"seen:{key}", "1")

    def cursor(self, name: str) -> str | None:
        return self._get(name)

    def set_cursor(self, name: str, value: str) -> None:
        self._put(name, value)


@pytest.fixture
async def env(tmp_path):
    d = FakeDaemon.open(tmp_path)
    chat = FakeChatService(d)
    d.register_service("chat", chat)
    await d.setup_modules("bots")
    yield d, chat
    d.store.conn.close()


async def wait_until(pred, timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


async def test_dm_and_group_mention_reach_the_bot_and_restart_does_not_replay(
    env, fake_tg, tmp_path
):
    d, chat = env
    bot = await d.invoke("bot.create", {"name": "Scout", "agent": "fake"})
    now = now_ms()
    cfg = ConnectorConfig(
        id="conn_tg0000000001", bot_id=bot.id, kind="telegram", created_at=now, updated_at=now
    )
    with d.store.tx() as c:
        c.execute(
            "INSERT INTO connectors(id, bot_id, kind, settings, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?)",
            (cfg.id, bot.id, "telegram", "{}", now, now),
        )
    ctx = DbCtx(d, cfg)
    state_path = d.paths.connectors / "telegram" / f"{cfg.id}.json"
    conn = TelegramConnector(ctx, poll_timeout_s=1, base_backoff_s=0.02, state_path=state_path)
    await conn.start()
    try:
        fake_tg.dm(TOKEN, user_id=500001, text="what broke last night?", first_name="Maya")
        await wait_until(lambda: any(t == "what broke last night?" for _, t, _ in chat.sends))
        detail = BotDetail.model_validate(await d.invoke("bot.get", {"bot": bot.id}))
        home = next(bc for bc in detail.chats if bc.kind == "home")
        sent_to, text, author = chat.sends[-1]
        assert sent_to == home.chat_session_id and author == "Maya via Telegram"
        await chat.finish_turn(home.chat_session_id)  # a later DM starts a turn at once

        fake_tg.mention(TOKEN, chat_id=-100500, user_id=500001, text="check the deploy logs")
        await wait_until(lambda: len(ctx.threads) == 1)
        detail = BotDetail.model_validate(await d.invoke("bot.get", {"bot": bot.id}))
        thread_chat = next(bc for bc in detail.chats if bc.kind == "thread")
        assert thread_chat.title == "Ops"
        assert chat.sends[-1][0] == thread_chat.chat_session_id
        assert chat.sends[-1][1].endswith("check the deploy logs")

        # Learned settings are stored on the connector row.
        row = d.store.conn.execute(
            "SELECT settings FROM connectors WHERE id=?", (cfg.id,)
        ).fetchone()
        assert json.loads(row[0]) == {"bot_username": USERNAME, "telegram_bot_id": "100001001"}

        # The turn's answer goes back to the thread.
        place = next(iter(ctx.threads))
        thread_place = Place(
            connector_id=cfg.id, kind="telegram", channel="-100500", thread=place.split("|")[3]
        )
        await conn.post(thread_place, "Deploy failed at step 3.")
        assert fake_tg.sent_texts(TOKEN)[-1] == "Deploy failed at step 3."
    finally:
        await conn.stop()

    sends_before = len(chat.sends)
    offset = ctx.cursor("update_offset")
    assert offset is not None and int(offset) > 0
    assert state_path.exists() and oct(state_path.stat().st_mode & 0o777) == "0o600"

    # A new connector on the same store: old updates are not delivered again.
    conn2 = TelegramConnector(ctx, poll_timeout_s=1, base_backoff_s=0.02, state_path=state_path)
    await conn2.start()
    try:
        fake_tg.dm(TOKEN, user_id=500001, text="and now?", first_name="Maya")
        await wait_until(lambda: len(chat.sends) == sends_before + 1)
        await asyncio.sleep(0.1)
        assert [t for _, t, _ in chat.sends[sends_before:]] == ["and now?"]
    finally:
        await conn2.stop()
    assert "connected" in ctx.states
    assert [e.event for e in ctx.events].count("mentioned") == 3
