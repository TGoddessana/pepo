"""A small aiohttp client for the Telegram Bot API (JSON calls only; no uploads in P3).

Ported from tmp/orca/src/main/telegram/telegram-bot-api.ts and telegram-http-transport.ts (MIT,
see THIRD_PARTY_NOTICES.md). The token lives only in the request URL; every error text that
could quote that URL goes through redact_telegram.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import aiohttp

from .api_types import TelegramApiError, as_dict, redact_telegram

# tmp/orca/src/main/telegram/telegram-http-transport.ts:12
DEFAULT_REQUEST_TIMEOUT_S = 30.0


class TelegramBotApi:
    def __init__(
        self,
        token: str,
        api_base: str,
        *,
        session: aiohttp.ClientSession,
        request_timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
    ):
        self._token = token.strip()
        # tmp/orca/src/main/telegram/telegram-http-transport.ts:16-21 (trailing slashes dropped)
        self._base = api_base.strip().rstrip("/")
        self._session = session
        self._timeout_s = request_timeout_s

    def __repr__(self) -> str:  # never show the token
        return f"TelegramBotApi(base={self._base!r})"

    # ------------------------------------------------------------------ methods

    async def get_me(self) -> dict[str, Any]:
        return as_dict(await self.call("getMe", {}))

    async def get_updates(
        self,
        *,
        offset: int | None = None,
        timeout_s: int = 0,
        allowed_updates: tuple[str, ...] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        body: dict[str, Any] = {"timeout": timeout_s}
        if offset is not None:
            body["offset"] = offset
        if limit is not None:
            body["limit"] = limit
        if allowed_updates is not None:
            body["allowed_updates"] = list(allowed_updates)
        # tmp/orca/src/main/telegram/telegram-bot-api.ts:92-94: the HTTP wait outlives the poll
        wait = max(self._timeout_s, timeout_s + 15)
        result = await self.call("getUpdates", body, timeout_s=wait)
        return [u for u in result if isinstance(u, dict)] if isinstance(result, list) else []

    async def send_message(
        self,
        *,
        chat_id: int | str,
        text: str,
        parse_mode: str | None = None,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
        disable_web_page_preview: bool = False,
    ) -> dict[str, Any]:
        """tmp/orca/src/main/telegram/telegram-bot-api.ts:108-134"""
        body: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if parse_mode:
            body["parse_mode"] = parse_mode
        if message_thread_id is not None:
            body["message_thread_id"] = message_thread_id
        if reply_to_message_id is not None:
            body["reply_parameters"] = {
                "message_id": reply_to_message_id,
                "allow_sending_without_reply": True,
            }
        if disable_web_page_preview:
            body["link_preview_options"] = {"is_disabled": True}
        return as_dict(await self.call("sendMessage", body))

    async def send_message_with_html_fallback(
        self, *, html: str, plain_fallback: str, **kw: Any
    ) -> dict[str, Any]:
        """HTML first; Telegram refusing the markup sends the plain text instead.
        tmp/orca/src/main/telegram/telegram-bot-api.ts:136-150"""
        try:
            return await self.send_message(text=html, parse_mode="HTML", **kw)
        except TelegramApiError as e:
            if e.kind == "entity_parse":
                return await self.send_message(text=plain_fallback, **kw)
            raise

    async def set_message_reaction(
        self, *, chat_id: int | str, message_id: int, emoji: str | None
    ) -> None:
        """tmp/orca/src/main/telegram/telegram-bot-api.ts:204-216"""
        reaction = [{"type": "emoji", "emoji": emoji}] if emoji else []
        await self.call(
            "setMessageReaction",
            {"chat_id": chat_id, "message_id": message_id, "reaction": reaction},
        )

    # ------------------------------------------------------------------ transport

    async def call(
        self, method: str, body: dict[str, Any], *, timeout_s: float | None = None
    ) -> Any:
        """POST JSON; return `result` or raise TelegramApiError.
        tmp/orca/src/main/telegram/telegram-http-transport.ts:158-191"""
        url = f"{self._base}/bot{self._token}/{method}"
        timeout = aiohttp.ClientTimeout(total=timeout_s or self._timeout_s)
        try:
            async with self._session.post(url, json=body, timeout=timeout) as resp:
                status = resp.status
                text = await resp.text()
        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientError, TimeoutError, OSError) as e:
            # aiohttp errors may quote the URL; never let the token through
            # (tmp/orca/src/main/telegram/telegram-http-transport.ts:28-36)
            raise TelegramApiError(
                method=method,
                http_status=0,
                description=redact_telegram(str(e) or type(e).__name__ or "Network request failed"),
                kind="network",
            ) from None
        try:
            payload = json.loads(text) if text else None
        except ValueError:
            payload = None  # only a malformed body is an API error
        ok_shape = isinstance(payload, dict) and isinstance(payload.get("ok"), bool)
        data: dict[str, Any] = payload if ok_shape else {}  # type: ignore[assignment]
        if status >= 400 or not ok_shape or not data.get("ok") or "result" not in data:
            params = as_dict(data.get("parameters"))
            retry_after = params.get("retry_after")
            migrate = params.get("migrate_to_chat_id")
            code = data.get("error_code")
            raise TelegramApiError(
                method=method,
                http_status=status,
                error_code=code if isinstance(code, int) else None,
                description=str(data.get("description") or f"HTTP {status}"),
                retry_after_s=float(retry_after) if isinstance(retry_after, int | float) else None,
                migrate_to_chat_id=migrate if isinstance(migrate, int) else None,
            )
        return data["result"]
