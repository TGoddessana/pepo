"""Telegram Bot API errors and token redaction.

Ported from tmp/orca/src/main/telegram/telegram-api-types.ts (MIT, see THIRD_PARTY_NOTICES.md).
Wire objects stay plain dicts (the JSON Telegram sends); only errors get a class.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pepo.contracts.connectors import redact

TelegramApiErrorKind = Literal[
    "rate_limit", "conflict", "unauthorized", "entity_parse", "network", "api_error"
]

# tmp/orca/src/main/telegram/telegram-api-types.ts:140-144. The token sits in every URL path as
# "/bot<id>:<secret>/<method>"; contracts.redact's \b anchor does not match after "bot", so this
# pattern runs first.
_BOT_PATH_TOKEN = re.compile(r"bot\d{5,15}:[A-Za-z0-9_-]{20,}")
_BARE_TOKEN = re.compile(r"\b\d{5,15}:[A-Za-z0-9_-]{20,}")


def redact_telegram(text: str) -> str:
    """Mask a Telegram bot token anywhere in `text` (URL paths included), then every other token
    shape contracts.redact knows."""
    text = _BOT_PATH_TOKEN.sub("bot***", text)
    text = _BARE_TOKEN.sub("***", text)
    return redact(text)


def classify_telegram_api_error(
    http_status: int, error_code: int | None, description: str
) -> TelegramApiErrorKind:
    """tmp/orca/src/main/telegram/telegram-api-types.ts:146-162"""
    code = error_code if error_code is not None else http_status
    if code == 429:
        return "rate_limit"
    if code == 409:
        return "conflict"
    if code == 401:
        return "unauthorized"
    if code == 400 and re.search(r"can'?t parse entities", description, re.I):
        return "entity_parse"
    return "api_error"


class TelegramApiError(Exception):
    """A failed Bot API call. The message never carries the token
    (tmp/orca/src/main/telegram/telegram-api-types.ts:164-193)."""

    def __init__(
        self,
        *,
        method: str,
        http_status: int,
        description: str,
        error_code: int | None = None,
        retry_after_s: float | None = None,
        migrate_to_chat_id: int | None = None,
        kind: TelegramApiErrorKind | None = None,
    ):
        safe = redact_telegram(description)
        code = error_code if error_code is not None else http_status
        super().__init__(f"Telegram {method} failed ({code}): {safe}")
        self.method = method
        self.http_status = http_status
        self.error_code = error_code
        self.description = safe
        self.retry_after_s = retry_after_s
        self.migrate_to_chat_id = migrate_to_chat_id
        self.kind: TelegramApiErrorKind = kind or classify_telegram_api_error(
            http_status, error_code, safe
        )


def is_permanent_send_failure(err: BaseException) -> bool:
    """A send that will never work (unknown chat, kicked, bad request): the outbox drops it.
    tmp/orca/src/main/telegram/telegram-bridge-delivery.ts:222-230, plus 401 (token revoked),
    which contracts.connectors.ConnectorPostError lists as not retryable."""
    if not isinstance(err, TelegramApiError):
        return False
    if err.kind == "unauthorized":
        return True
    return err.kind not in ("entity_parse", "rate_limit", "network") and err.http_status in (
        400,
        403,
        404,
    )


def as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}
