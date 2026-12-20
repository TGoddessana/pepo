"""A fake Telegram Bot API on 127.0.0.1 (random port) for tests and e2e runs.

    fake = FakeTelegramServer()
    base = await fake.start()                     # "http://127.0.0.1:<port>"
    monkeypatch.setenv("PEPO_TELEGRAM_API_URL", base)
    fake.register_bot(TOKEN, id=100001001, username="scout_bot", first_name="Scout")
    fake.dm(TOKEN, user_id=500001, text="hello")  # inject an inbound message
    sent = await fake.wait_for_sent(TOKEN, 1)     # what the bot posted (sendMessage bodies)
    fake.inject_error(TOKEN, "getUpdates", status=429, retry_after=1)
    await fake.stop()

Modeled on tmp/orca/src/main/telegram/__tests__/fake-telegram-server.ts: getMe, getUpdates
long-poll (offset drops older updates, waits up to min(timeout, 2s)), sendMessage recorded and
answered with a new message id, queued faults per method, 409 while a webhook is set, 401 for an
unknown token. Any other method answers {"ok": true, "result": true} and is recorded.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any

from aiohttp import web

LONG_POLL_CAP_S = 2.0


@dataclass
class Fault:
    status: int
    error_code: int
    description: str
    retry_after: float | None = None
    migrate_to_chat_id: int | None = None


@dataclass
class Call:
    token: str
    method: str
    body: dict[str, Any]
    result: Any = None  # what the fake answered (None for a fault)


@dataclass
class _Bot:
    info: dict[str, Any]
    queue: list[dict[str, Any]] = field(default_factory=list)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    faults: dict[str, list[Fault]] = field(default_factory=dict)
    webhook_url: str = ""


class FakeTelegramServer:
    def __init__(self) -> None:
        self._bots: dict[str, _Bot] = {}
        self.calls: list[Call] = []
        self._next_message_id = 1000
        self._next_update_id = 100
        self._runner: web.AppRunner | None = None
        self.base_url = ""
        self._changed = asyncio.Condition()

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> str:
        app = web.Application()
        app.router.add_route("*", "/bot{token}/{method}", self._handle)
        # No access log: request paths hold the bot token.
        self._runner = web.AppRunner(app, handle_signals=False, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.base_url = f"http://127.0.0.1:{port}"
        return self.base_url

    async def stop(self) -> None:
        for bot in self._bots.values():
            bot.wake.set()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def __aenter__(self) -> FakeTelegramServer:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()

    # ------------------------------------------------------------------ setup

    def register_bot(
        self,
        token: str,
        *,
        id: int,
        username: str,
        first_name: str = "Bot",
        **extra: Any,
    ) -> None:
        self._bots[token] = _Bot(
            info={"id": id, "is_bot": True, "first_name": first_name, "username": username, **extra}
        )

    def set_webhook(self, token: str, url: str) -> None:
        self._bot(token).webhook_url = url

    def inject_error(
        self,
        token: str,
        method: str,
        *,
        status: int,
        error_code: int | None = None,
        description: str = "Error",
        retry_after: float | None = None,
        migrate_to_chat_id: int | None = None,
    ) -> None:
        """Queue one failure for the next call of `method` (several queue in order)."""
        self._bot(token).faults.setdefault(method, []).append(
            Fault(
                status=status,
                error_code=error_code if error_code is not None else status,
                description=description,
                retry_after=retry_after,
                migrate_to_chat_id=migrate_to_chat_id,
            )
        )

    # ------------------------------------------------------------------ inbound

    def push_update(self, token: str, update: dict[str, Any]) -> int:
        """Queue a raw update (update_id assigned when missing). Returns the update_id."""
        bot = self._bot(token)
        uid = update.get("update_id")
        if not isinstance(uid, int):
            uid = self._next_update_id
            self._next_update_id += 1
        else:
            self._next_update_id = max(self._next_update_id, uid + 1)
        bot.queue.append({**update, "update_id": uid})
        bot.wake.set()
        return uid

    def new_message_id(self) -> int:
        self._next_message_id += 1
        return self._next_message_id

    def message(
        self,
        token: str,
        *,
        chat: dict[str, Any],
        user_id: int,
        text: str,
        first_name: str = "Maya",
        last_name: str | None = None,
        username: str | None = None,
        message_id: int | None = None,
        date: int | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """Queue a message update; returns the message (with its message_id)."""
        frm: dict[str, Any] = {"id": user_id, "is_bot": False, "first_name": first_name}
        if last_name:
            frm["last_name"] = last_name
        if username:
            frm["username"] = username
        msg = {
            "message_id": message_id if message_id is not None else self.new_message_id(),
            "from": frm,
            "chat": chat,
            "date": date if date is not None else int(time.time()),
            "text": text,
            **extra,
        }
        self.push_update(token, {"message": msg})
        return msg

    def dm(self, token: str, *, user_id: int, text: str, **kw: Any) -> dict[str, Any]:
        return self.message(
            token, chat={"id": user_id, "type": "private"}, user_id=user_id, text=text, **kw
        )

    def group_message(
        self,
        token: str,
        *,
        chat_id: int,
        user_id: int,
        text: str,
        title: str = "Ops",
        forum: bool = False,
        **kw: Any,
    ) -> dict[str, Any]:
        chat: dict[str, Any] = {"id": chat_id, "type": "supergroup", "title": title}
        if forum:
            chat["is_forum"] = True
        return self.message(token, chat=chat, user_id=user_id, text=text, **kw)

    def mention(
        self, token: str, *, chat_id: int, user_id: int, text: str, **kw: Any
    ) -> dict[str, Any]:
        """A group message that @mentions the bot (`text` follows the mention)."""
        username = self._bot(token).info["username"]
        full = f"@{username} {text}"
        return self.group_message(
            token,
            chat_id=chat_id,
            user_id=user_id,
            text=full,
            entities=[{"type": "mention", "offset": 0, "length": len(username) + 1}],
            **kw,
        )

    # ------------------------------------------------------------------ outbound

    def calls_of(self, method: str, token: str | None = None) -> list[Call]:
        return [c for c in self.calls if c.method == method and (token is None or c.token == token)]

    def sent(self, token: str | None = None) -> list[dict[str, Any]]:
        """sendMessage request bodies the fake accepted, oldest first."""
        return [c.body for c in self.calls_of("sendMessage", token) if c.result is not None]

    def sent_messages(self, token: str | None = None) -> list[dict[str, Any]]:
        """The Message objects the fake answered those sendMessage calls with."""
        return [c.result for c in self.calls_of("sendMessage", token) if c.result is not None]

    def sent_texts(self, token: str | None = None) -> list[str]:
        return [str(b.get("text", "")) for b in self.sent(token)]

    async def wait_for_sent(
        self, token: str | None, count: int, timeout: float = 5.0
    ) -> list[dict[str, Any]]:
        return await self.wait_for(lambda: len(self.sent(token)) >= count, timeout) or self.sent(
            token
        )

    async def wait_for(self, predicate: Any, timeout: float = 5.0) -> Any:
        async def _wait() -> Any:
            async with self._changed:
                while not predicate():
                    await self._changed.wait()
            return predicate()

        try:
            return await asyncio.wait_for(_wait(), timeout)
        except TimeoutError:
            raise AssertionError("fake Telegram: condition not met in time") from None

    async def _notify(self) -> None:
        async with self._changed:
            self._changed.notify_all()

    # ------------------------------------------------------------------ server

    def _bot(self, token: str) -> _Bot:
        if token not in self._bots:
            raise KeyError("unknown bot token in FakeTelegramServer")
        return self._bots[token]

    async def _handle(self, req: web.Request) -> web.Response:
        token, method = req.match_info["token"], req.match_info["method"]
        bot = self._bots.get(token)
        if bot is None:
            return _json(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
        try:
            raw = await req.read()
            body = json.loads(raw) if raw else {}
            if not isinstance(body, dict):
                body = {}
        except ValueError:
            body = {}
        call = Call(token=token, method=method, body=body)
        self.calls.append(call)
        try:
            faults = bot.faults.get(method)
            if faults:
                f = faults.pop(0)
                params: dict[str, Any] = {}
                if f.retry_after is not None:
                    params["retry_after"] = f.retry_after
                if f.migrate_to_chat_id is not None:
                    params["migrate_to_chat_id"] = f.migrate_to_chat_id
                payload: dict[str, Any] = {
                    "ok": False,
                    "error_code": f.error_code,
                    "description": f.description,
                }
                if params:
                    payload["parameters"] = params
                return _json(f.status, payload)
            return await self._dispatch(bot, method, body, call)
        finally:
            await self._notify()

    async def _dispatch(
        self, bot: _Bot, method: str, body: dict[str, Any], call: Call
    ) -> web.Response:
        if method == "getMe":
            call.result = bot.info
            return _ok(bot.info)
        if method == "deleteWebhook":
            bot.webhook_url = ""
            return _ok(True)
        if method == "getUpdates":
            return await self._get_updates(bot, body)
        if method == "sendMessage":
            chat_id = body.get("chat_id")
            cid = (
                int(chat_id)
                if isinstance(chat_id, int | str) and str(chat_id).lstrip("-").isdigit()
                else 0
            )
            msg: dict[str, Any] = {
                "message_id": self.new_message_id(),
                "chat": {"id": cid, "type": "supergroup" if cid < 0 else "private"},
                "from": bot.info,
                "date": int(time.time()),
            }
            if isinstance(body.get("text"), str):
                msg["text"] = body["text"]
            if isinstance(body.get("message_thread_id"), int):
                msg["message_thread_id"] = body["message_thread_id"]
            call.result = msg
            return _ok(msg)
        call.result = True
        return _ok(True)

    async def _get_updates(self, bot: _Bot, body: dict[str, Any]) -> web.Response:
        if bot.webhook_url:
            return _json(
                409,
                {
                    "ok": False,
                    "error_code": 409,
                    "description": "Conflict: can't use getUpdates method while webhook is active",
                },
            )
        offset = body.get("offset")
        if isinstance(offset, int) and offset > 0:
            bot.queue = [u for u in bot.queue if u["update_id"] >= offset]
        timeout = body.get("timeout")
        wait_s = (
            min(LONG_POLL_CAP_S, max(0.0, float(timeout)))
            if isinstance(timeout, int | float)
            else 0.0
        )
        if not bot.queue and wait_s > 0:
            bot.wake.clear()
            try:
                await asyncio.wait_for(bot.wake.wait(), wait_s)
            except TimeoutError:
                pass
        return _ok(bot.queue[:100])


def _ok(result: Any) -> web.Response:
    return _json(200, {"ok": True, "result": result})


def _json(status: int, payload: dict[str, Any]) -> web.Response:
    return web.json_response(payload, status=status)
