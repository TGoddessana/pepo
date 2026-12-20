"""The Bot API client against the fake server: calls, error kinds, and no token in any error.
Cases follow tmp/orca/src/main/telegram/telegram-bot-api.test.ts (uploads left out: P3 sends
text only)."""

from __future__ import annotations

import aiohttp
import pytest

from pepo.connectors.telegram.api_types import (
    TelegramApiError,
    classify_telegram_api_error,
    is_permanent_send_failure,
    redact_telegram,
)
from pepo.connectors.telegram.bot_api import TelegramBotApi

from .fake_ctx import TOKEN


@pytest.fixture
async def http():
    async with aiohttp.ClientSession() as s:
        yield s


async def test_get_me_and_error_kinds_without_token(fake_tg, http):
    api = TelegramBotApi(TOKEN, fake_tg.base_url + "/", session=http)
    me = await api.get_me()
    assert me["username"] == "scout_a8f29c10fe_bot"
    assert TOKEN not in repr(api)

    fake_tg.inject_error(TOKEN, "getMe", status=429, description="Too Many Requests", retry_after=7)
    with pytest.raises(TelegramApiError) as e:
        await api.get_me()
    assert (e.value.kind, e.value.retry_after_s) == ("rate_limit", 7)

    fake_tg.inject_error(TOKEN, "getUpdates", status=409, description="Conflict: terminated")
    with pytest.raises(TelegramApiError) as e:
        await api.get_updates(timeout_s=0)
    assert e.value.kind == "conflict"

    bad = TelegramBotApi("999999:" + "z" * 35, fake_tg.base_url, session=http)
    with pytest.raises(TelegramApiError) as e:
        await bad.get_me()
    assert e.value.kind == "unauthorized"
    assert "z" * 35 not in str(e.value)

    # The description echoing the token (some proxies do) is masked too.
    fake_tg.inject_error(TOKEN, "getMe", status=500, description=f"boom at /bot{TOKEN}/getMe")
    with pytest.raises(TelegramApiError) as e:
        await api.get_me()
    assert TOKEN not in str(e.value) and TOKEN not in e.value.description
    assert e.value.kind == "api_error"


async def test_network_error_never_carries_the_token(http):
    api = TelegramBotApi(TOKEN, "http://127.0.0.1:9", session=http, request_timeout_s=2)
    with pytest.raises(TelegramApiError) as e:
        await api.get_me()
    assert e.value.kind == "network"
    assert TOKEN not in str(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__


async def test_html_fallback_resends_plain_on_entity_parse_error(fake_tg, http):
    api = TelegramBotApi(TOKEN, fake_tg.base_url, session=http)
    fake_tg.inject_error(
        TOKEN, "sendMessage", status=400, description="Bad Request: can't parse entities: x"
    )
    msg = await api.send_message_with_html_fallback(
        chat_id=5, html="<b>hi", plain_fallback="hi", reply_to_message_id=3
    )
    assert msg["text"] == "hi"
    calls = fake_tg.calls_of("sendMessage")
    assert calls[0].body["parse_mode"] == "HTML" and calls[0].result is None
    assert "parse_mode" not in calls[1].body
    assert calls[1].body["reply_parameters"] == {
        "message_id": 3,
        "allow_sending_without_reply": True,
    }


async def test_get_updates_long_poll_and_offset(fake_tg, http):
    api = TelegramBotApi(TOKEN, fake_tg.base_url, session=http)
    a = fake_tg.dm(TOKEN, user_id=1, text="one")
    fake_tg.dm(TOKEN, user_id=1, text="two")
    ups = await api.get_updates(timeout_s=1, allowed_updates=("message",))
    assert [u["message"]["text"] for u in ups] == ["one", "two"]
    first = ups[0]["update_id"]
    ups = await api.get_updates(offset=first + 1, timeout_s=1)
    assert [u["message"]["text"] for u in ups] == ["two"]
    assert fake_tg.calls_of("getUpdates")[0].body["allowed_updates"] == ["message"]
    assert a["message_id"] > 0


def test_classify_and_permanence():
    assert classify_telegram_api_error(400, 400, "Bad Request: can't parse entities") == (
        "entity_parse"
    )
    assert classify_telegram_api_error(200, 429, "x") == "rate_limit"
    assert classify_telegram_api_error(403, None, "Forbidden") == "api_error"

    def err(status, kind=None):
        return TelegramApiError(
            method="sendMessage", http_status=status, description="d", kind=kind
        )

    assert is_permanent_send_failure(err(400))  # chat not found
    assert is_permanent_send_failure(err(403))  # bot kicked
    assert is_permanent_send_failure(err(401))  # token revoked
    assert not is_permanent_send_failure(err(429))
    assert not is_permanent_send_failure(err(500))
    assert not is_permanent_send_failure(err(0, "network"))
    assert not is_permanent_send_failure(ValueError("x"))


def test_redact_masks_url_paths_and_bare_tokens():
    assert TOKEN not in redact_telegram(f"POST https://api.telegram.org/bot{TOKEN}/getMe")
    assert "bot***/getMe" in redact_telegram(f"https://api.telegram.org/bot{TOKEN}/getMe")
    assert redact_telegram(f"token {TOKEN} here") == "token *** here"
