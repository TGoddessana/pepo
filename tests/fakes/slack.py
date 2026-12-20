"""A fake Slack: the Web API methods pepo's Slack connector calls, plus a Socket Mode WebSocket.

    fake = FakeSlack()
    await fake.start()
    monkeypatch.setenv("PEPO_SLACK_API_URL", fake.api_url)
    ... set tokens fake.bot_token / fake.app_token on the connector ...
    await fake.wait_connected()
    eid = await fake.mention("U123", "hi", channel="C1")      # app_mention in #eng
    await fake.wait_ack(eid)
    post = await fake.wait_post(lambda p: p["thread_ts"] == ...)
    await fake.stop()

Web API (POST /api/<method>, JSON or form body, "Authorization: Bearer <token>"):
  auth.test, apps.connections.open (app token only), chat.postMessage, chat.postEphemeral,
  users.info, conversations.info. A wrong token gets {"ok": false, "error": "invalid_auth"}.
  `fail(method, error, times=1)` makes the next calls fail with that Slack error code
  (or "http_500" for an HTTP 500, "http_429" for a rate limit).
Socket Mode (GET /link?ticket=N): sends hello, then whatever the test pushes; acks are recorded.
  `disconnect()` sends Slack's {"type": "disconnect"} so the client must reconnect.
Nothing here talks to the real Slack.
"""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from aiohttp import WSMsgType, web


