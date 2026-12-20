"""Slack over Socket Mode, straight from the daemon (no public URL, no cloud; docs/02 section 4).

Connect: auth.test with the bot token (xoxb-) to learn the bot's user id and team, then
apps.connections.open with the app-level token (xapp-) for a WebSocket URL. Every envelope that
has an envelope_id is acked at once (Slack redelivers what is not acked within 3 seconds); then:
  hello       -> connected
  disconnect  -> Slack is about to close this socket (refresh): open a new one now
  events_api  -> the event inside (below)
A socket that drops reconnects with backoff (1, 2, 5, 10, 30 s); an auth error stops and waits for
new tokens (`pepo connectors set-token` restarts the connector).

Events (Slack app subscriptions: app_mention, message.im, message.channels / message.groups for
thread replies, reaction_added):
  app_mention                       -> deliver (a new thread rooted at the message, or its thread)
  message in a DM (channel_type im) -> deliver to the Home Chat
  message in a thread the bot owns  -> deliver with mentioned=False (no mention needed)
  any other human message           -> event "message" only
  reaction_added                    -> event "reaction" only
Ignored: the bot's own messages and other bots' (bot_id), edits, deletes and other subtypes.
A channel message that mentions the bot arrives twice (message and app_mention); the message copy
is left to app_mention. The hub dedupes by ts too.

Posting: chat.postMessage with thread_ts as the bot's own Slack app; a notice for one person is
chat.postEphemeral (falls back to a thread reply where Slack refuses an ephemeral message).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections import OrderedDict
from typing import Any

import aiohttp

from pepo.contracts.connectors import (
    POST_MAX_CHARS,
    ConnectorEvent,
    ConnectorPostError,
    ConnectorStatus,
    IncomingMessage,
    Person,
    Place,
    redact,
)
from pepo.contracts.ids import now_ms

from ..text import split_text
from .api import SlackApi, SlackError

log = logging.getLogger("pepo.connectors.slack")

BACKOFF_S = (1.0, 2.0, 5.0, 10.0, 30.0)
HEARTBEAT_S = 30.0
# Recent event_ids: Slack redelivers an envelope it thinks was not acked (retry_attempt, same
# event_id), e.g. around a reconnect. Redeliveries come within minutes, so memory is enough.
SEEN_EVENTS_MAX = 2000
# Message subtypes that are still a person writing (others: edits, deletes, joins, bot posts).
HUMAN_SUBTYPES = frozenset({None, "", "thread_broadcast", "file_share"})


def ts_to_ms(ts: str | None) -> int:
    try:
        return int(float(ts or 0) * 1000)
    except ValueError:
        return now_ms()


class SlackConnector:
    kind = "slack"

    def __init__(self, ctx: Any):
        self.ctx = ctx
        self.backoff_s: tuple[float, ...] = BACKOFF_S
        self.api: SlackApi | None = None
        self._session: aiohttp.ClientSession | None = None
        self._task: asyncio.Task[None] | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._handlers: set[asyncio.Task[Any]] = set()
        self._users: dict[str, str | None] = {}
        self._channels: dict[str, str] = {}
        self._seen_events: OrderedDict[str, None] = OrderedDict()
        self._order: dict[str, asyncio.Lock] = {}
        self._stopping = False
        self.bot_user_id: str | None = ctx.config.settings.get("bot_user_id")
        self.team_id: str | None = ctx.config.settings.get("team_id")

    # ------------------------------------------------------------------ tokens

    def _token(self, key: str) -> str | None:
        return self.ctx.tokens.get(self.ctx.config.id, key)

    def _missing(self) -> list[str]:
        return [k for k in ("bot_token", "app_token") if not self._token(k)]

    def _ensure_api(self) -> SlackApi:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
            self.api = SlackApi(self.ctx.api_base(), self._session)
        assert self.api is not None
        return self.api

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        missing = self._missing()
        if missing:
            self.ctx.set_status("needs_token", "missing: " + ", ".join(missing))
            return
        self._stopping = False
        self._ensure_api()
        self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self) -> None:
        self._stopping = True
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(BaseException):
                await self._task
            self._task = None
        for t in list(self._handlers):
            t.cancel()
        for t in list(self._handlers):
            with contextlib.suppress(BaseException):
                await t
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def _run(self) -> None:
        attempt = 0
        while not self._stopping:
            detail = "disconnected"
            try:
                self.ctx.set_status("connecting")
                await self._auth()
                url = await self._open_url()
                outcome = await self._socket(url)
                if outcome == "refresh":
                    attempt = 0
                    continue  # Slack asked us to move to a new socket: no wait
                if outcome == "hello":
                    attempt = 0
                if outcome == "disabled":
                    detail = "Socket Mode is off for this Slack app"
                    attempt = max(attempt, len(self.backoff_s) - 1)
            except asyncio.CancelledError:
                raise
            except SlackError as e:
                if e.is_auth:
                    self.ctx.set_status(
                        "error", f"{e.code}: check the tokens (pepo connectors set-token)"
                    )
                    return
                detail = str(e)
            except Exception as e:
                detail = redact(f"{type(e).__name__}: {e}")
            if self._stopping:
                return
            delay = self.backoff_s[min(attempt, len(self.backoff_s) - 1)]
            attempt += 1
            self.ctx.set_status("connecting", f"{detail}; retrying in {delay:g}s")
            await asyncio.sleep(delay)

    async def _auth(self) -> dict[str, Any]:
        token = self._token("bot_token")
        if not token:
            raise SlackError("auth.test", "not_authed")
        data = await self._ensure_api().call("auth.test", token, form={})
        self.bot_user_id = data.get("user_id") or self.bot_user_id
        self.team_id = data.get("team_id") or self.team_id
        learned = {"bot_user_id": self.bot_user_id, "team_id": self.team_id}
        if data.get("team"):
            learned["team_name"] = data["team"]
        self.ctx.update_settings(**{k: v for k, v in learned.items() if v})
        return data

    async def _open_url(self) -> str:
        token = self._token("app_token")
        if not token:
            raise SlackError("apps.connections.open", "not_authed")
        data = await self._ensure_api().call("apps.connections.open", token, form={})
        url = data.get("url")
        if not url:
            raise SlackError("apps.connections.open", "no_url")
        return str(url)

    async def _socket(self, url: str) -> str:
        """Read one socket until it ends: "refresh" (Slack's disconnect), "disabled" (Socket
        Mode turned off), "hello" (it worked, then dropped) or "closed" (dropped before hello)."""
        session = self._session
        assert session is not None
        got_hello = False
        async with session.ws_connect(url, heartbeat=HEARTBEAT_S) as ws:
            self._ws = ws
            try:
                async for m in ws:
                    if m.type != aiohttp.WSMsgType.TEXT:
                        if m.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                            break
                        continue
                    try:
                        data = json.loads(m.data)
                    except ValueError:
                        continue
                    if not isinstance(data, dict):
                        continue
                    eid = data.get("envelope_id")
                    if eid:
                        await ws.send_json({"envelope_id": eid})
                    t = data.get("type")
                    if t == "hello":
                        got_hello = True
                        self.ctx.set_status("connected")
                    elif t == "disconnect":
                        # "link_disabled": Socket Mode was turned off for the app; retrying
                        # at once would loop, so it waits like a dropped socket.
                        if data.get("reason") == "link_disabled":
                            return "disabled"
                        return "refresh"
                    elif t == "events_api":
                        self._spawn(self._on_payload(data.get("payload") or {}))
            finally:
                self._ws = None
        return "hello" if got_hello else "closed"

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._handlers.add(task)
        task.add_done_callback(self._handler_done)

    def _handler_done(self, task: asyncio.Task[Any]) -> None:
        self._handlers.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("slack event failed: %s", redact(repr(task.exception())))

    # ------------------------------------------------------------------ inbound

    def _first_time(self, event_id: Any) -> bool:
        if not event_id:
            return True
        key = str(event_id)
        if key in self._seen_events:
            return False
        self._seen_events[key] = None
        while len(self._seen_events) > SEEN_EVENTS_MAX:
            self._seen_events.popitem(last=False)
        return True

    async def _on_payload(self, payload: dict[str, Any]) -> None:
        event = payload.get("event")
        if not isinstance(event, dict) or not self._first_time(payload.get("event_id")):
            return
        # One channel's events in the order Slack sent them: each handler awaits lookups
        # (users.info ...) before it delivers, and a thread reply typed right after a mention
        # must find the thread the mention opened. asyncio.Lock wakes waiters first in, first out.
        item = event.get("item")
        channel = str(
            event.get("channel") or (item.get("channel") if isinstance(item, dict) else "") or ""
        )
        lock = self._order.setdefault(channel, asyncio.Lock())
        async with lock:
            await self.handle_event(event, team_id=payload.get("team_id") or self.team_id)

    def _strip_mention(self, text: str) -> str:
        if self.bot_user_id:
            text = re.sub(rf"<@{re.escape(self.bot_user_id)}(\|[^>]*)?>", "", text)
        return re.sub(r"[ \t]{2,}", " ", text).strip()

    def _listens_in(self, channel: str) -> bool:
        allowed = self.ctx.config.settings.get("channels")
        return not allowed or channel in allowed

    async def handle_event(self, event: dict[str, Any], *, team_id: str | None) -> None:
        cid = self.ctx.config.id
        bot_id = self.ctx.config.bot_id
        etype = event.get("type")
        if etype == "reaction_added":
            item = event.get("item") or {}
            user = event.get("user")
            if not user or user == self.bot_user_id:
                return
            place = (
                Place(
                    connector_id=cid,
                    kind="slack",
                    workspace=team_id,
                    channel=str(item.get("channel")),
                    thread=item.get("ts"),
                    label=await self._channel_label(str(item.get("channel"))),
                )
                if item.get("channel")
                else None
            )
            self.ctx.emit(
                ConnectorEvent(
                    source="slack",
                    event="reaction",
                    connector_id=cid,
                    bot_id=bot_id,
                    place=place,
                    person=Person(kind="slack", id=user, name=await self._user_name(user)),
                    at=now_ms(),
                    data={"reaction": event.get("reaction"), "item_user": event.get("item_user")},
                )
            )
            return
        if etype not in ("app_mention", "message"):
            return
        if event.get("subtype") not in HUMAN_SUBTYPES:
            return  # edits, deletes, joins, bot posts
        user = event.get("user")
        if not user or event.get("bot_id") or user == self.bot_user_id:
            return
        channel = str(event.get("channel") or "")
        ts = str(event.get("ts") or "")
        if not channel or not ts:
            return
        thread_ts = event.get("thread_ts")
        raw = str(event.get("text") or "")
        is_dm = event.get("channel_type") == "im"
        mentions_bot = bool(self.bot_user_id) and f"<@{self.bot_user_id}" in raw
        person = Person(kind="slack", id=str(user), name=await self._user_name(str(user)))
        place = Place(
            connector_id=cid,
            kind="slack",
            workspace=team_id,
            channel=channel,
            thread=thread_ts if is_dm else (thread_ts or ts),
            is_dm=is_dm,
            label="DM" if is_dm else await self._channel_label(channel),
        )
        text = self._strip_mention(raw)
        files = [
            str(f.get("url_private") or f.get("permalink"))
            for f in event.get("files") or []
            if isinstance(f, dict) and (f.get("url_private") or f.get("permalink"))
        ]
        at = ts_to_ms(ts)
        self.ctx.emit(
            ConnectorEvent(
                source="slack",
                event="mentioned" if etype == "app_mention" else "message",
                connector_id=cid,
                bot_id=bot_id,
                place=place,
                person=person,
                text=text,
                at=at,
                data={"ts": ts, "channel": channel},
            )
        )
        if etype == "message" and not is_dm:
            if mentions_bot:
                return  # app_mention brings this one
            if not thread_ts or not self._listens_in(channel) or not self.ctx.owns_thread(place):
                return  # not for the bot: an event at most
            mentioned = False
        elif etype == "app_mention":
            if not self._listens_in(channel):
                return
            mentioned = True
        else:
            mentioned = True  # a DM is always addressed to the bot
        await self.ctx.deliver(
            IncomingMessage(
                connector_id=cid,
                bot_id=bot_id,
                place=place,
                person=person,
                text=text,
                message_id=ts,
                at=at,
                mentioned=mentioned,
                files=files,
            )
        )

    async def _user_name(self, user: str) -> str | None:
        if user in self._users:
            return self._users[user]
        name: str | None = None
        token = self._token("bot_token")
        if token and self.api is not None:
            try:
                data = await self.api.call("users.info", token, form={"user": user})
                u = data.get("user") or {}
                prof = u.get("profile") or {}
                name = (
                    prof.get("display_name") or prof.get("real_name") or u.get("real_name")
                ) or u.get("name")
            except ConnectorPostError as e:
                log.debug("users.info %s: %s", user, e)
        self._users[user] = name
        return name

    async def _channel_label(self, channel: str) -> str:
        if channel in self._channels:
            return self._channels[channel]
        label = f"#{channel}"
        token = self._token("bot_token")
        if token and self.api is not None:
            try:
                data = await self.api.call("conversations.info", token, form={"channel": channel})
                name = (data.get("channel") or {}).get("name")
                if name:
                    label = f"#{name}"
            except ConnectorPostError as e:
                log.debug("conversations.info %s: %s", channel, e)
        self._channels[channel] = label
        return label

    # ------------------------------------------------------------------ outbound

    async def post(self, place: Place, text: str, *, reply_to: str | None = None) -> str:
        token = self._token("bot_token")
        if not token:
            raise ConnectorPostError("slack: no bot token", retryable=True)
        api = self._ensure_api()
        first: str | None = None
        for piece in split_text(text, POST_MAX_CHARS["slack"]):
            body: dict[str, Any] = {"channel": place.channel, "text": piece}
            if place.thread:
                body["thread_ts"] = place.thread
            data = await api.call("chat.postMessage", token, json=body)
            first = first or data.get("ts")
        return str(first or "")

    async def notice(self, place: Place, person: Person, text: str) -> None:
        token = self._token("bot_token")
        if not token:
            raise ConnectorPostError("slack: no bot token", retryable=True)
        body: dict[str, Any] = {"channel": place.channel, "user": person.id, "text": text}
        if place.thread:
            body["thread_ts"] = place.thread
        try:
            await self._ensure_api().call("chat.postEphemeral", token, json=body)
        except SlackError as e:
            if e.retryable or e.is_auth:
                raise
            await self.post(place, text)  # e.g. ephemeral not allowed there: reply instead

    async def check(self) -> ConnectorStatus:
        cfg = self.ctx.config

        def status(state: str, detail: str | None) -> ConnectorStatus:
            return ConnectorStatus(
                connector_id=cfg.id,
                bot_id=cfg.bot_id,
                kind="slack",
                state=state,  # type: ignore[arg-type]
                detail=redact(detail) if detail else None,
                since=now_ms(),
                has_tokens=not self._missing(),
            )

        missing = self._missing()
        if missing:
            return status("needs_token", "missing: " + ", ".join(missing))
        try:
            data = await self._auth()
            await self._open_url()
        except ConnectorPostError as e:
            return status("error", str(e))
        team = data.get("team") or data.get("team_id") or "?"
        return status("connected", f"{team} as {data.get('user') or data.get('user_id')}")
