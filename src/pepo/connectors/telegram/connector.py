"""The Telegram connector: getUpdates long-poll in, sendMessage out.

The poll loop is ported from tmp/orca/src/main/telegram/telegram-poller.ts (MIT, see
THIRD_PARTY_NOTICES.md) and the answer delivery from telegram-bridge-delivery.ts:186-230. What
changed for pepo:
- one connector per bot connection (contracts.connectors.Connector), not a manager of pollers;
- the update offset lives in the hub's cursor table (ctx.cursor / ctx.set_cursor) and the
  per-message dedupe in ctx.seen / ctx.mark_seen;
- who may ask is the hub's call (ctx.deliver); the router only says who spoke;
- no status message, Stop button or prompt buttons (pepo's seam has none in P3).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import aiohttp

from pepo.contracts.connectors import (
    ConnectorContext,
    ConnectorEvent,
    ConnectorPostError,
    ConnectorState,
    ConnectorStatus,
    IncomingMessage,
    Person,
    Place,
)
from pepo.contracts.paths import PepoPaths

from .addressing import Target, target_of_place
from .api_types import TelegramApiError, is_permanent_send_failure, redact_telegram
from .bot_api import DEFAULT_REQUEST_TIMEOUT_S, TelegramBotApi
from .format import chunk_telegram_html, markdown_to_telegram_html, strip_telegram_html
from .router import BotIdentity, Route, TelegramRouter
from .state import ThreadStore

log = logging.getLogger("pepo.connectors.telegram")

TOKEN_KEY = "bot_token"
OFFSET_CURSOR = "update_offset"
# tmp/orca/src/main/telegram/telegram-poller.ts:12 also asks for callback_query (its inline
# buttons); pepo posts no buttons, so only messages.
ALLOWED_UPDATES: tuple[str, ...] = ("message",)
# tmp/orca/src/main/telegram/telegram-poller.ts:15, 86-88
MAX_HANDLER_ATTEMPTS = 3
DEFAULT_POLL_TIMEOUT_S = 30
DEFAULT_BASE_BACKOFF_S = 1.0
DEFAULT_MAX_BACKOFF_S = 30.0
ACCEPTED = ("started", "queued")
SEEN_EMOJI = "\U0001f440"  # eyes; tmp/orca/src/main/telegram/telegram-bridge-slots.ts:39

CONFLICT_DETAIL = "Another app or computer is polling this Telegram bot."  # telegram-poller.ts:216
REJECTED_DETAIL = "Telegram rejected this bot token."  # telegram-poller.ts:221
NEEDS_TOKEN_DETAIL = "Add the bot token from BotFather."
PRIVACY_DETAIL = (
    "group privacy is on, so @mentions in groups don't reach it: in BotFather send /setprivacy"
    " and choose Disable"
)


def _now_ms() -> int:
    return int(time.time() * 1000)


class TelegramConnector:
    def __init__(
        self,
        ctx: ConnectorContext,
        *,
        poll_timeout_s: int = DEFAULT_POLL_TIMEOUT_S,
        base_backoff_s: float = DEFAULT_BASE_BACKOFF_S,
        max_backoff_s: float = DEFAULT_MAX_BACKOFF_S,
        request_timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
        state_path: Any = None,
    ):
        self.ctx = ctx
        self.poll_timeout_s = poll_timeout_s
        self.base_backoff_s = base_backoff_s
        self.max_backoff_s = max_backoff_s
        self.request_timeout_s = request_timeout_s
        cid = ctx.config.id
        path = state_path or PepoPaths.from_env().connectors / "telegram" / f"{cid}.json"
        self.state = ThreadStore(path)
        self.router = TelegramRouter(
            connector_id=cid,
            identity=self.identity,
            state=self.state,
            owns_thread=ctx.owns_thread,
            seen=ctx.seen,
        )
        self._bot_name: str | None = None
        self._group_privacy = False  # getMe said can_read_all_group_messages is false
        self._session: aiohttp.ClientSession | None = None
        self._task: asyncio.Task[None] | None = None
        self._status: tuple[str, str | None] | None = None
        self.last_error: str | None = None
        self._failed: tuple[int, int] | None = None  # (update_id, attempts)

    # ------------------------------------------------------------------ identity / plumbing

    def identity(self) -> BotIdentity:
        s = self.ctx.config.settings
        username = str(s.get("bot_username") or "")
        return BotIdentity(
            telegram_bot_id=str(s.get("telegram_bot_id") or ""),
            username=username,
            name=self._bot_name or (f"@{username}" if username else "this bot"),
        )

    def _token(self) -> str | None:
        tok = self.ctx.tokens.get(self.ctx.config.id, TOKEN_KEY)
        return tok.strip() if tok and tok.strip() else None

    def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    def _api(self, token: str) -> TelegramBotApi:
        return TelegramBotApi(
            token,
            self.ctx.api_base(),
            session=self._http(),
            request_timeout_s=self.request_timeout_s,
        )

    def _set_status(self, state: ConnectorState, detail: str | None = None) -> None:
        detail = redact_telegram(detail) if detail else None
        if self._status == (state, detail):
            return
        self._status = (state, detail)
        self.ctx.set_status(state, detail)

    def _learn(self, me: dict[str, Any]) -> BotIdentity:
        """getMe tells the bot's id and @username (contracts: settings bot_username,
        telegram_bot_id are learned on connect)."""
        self._bot_name = str(me.get("first_name") or "") or None
        # Bot API getMe: false while BotFather's group privacy is on (absent: unknown)
        self._group_privacy = me.get("can_read_all_group_messages") is False
        learned = {
            "bot_username": str(me.get("username") or ""),
            "telegram_bot_id": str(me.get("id") or ""),
        }
        if any(self.ctx.config.settings.get(k) != v for k, v in learned.items()):
            self.ctx.update_settings(**learned)
        return self.identity()

    def _connected_detail(self, me: BotIdentity) -> str | None:
        """ "@name", plus a warning while group privacy is on. Found in the hands-on check
        2026-12-12: with privacy on, Telegram did not send the bot a group message that
        @mentioned it (only /commands and replies came), so group mentions looked ignored.
        orca records the flag only (tmp/orca/src/shared/connector-bot-telegram-contract.ts:49)."""
        name = f"@{me.username}" if me.username else None
        if not self._group_privacy:
            return name
        return f"{name or 'connected'} · {PRIVACY_DETAIL}"

    # ------------------------------------------------------------------ Connector

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        token = self._token()
        if token is None:
            self._set_status("needs_token", NEEDS_TOKEN_DETAIL)
            return
        self._set_status("connecting")
        self._task = asyncio.create_task(self._run(token), name=f"telegram:{self.ctx.config.id}")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if self._session is not None:
            await self._session.close()
            self._session = None
        self._set_status("off")

    async def check(self) -> ConnectorStatus:
        cfg = self.ctx.config
        token = self._token()
        state: ConnectorState
        detail: str | None
        if token is None:
            state, detail = "needs_token", NEEDS_TOKEN_DETAIL
        else:
            try:
                me = self._learn(await self._api(token).get_me())
                state, detail = "connected", self._connected_detail(me)
            except TelegramApiError as e:
                state = "error"
                detail = REJECTED_DETAIL if e.kind == "unauthorized" else e.description
        return ConnectorStatus(
            connector_id=cfg.id,
            bot_id=cfg.bot_id,
            kind="telegram",
            state=state,
            detail=redact_telegram(detail) if detail else None,
            since=_now_ms(),
            has_tokens=token is not None,
        )

    async def post(self, place: Place, text: str, *, reply_to: str | None = None) -> str:
        token = self._token()
        if token is None:
            raise ConnectorPostError("Telegram bot token is missing", retryable=True)
        try:
            target = target_of_place(place)
        except ValueError:
            raise ConnectorPostError(
                f"not a Telegram chat: {place.channel}", retryable=False
            ) from None
        reply_id = int(reply_to) if reply_to and reply_to.lstrip("-").isdigit() else None
        api = self._api(token)
        try:
            try:
                ids = await self._send_markdown(api, target, text, reply_id)
            except TelegramApiError as e:
                if e.migrate_to_chat_id is None:
                    raise
                # The group became a supergroup; send there once.
                moved = Target(
                    chat_id=e.migrate_to_chat_id,
                    kind=target.kind,
                    thread_id=target.thread_id,
                    root_message_id=target.root_message_id,
                )
                ids = await self._send_markdown(api, moved, text, reply_id)
        except TelegramApiError as e:
            log.warning("telegram post failed: %s", e)
            raise ConnectorPostError(str(e), retryable=not is_permanent_send_failure(e)) from None
        if not ids:
            raise ConnectorPostError("nothing to post", retryable=False)
        self.router.sent(place, ids)
        return str(ids[0])

    async def notice(self, place: Place, person: Person, text: str) -> None:
        """Telegram has no message only one person sees: a plain reply in the same place."""
        await self.post(place, text)

    # ------------------------------------------------------------------ sending

    async def _send_markdown(
        self, api: TelegramBotApi, target: Target, markdown: str, reply_id: int | None
    ) -> list[int]:
        """tmp/orca/src/main/telegram/telegram-bridge-delivery.ts:186-220 (without the footer:
        Telegram already shows the bot's name on each message)."""
        chunks = chunk_telegram_html(markdown_to_telegram_html(markdown))
        thread_id = target.thread_id if target.kind == "topic" else None
        first_reply = reply_id
        if first_reply is None and target.kind == "chain":
            first_reply = target.root_message_id
        sent: list[int] = []
        for i, html in enumerate(chunks):
            msg = await api.send_message_with_html_fallback(
                chat_id=target.chat_id,
                html=html,
                plain_fallback=strip_telegram_html(html),
                disable_web_page_preview=True,
                message_thread_id=thread_id,
                reply_to_message_id=first_reply if i == 0 else None,
            )
            mid = msg.get("message_id")
            if isinstance(mid, int):
                sent.append(mid)
        return sent

    async def _send_notice(
        self, token: str, target: Target, text: str, reply_to: int | None
    ) -> None:
        try:
            await self._send_markdown(self._api(token), target, text, reply_to)
        except TelegramApiError as e:
            log.warning("telegram notice failed: %s", e)

    # ------------------------------------------------------------------ poll loop

    async def _run(self, token: str) -> None:
        try:
            if not await self._connect(token):
                return
            await self._poll(token)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # never die silently
            self.last_error = redact_telegram(str(e))
            log.warning("telegram connector stopped: %s", self.last_error)
            self._set_status("error", self.last_error)

    async def _connect(self, token: str) -> bool:
        """getMe until it works; a rejected token stops here."""
        attempt = 0
        while True:
            try:
                self._learn(await self._api(token).get_me())
                return True
            except TelegramApiError as e:
                if e.kind == "unauthorized":
                    self.last_error = REJECTED_DETAIL
                    self._set_status("error", REJECTED_DETAIL)
                    return False
                attempt += 1
                await self._backoff(e, attempt)

    async def _backoff(self, e: TelegramApiError, attempt: int) -> None:
        if e.kind == "rate_limit":
            delay = max(0.1, e.retry_after_s if e.retry_after_s is not None else 1.0)
            self.last_error = f"Rate limited ({e.retry_after_s or 1:g}s)"
        else:
            # tmp/orca/src/main/telegram/telegram-poller.ts:238-244
            delay = min(self.max_backoff_s, self.base_backoff_s * 2 ** min(attempt - 1, 5))
            self.last_error = e.description
        self._set_status("connecting", f"Retrying: {self.last_error}")
        await asyncio.sleep(delay)

    async def _poll(self, token: str) -> None:
        """tmp/orca/src/main/telegram/telegram-poller.ts:164-250"""
        api = self._api(token)
        attempt = 0
        while True:
            try:
                offset = self._offset()
                updates = await api.get_updates(
                    offset=offset if offset > 0 else None,
                    timeout_s=self.poll_timeout_s,
                    allowed_updates=ALLOWED_UPDATES,
                )
                attempt = 0
                me = self.identity()
                self._set_status("connected", self._connected_detail(me))
                retry = False
                for update in updates:
                    uid = update.get("update_id")
                    if not isinstance(uid, int) or uid < offset:
                        continue
                    if not await self._handle_safely(update, uid):
                        retry = True
                        break
                    self._set_offset(uid + 1)
                if retry:
                    await asyncio.sleep(self.base_backoff_s)
            except asyncio.CancelledError:
                raise
            except TelegramApiError as e:
                if e.kind == "conflict":
                    self.last_error = CONFLICT_DETAIL
                    self._set_status("error", CONFLICT_DETAIL)
                    return
                if e.kind == "unauthorized":
                    self.last_error = REJECTED_DETAIL
                    self._set_status("error", REJECTED_DETAIL)
                    return
                if e.kind != "rate_limit":
                    attempt += 1
                await self._backoff(e, max(attempt, 1))
            except Exception as e:
                # Anything else (a cursor write failing ...) is transient too
                # (tmp/orca/src/main/telegram/telegram-poller.ts:233-245).
                attempt += 1
                wrapped = TelegramApiError(
                    method="poll",
                    http_status=0,
                    description=str(e) or type(e).__name__,
                    kind="network",
                )
                await self._backoff(wrapped, attempt)

    async def _handle_safely(self, update: dict[str, Any], uid: int) -> bool:
        """Run one update. A failing one is tried MAX_HANDLER_ATTEMPTS times, then skipped so it
        cannot stall the bot (tmp/orca/src/main/telegram/telegram-poller.ts:189-205).
        False: retry this update after a pause."""
        try:
            await self.handle_update(update)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.last_error = redact_telegram(str(e) or type(e).__name__)
            count = self._failed[1] + 1 if self._failed and self._failed[0] == uid else 1
            self._failed = (uid, count)
            if count < MAX_HANDLER_ATTEMPTS:
                return False
            log.warning(
                "telegram: skipped update %s after %s failed attempts: %s",
                uid,
                count,
                self.last_error,
            )
            return True

    def _offset(self) -> int:
        raw = self.ctx.cursor(OFFSET_CURSOR)
        try:
            return int(raw) if raw else 0
        except ValueError:
            return 0

    def _set_offset(self, nxt: int) -> None:
        """Only forward (tmp/orca/src/main/telegram/telegram-state-store.ts:96-104)."""
        if nxt > self._offset():
            self.ctx.set_cursor(OFFSET_CURSOR, str(nxt))

    # ------------------------------------------------------------------ one update

    async def handle_update(self, update: dict[str, Any]) -> Route:
        route = self.router.route(update)
        if route.kind == "migrated":
            for old, new in route.migrated or []:
                log.info("telegram: chat moved %s -> %s", old, new)
        elif route.kind == "notice" and route.notice is not None:
            token = self._token()
            if token:
                n = route.notice
                await self._send_notice(token, n.target, n.text, n.reply_to)
        elif route.kind == "message" and route.message is not None:
            routed = route.message
            cfg = self.ctx.config
            result = await self.ctx.deliver(
                IncomingMessage(
                    connector_id=cfg.id,
                    bot_id=cfg.bot_id,
                    place=routed.place,
                    person=routed.person,
                    text=routed.text,
                    message_id=routed.message_id,
                    at=routed.at,
                    mentioned=routed.mentioned,
                )
            )
            # The hub has it now: a later step failing (and the update being retried) must not
            # hand the same message over again.
            if route.dedupe_key:
                self.ctx.mark_seen(route.dedupe_key)
            if result in ACCEPTED:
                self.router.accepted(routed)
                await self._react_seen(routed.target.chat_id, int(routed.message_id))
            else:
                self.router.refused(routed)
        self._emit(route)
        if route.dedupe_key:
            self.ctx.mark_seen(route.dedupe_key)
        return route

    async def _react_seen(self, chat_id: int, message_id: int) -> None:
        """Best effort: show the message was picked up."""
        token = self._token()
        if not token:
            return
        try:
            await self._api(token).set_message_reaction(
                chat_id=chat_id, message_id=message_id, emoji=SEEN_EMOJI
            )
        except TelegramApiError:
            pass

    def _emit(self, route: Route) -> None:
        """Automation events (contracts.automations.EVENT_KINDS["telegram"]): "message" for every
        fresh human message the bot sees, "mentioned" when it is a DM or speaks to the bot."""
        heard = route.heard
        if heard is None:
            return
        cfg = self.ctx.config
        base = {
            "source": "telegram",
            "connector_id": cfg.id,
            "bot_id": cfg.bot_id,
            "person": heard.person,
            "text": heard.text,
            "at": heard.at,
            "data": {"message_id": heard.message_id},
        }
        self.ctx.emit(
            ConnectorEvent(event="message", place=heard.place, url=heard.place.url, **base)
        )
        if heard.mentioned:
            place = route.message.place if route.message is not None else heard.place
            self.ctx.emit(ConnectorEvent(event="mentioned", place=place, url=place.url, **base))
