from __future__ import annotations

import pytest

from pepo.contracts.connectors import API_BASE_ENV
from tests.fakes.telegram import FakeTelegramServer

from .fake_ctx import BOT_ID, TOKEN, USERNAME


@pytest.fixture
async def fake_tg(monkeypatch):
    """A running fake Bot API with the test bot registered; PEPO_TELEGRAM_API_URL points at it."""
    fake = FakeTelegramServer()
    base = await fake.start()
    monkeypatch.setenv(API_BASE_ENV["telegram"], base)
    fake.register_bot(TOKEN, id=BOT_ID, username=USERNAME, first_name="Scout")
    yield fake
    await fake.stop()