@dataclass
class FakeSlack:
    bot_token: str = "xoxb-fake-bot-token-0000000000"
    app_token: str = "xapp-fake-app-token-0000000000"
    bot_user_id: str = "UBOT"
    bot_id: str = "BBOT"
    team_id: str = "T1"
    team_name: str = "acme"
    users: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {
            "U123": {"name": "maya", "profile": {"display_name": "Maya"}},
            "U999": {"name": "stranger", "profile": {"display_name": "Stranger"}},
            "UOWN": {"name": "owner", "profile": {"display_name": "Owner"}},
        }
    )
    channels: dict[str, str] = field(default_factory=lambda: {"C1": "eng", "C2": "random"})
    posts: list[dict[str, Any]] = field(default_factory=list)  # chat.postMessage / postEphemeral
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    acks: list[str] = field(default_factory=list)
    connections_opened: int = 0

    def __post_init__(self) -> None:
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self.port = 0
        self._ws: web.WebSocketResponse | None = None
        self._connected = asyncio.Event()
        self._changed = asyncio.Condition()
        self._failures: dict[str, list[str]] = {}
        self._ids = itertools.count(1)
        self._ts = itertools.count(1)
        self._sockets: list[web.WebSocketResponse] = []

    # ------------------------------------------------------------------ lifecycle

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def api_url(self) -> str:
        return f"{self.base}/api"

    async def start(self) -> FakeSlack:
        app = web.Application()
        app.router.add_post("/api/{method}", self._api)
        app.router.add_get("/link", self._socket)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await self._site.start()
        server = self._site._server
        assert server is not None
        self.port = server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        return self

    async def stop(self) -> None:
        for ws in list(self._sockets):
            await ws.close()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def __aenter__(self) -> FakeSlack:
        return await self.start()

    async def __aexit__(self, *exc: Any) -> None:
        await self.stop()

    # ------------------------------------------------------------------ test controls

    def fail(self, method: str, error: str, times: int = 1) -> None:
        self._failures.setdefault(method, []).extend([error] * times)

    async def _notify(self) -> None:
        async with self._changed:
            self._changed.notify_all()

    async def _wait_for(self, pred: Callable[[], Any], timeout: float) -> Any:
        async def loop() -> Any:
            async with self._changed:
                while True:
                    v = pred()
                    if v:
                        return v
                    await self._changed.wait()

        return await asyncio.wait_for(loop(), timeout)

    async def wait_connected(self, timeout: float = 5.0) -> None:
        await asyncio.wait_for(self._connected.wait(), timeout)

    async def wait_ack(self, envelope_id: str, timeout: float = 5.0) -> None:
        await self._wait_for(lambda: envelope_id in self.acks, timeout)

    async def wait_post(
        self, pred: Callable[[dict[str, Any]], bool] | None = None, timeout: float = 5.0
    ) -> dict[str, Any]:
        def find() -> dict[str, Any] | None:
            for p in self.posts:
                if pred is None or pred(p):
                    return p
            return None

        return await self._wait_for(find, timeout)

    async def wait_posts(self, n: int, timeout: float = 5.0) -> list[dict[str, Any]]:
        await self._wait_for(lambda: len(self.posts) >= n, timeout)
        return list(self.posts)

    def next_ts(self) -> str:
        return f"1700000000.{next(self._ts):06d}"

    async def push(self, payload: dict[str, Any], *, type: str = "events_api") -> str:
        """Send one Socket Mode envelope to the connected client; returns its envelope_id."""
        await self.wait_connected()
        ws = self._ws
        assert ws is not None
        eid = f"env-{next(self._ids)}"
        await ws.send_json(
            {
                "envelope_id": eid,
                "type": type,
                "payload": payload,
                "accepts_response_payload": False,
            }
        )
        return eid

    async def push_event(self, event: dict[str, Any]) -> str:
        return await self.push(
            {
                "team_id": self.team_id,
                "event": event,
                "type": "event_callback",
                "event_id": f"Ev{next(self._ids)}",
            }
        )

    async def mention(
        self,
        user: str,
        text: str,
        *,
        channel: str = "C1",
        ts: str | None = None,
        thread_ts: str | None = None,
    ) -> str:
        """An app_mention: "<@UBOT> text" in a channel (thread_ts: inside a thread)."""
        ev: dict[str, Any] = {
            "type": "app_mention",
            "user": user,
            "text": f"<@{self.bot_user_id}> {text}",
            "ts": ts or self.next_ts(),
            "channel": channel,
            "team": self.team_id,
        }
        if thread_ts:
            ev["thread_ts"] = thread_ts
        return await self.push_event(ev)

    async def dm(self, user: str, text: str, *, channel: str = "D1", ts: str | None = None) -> str:
        return await self.push_event(
            {
                "type": "message",
                "channel_type": "im",
                "user": user,
                "text": text,
                "ts": ts or self.next_ts(),
                "channel": channel,
            }
        )

    async def thread_reply(
        self, user: str, text: str, *, channel: str, thread_ts: str, ts: str | None = None
    ) -> str:
        return await self.push_event(
            {
                "type": "message",
                "channel_type": "channel",
                "user": user,
                "text": text,
                "ts": ts or self.next_ts(),
                "thread_ts": thread_ts,
                "channel": channel,
            }
        )

    async def disconnect(self, reason: str = "refresh_requested") -> None:
        """Slack's "about to close this socket" message; the client must open a new one
        ("link_disabled": Socket Mode was turned off for the app)."""
        ws = self._ws
        assert ws is not None
        self._connected.clear()
        await ws.send_json({"type": "disconnect", "reason": reason})

    async def drop(self) -> None:
        """Close the socket without warning (network loss)."""
        ws = self._ws
        self._connected.clear()
        if ws is not None:
            await ws.close()

    # ------------------------------------------------------------------ HTTP

    async def _body(self, request: web.Request) -> dict[str, Any]:
        if request.content_type == "application/json":
            try:
                data = await request.json()
            except ValueError:
                return {}
            return data if isinstance(data, dict) else {}
        form = await request.post()
        return {k: str(v) for k, v in form.items()}

    async def _api(self, request: web.Request) -> web.Response:
        method = request.match_info["method"]
        body = await self._body(request)
        self.calls.append((method, body))
        token = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        queued = self._failures.get(method)
        if queued:
            err = queued.pop(0)
            if err == "http_500":
                return web.Response(status=500, text="oops")
            if err == "http_429":
                return web.Response(status=429, headers={"Retry-After": "1"})
            return web.json_response({"ok": False, "error": err})
        want = self.app_token if method == "apps.connections.open" else self.bot_token
        if token != want:
            return web.json_response({"ok": False, "error": "invalid_auth"})
        handler = getattr(self, "_m_" + method.replace(".", "_"), None)
        if handler is None:
            return web.json_response({"ok": False, "error": "unknown_method"})
        res = await handler(body)
        await self._notify()
        return web.json_response(res)

    async def _m_auth_test(self, body: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "url": "https://acme.slack.com/",
            "team": self.team_name,
            "user": "scout",
            "team_id": self.team_id,
            "user_id": self.bot_user_id,
            "bot_id": self.bot_id,
        }

    async def _m_apps_connections_open(self, body: dict[str, Any]) -> dict[str, Any]:
        self.connections_opened += 1
        return {"ok": True, "url": f"ws://127.0.0.1:{self.port}/link?ticket={next(self._ids)}"}

    async def _m_chat_postMessage(self, body: dict[str, Any]) -> dict[str, Any]:
        channel = str(body.get("channel") or "")
        if channel not in self.channels and not channel.startswith("D"):
            return {"ok": False, "error": "channel_not_found"}
        ts = self.next_ts()
        self.posts.append(
            {
                "method": "chat.postMessage",
                "channel": channel,
                "text": body.get("text"),
                "thread_ts": body.get("thread_ts"),
                "ts": ts,
            }
        )
        return {"ok": True, "channel": channel, "ts": ts}

    async def _m_chat_postEphemeral(self, body: dict[str, Any]) -> dict[str, Any]:
        channel = str(body.get("channel") or "")
        if channel.startswith("D"):
            return {"ok": False, "error": "user_not_in_channel"}
        self.posts.append(
            {
                "method": "chat.postEphemeral",
                "channel": channel,
                "user": body.get("user"),
                "text": body.get("text"),
                "thread_ts": body.get("thread_ts"),
            }
        )
        return {"ok": True, "message_ts": self.next_ts()}

    async def _m_users_info(self, body: dict[str, Any]) -> dict[str, Any]:
        uid = str(body.get("user") or "")
        u = self.users.get(uid)
        if u is None:
            return {"ok": False, "error": "user_not_found"}
        return {"ok": True, "user": {"id": uid, **u}}

    async def _m_conversations_info(self, body: dict[str, Any]) -> dict[str, Any]:
        cid = str(body.get("channel") or "")
        name = self.channels.get(cid)
        if name is None:
            return {"ok": False, "error": "channel_not_found"}
        return {"ok": True, "channel": {"id": cid, "name": name}}

    # ------------------------------------------------------------------ Socket Mode

    async def _socket(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self._sockets.append(ws)
        self._ws = ws
        await ws.send_json({"type": "hello", "num_connections": 1, "debug_info": {}})
        self._connected.set()
        await self._notify()
        try:
            async for m in ws:
                if m.type == WSMsgType.TEXT:
                    try:
                        data = json.loads(m.data)
                    except ValueError:
                        continue
                    if isinstance(data, dict) and data.get("envelope_id"):
                        self.acks.append(str(data["envelope_id"]))
                        await self._notify()
        finally:
            if self._ws is ws:
                self._ws = None
                self._connected.clear()
            self._sockets.remove(ws)
        return ws
