"""service('connectors'): contracts.connectors.ConnectorHub.

Runs every enabled connector of every bot, and is the seam between them and the bots, ported from
orca's external conversations (tmp/orca/src/main/external-conversations/):
- a thread keeps one bot chat; a DM goes to the bot's Home Chat
  (external-conversation-bots.ts:29-53 botChatFor: "a thread keeps the chat it started, and a
  direct message goes to the bot's current Chat, which answers whoever wrote to it last");
- a paused or deleted bot takes nothing (external-conversation-bots.ts:43-46 refusal:
  bot_not_found / bot_paused);
- who may ask is checked here, not in a cloud (contracts.connectors; docs/04 section 7):
  the owner's own account (settings.owner_id), else AccessService.check (lane N), else the bot's
  members (BotService.can_ask, the rule of tmp/orca/cloud/packages/connector-contract/src/
  bot-askers.ts:14-26);
- the prompt names the asker and the place and fences their text (prompt.py);
- when the turn ends its last assistant text goes back to the place through the outbox
  (tmp/orca/src/main/connector-cloud/connector-turn-events.ts:115, turn ends wait on disk until
  accepted), and `pepo bot reply` during the turn posts there too.

Turn origins. BotService.wake may hold a message in the bot's own queue, and ChatService runs
queued sends in order, so the hub ties a message to its turn by watching chat.event: each
user_message of a watched chat is matched (text and author) against the messages the hub woke
the bot with, and each turn_started takes the oldest matched message's origin. on_turn_end is
handled synchronously, before ChatService starts the next turn, so it reads the right origin and
the right last_turn_text.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
import os
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

from pepo.bots import activity as bot_activity
from pepo.contracts import rpc
from pepo.contracts.connectors import (
    ACCESS_NOTICE,
    API_BASE_DEFAULT,
    API_BASE_ENV,
    KIND_LABEL,
    PAUSED_NOTICE,
    SECRET_KEYS,
    ConnectorConfig,
    ConnectorEvent,
    ConnectorPostError,
    ConnectorState,
    ConnectorStatus,
    IncomingMessage,
    MessageSource,
    OutboxEntry,
    OutboxOrigin,
    Person,
    Place,
    PostedData,
    redact,
)
from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import DaemonContext

from . import prompt as prompts
from .outbox import Outbox, new_entry_id, retry_delay_ms, too_old
from .store import ConnectorStore
from .tokens import TokenStoreError, UnavailableTokenStore, make_token_store

log = logging.getLogger("pepo.connectors")

STARTED, QUEUED, REFUSED, IGNORED = "started", "queued", "refused", "ignored"
IDLE_WAKE_S = 60.0  # the sender looks at the outbox at least this often
REFUSAL_NOTICE_EVERY_MS = 60 * 60_000  # without lane N: one access notice per person per hour
FAILED_TURN_TEXT = (
    "Sorry, I ran into a problem and could not finish this. My owner can see what happened."
)


@dataclass
class TurnOrigin:
    """Where the message that opened a turn came from (orca's BotActingTurn.wokenAt,
    tmp/orca/src/main/bots/bot-request-asker.ts:23-34)."""

    connector_id: str
    place: Place
    message_id: str
    bot_chat_id: str
    person: Person | None = None
    owner: bool = False


@dataclass
class _ChatRef:
    id: str
    chat_session_id: str


def load_kind(kind: str) -> ModuleType | None:
    """pepo.connectors.<kind> when it exists (exposes make(ctx)); None when that lane has not
    landed yet. An ImportError inside an existing package propagates (a bug, not absence)."""
    modname = f"pepo.connectors.{kind}"
    try:
        mod = importlib.import_module(modname)
    except ModuleNotFoundError as e:
        if e.name == modname:
            return None
        raise
    return mod if hasattr(mod, "make") else None


class HubContext:
    """contracts.connectors.ConnectorContext for one running connector. Closed when the hub
    stops or restarts it, after which its calls do nothing (a late callback of an old instance
    must not change the new one's status)."""

    def __init__(self, hub: ConnectorHub, connector_id: str):
        self.hub = hub
        self.connector_id = connector_id
        self.closed = False

    @property
    def config(self) -> ConnectorConfig:
        return self.hub.get(self.connector_id)

    @property
    def tokens(self) -> Any:
        return self.hub.tokens

    @property
    def bot_name(self) -> str | None:
        """The bot's current name (contracts v2.4), for `bot:<handle>` labels, `@<handle>`
        mentions and "asked by X via <Bot>" lines."""
        bots = self.hub._bots()
        if bots is None:
            return None
        try:
            return bots.get_bot(self.config.bot_id).name
        except Exception:
            return None

    def api_base(self) -> str:
        kind = self.config.kind
        env = API_BASE_ENV.get(kind)
        return ((os.environ.get(env) if env else None) or API_BASE_DEFAULT.get(kind, "")).rstrip(
            "/"
        )

    async def deliver(self, msg: IncomingMessage) -> str:
        if self.closed:
            return IGNORED
        return await self.hub.deliver(msg)

    def emit(self, ev: ConnectorEvent) -> None:
        if not self.closed:
            self.hub.emit(ev)

    def owns_thread(self, place: Place) -> bool:
        return self.hub.owns_thread(place)

    def set_status(self, state: ConnectorState, detail: str | None = None) -> None:
        if not self.closed:
            self.hub.set_status(self.connector_id, state, detail)

    def update_settings(self, **learned: Any) -> None:
        if not self.closed:
            self.hub.update_settings(self.connector_id, learned)

    def seen(self, key: str) -> bool:
        return self.hub.db.seen(self.connector_id, key)

    def mark_seen(self, key: str) -> None:
        self.hub.db.mark_seen(self.connector_id, key)

    def cursor(self, name: str) -> str | None:
        return self.hub.db.cursor(self.connector_id, name)

    def set_cursor(self, name: str, value: str) -> None:
        self.hub.db.set_cursor(self.connector_id, name, value)


class ConnectorHub:
    def __init__(
        self,
        daemon: DaemonContext,
        *,
        tokens: Any = None,
        loader: Any = None,
    ):
        self.daemon = daemon
        self.db = ConnectorStore(daemon.store)
        if tokens is None:
            try:
                tokens = make_token_store(daemon.paths)
            except TokenStoreError as e:
                log.error("token store: %s", e)
                tokens = UnavailableTokenStore(str(e))
        self.tokens = tokens
        self.outbox = Outbox(daemon.paths.outbox)
        self.loader = loader or load_kind
        self._running: dict[str, Any] = {}
        self._ctx: dict[str, HubContext] = {}
        self._status: dict[str, ConnectorStatus] = {}
        self._has_tokens: dict[str, bool] = {}
        # turn origins (see module doc), all keyed by chat session id
        self._awaiting: dict[str, list[tuple[str, str | None, TurnOrigin]]] = {}
        self._sent: dict[str, deque[TurnOrigin | None]] = {}
        self._current: dict[str, TurnOrigin] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._flush_lock = asyncio.Lock()
        self._kick = asyncio.Event()
        self._sender: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self._refusal_noticed: dict[tuple[str, str], int] = {}
        self._hooked_chat: Any = None
        self._listening = False
        self._closing = False
        self._last_created = 0

    # ------------------------------------------------------------------ lifecycle

    async def start(self, *, sender: bool = True) -> None:
        pruned = self.db.prune_seen()
        if pruned:
            log.info("pruned %d old seen keys", pruned)
        self.hook_chat()
        if not self._listening:
            self.daemon.add_listener(["chat.event"], self._on_chat_event)
            self.daemon.add_listener(["bot.changed"], self._on_bot_changed)
            self._listening = True
        for cfg in self.db.list():
            await self._start_one(cfg)
        if sender and self._sender is None:
            self._sender = asyncio.get_running_loop().create_task(self._send_loop())

    async def stop(self) -> None:
        self._closing = True
        if self._sender is not None:
            self._sender.cancel()
            with contextlib.suppress(BaseException):
                await self._sender
            self._sender = None
        for cid in list(self._running):
            await self._stop_one(cid)
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(BaseException):
                await task

    def hook_chat(self) -> None:
        if not self.daemon.has_service("chat"):
            return
        svc = self.daemon.service("chat")
        if self._hooked_chat is not svc:
            svc.on_turn_end(self._on_turn_end)
            self._hooked_chat = svc

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("connector task failed: %s", redact(repr(task.exception())))

    # ------------------------------------------------------------------ connectors

    def get(self, connector_id: str) -> ConnectorConfig:
        cfg = self.db.get(connector_id)
        if cfg is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"no connector {connector_id}")
        return cfg

    def list(self, bot_id: str | None = None) -> list[ConnectorConfig]:
        return self.db.list(bot_id)

    def statuses(self) -> list[ConnectorStatus]:
        return list(self._status.values())

    def status_of(self, connector_id: str) -> ConnectorStatus | None:
        return self._status.get(connector_id)

    def running(self, connector_id: str) -> Any | None:
        return self._running.get(connector_id)

    def missing_tokens(self, cfg: ConnectorConfig) -> list[str]:
        return [k for k in SECRET_KEYS.get(cfg.kind, ()) if not self.tokens.has(cfg.id, k)]

    async def _start_one(self, cfg: ConnectorConfig) -> None:
        if cfg.id in self._running:
            await self._stop_one(cfg.id)
        try:
            missing = self.missing_tokens(cfg)
        except TokenStoreError as e:
            self._has_tokens[cfg.id] = False
            self.set_status(cfg.id, "error", redact(str(e)), cfg=cfg)
            return
        self._has_tokens[cfg.id] = not missing
        if not cfg.enabled:
            self.set_status(cfg.id, "off", "disabled", cfg=cfg)
            return
        mod = self.loader(cfg.kind)
        if mod is None:
            self.set_status(cfg.id, "off", f"{KIND_LABEL[cfg.kind]} is not available yet", cfg=cfg)
            return
        if missing:
            self.set_status(cfg.id, "needs_token", "missing: " + ", ".join(missing), cfg=cfg)
            return
        ctx = HubContext(self, cfg.id)
        self._ctx[cfg.id] = ctx
        try:
            conn = mod.make(ctx)
            self._running[cfg.id] = conn
            self.set_status(cfg.id, "connecting", None, cfg=cfg)
            await conn.start()
        except Exception as e:
            log.warning("connector %s failed to start: %s", cfg.id, redact(str(e)))
            self.set_status(cfg.id, "error", redact(str(e)) or type(e).__name__, cfg=cfg)

    async def _stop_one(self, connector_id: str) -> None:
        ctx = self._ctx.pop(connector_id, None)
        if ctx is not None:
            ctx.closed = True
        conn = self._running.pop(connector_id, None)
        if conn is not None:
            try:
                await conn.stop()
            except Exception as e:
                log.warning("connector %s did not stop cleanly: %s", connector_id, redact(str(e)))

    def _on_bot_changed(self, topic: str, payload: Any) -> None:
        """bot.delete removes the bot's connectors rows by cascade (sql/004_p3.sql); stop what
        still runs for them and delete their tokens, as connectors.remove would."""
        if self._closing or not isinstance(payload, dict) or not payload.get("removed"):
            return
        bot_id = (payload.get("bot") or {}).get("id")
        if bot_id:
            self._spawn(self._forget_bot(str(bot_id)))

    async def _forget_bot(self, bot_id: str) -> None:
        gone = [
            cid
            for cid, st in list(self._status.items())
            if st.bot_id == bot_id and self.db.get(cid) is None
        ]
        for cid in gone:
            await self._stop_one(cid)
            try:
                self.tokens.delete(cid)
            except TokenStoreError as e:
                log.warning("connector %s: tokens not deleted: %s", cid, redact(str(e)))
            self._status.pop(cid, None)
            self._has_tokens.pop(cid, None)

    async def restart(self, connector_id: str) -> ConnectorStatus | None:
        await self._stop_one(connector_id)
        cfg = self.db.get(connector_id)
        if cfg is None:
            return None
        await self._start_one(cfg)
        return self._status.get(connector_id)

    async def add(
        self, *, bot_id: str, kind: str, label: str | None, settings: dict[str, Any]
    ) -> ConnectorConfig:
        if kind in KIND_LABEL and self.loader(kind) is None:
            # a kind with no package in this build (Discord, ROADMAP): refuse rather than keep a
            # connector that can only sit "off" (hands-on check 2026-12-12)
            raise RpcError(
                ErrorCode.REFUSED,
                f"{KIND_LABEL[kind]} is not available yet",
                {"code": "kind_unavailable"},
            )
        cfg = self.db.insert(bot_id=bot_id, kind=kind, label=label, settings=settings)
        self._publish_changed(cfg)
        await self._start_one(cfg)
        return cfg

    async def update(
        self,
        connector_id: str,
        *,
        label: str | None = None,
        settings: dict[str, Any] | None = None,
        enabled: bool | None = None,
    ) -> ConnectorConfig:
        self.get(connector_id)
        cfg = self.db.update(connector_id, label=label, settings=settings, enabled=enabled)
        assert cfg is not None
        self._publish_changed(cfg)
        await self.restart(connector_id)
        return cfg

    async def remove(self, connector_id: str) -> None:
        cfg = self.get(connector_id)
        await self._stop_one(connector_id)
        try:
            self.tokens.delete(connector_id)
        except TokenStoreError as e:
            log.warning("connector %s: tokens not deleted: %s", connector_id, redact(str(e)))
        self.db.delete(connector_id)
        self._status.pop(connector_id, None)
        self._has_tokens.pop(connector_id, None)
        self.daemon.publish(
            "connector.changed", rpc.ConnectorChangedEvent(connector=cfg, removed=True)
        )

    async def set_token(self, connector_id: str, key: str, value: str) -> ConnectorStatus:
        cfg = self.get(connector_id)
        keys = SECRET_KEYS.get(cfg.kind, ())
        if key not in keys:
            allowed = ", ".join(keys) or "none"
            raise RpcError(
                ErrorCode.INVALID_PARAMS,
                f"{KIND_LABEL[cfg.kind]} takes these token names: {allowed}",
                {"key": key},
            )
        if not value or not value.strip():
            raise RpcError(ErrorCode.INVALID_PARAMS, "empty token")
        try:
            self.tokens.set(connector_id, key, value.strip())
        except TokenStoreError as e:
            raise RpcError(ErrorCode.INTERNAL, redact(str(e))) from None
        st = await self.restart(connector_id)
        assert st is not None
        return st

    async def test(self, connector_id: str) -> ConnectorStatus:
        cfg = self.get(connector_id)
        conn = self._running.get(connector_id)
        if conn is None:
            st = self._status.get(connector_id)
            if st is None:
                st = self._make_status(cfg, "off", None)
            return st
        try:
            return await conn.check()
        except Exception as e:
            return self._make_status(cfg, "error", redact(str(e)) or type(e).__name__)

    def update_settings(self, connector_id: str, learned: dict[str, Any]) -> None:
        cfg = self.db.get(connector_id)
        if cfg is None:
            return
        changed = {k: v for k, v in learned.items() if cfg.settings.get(k) != v}
        if not changed:
            return
        new = self.db.update(connector_id, settings=changed)
        if new is not None:
            self._publish_changed(new)

    def _publish_changed(self, cfg: ConnectorConfig) -> None:
        self.daemon.publish("connector.changed", rpc.ConnectorChangedEvent(connector=cfg))

    # ------------------------------------------------------------------ status

    def _make_status(
        self, cfg: ConnectorConfig, state: ConnectorState, detail: str | None
    ) -> ConnectorStatus:
        prev = self._status.get(cfg.id)
        return ConnectorStatus(
            connector_id=cfg.id,
            bot_id=cfg.bot_id,
            kind=cfg.kind,
            state=state,
            detail=redact(detail) if detail else None,
            since=prev.since if prev is not None and prev.state == state else now_ms(),
            last_event_at=prev.last_event_at if prev is not None else None,
            has_tokens=self._has_tokens.get(cfg.id, False),
        )

    def set_status(
        self,
        connector_id: str,
        state: ConnectorState,
        detail: str | None = None,
        *,
        cfg: ConnectorConfig | None = None,
    ) -> None:
        cfg = cfg or self.db.get(connector_id)
        if cfg is None:
            return
        st = self._make_status(cfg, state, detail)
        prev = self._status.get(connector_id)
        self._status[connector_id] = st
        if prev is None or (prev.state, prev.detail, prev.has_tokens) != (
            st.state,
            st.detail,
            st.has_tokens,
        ):
            self.daemon.publish("connector.status", rpc.ConnectorStatusEvent(status=st))
        if state == "connected":
            self._kick.set()

    def _touch(self, connector_id: str) -> None:
        st = self._status.get(connector_id)
        if st is not None:
            self._status[connector_id] = st.model_copy(update={"last_event_at": now_ms()})

    # ------------------------------------------------------------------ the seam

    def _bots(self) -> Any | None:
        return self.daemon.service("bots") if self.daemon.has_service("bots") else None

    def _lock(self, key: str) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    def owns_thread(self, place: Place) -> bool:
        return self._open_thread(place) is not None

    def _open_thread(self, place: Place) -> _ChatRef | None:
        t = self.db.thread(place.key)
        if t is None:
            return None
        row = self.db.bot_chat(t.bot_chat_id)
        if row is None or row["closed_at"] is not None or row["bot_id"] != t.bot_id:
            return None
        return _ChatRef(t.bot_chat_id, row["chat_session_id"])

    @staticmethod
    def is_owner(cfg: ConnectorConfig, person: Person) -> bool:
        owner_id = cfg.settings.get("owner_id")
        if owner_id is None or person.kind != cfg.kind:
            return False
        if cfg.kind == "github":  # logins are case-insensitive
            return str(owner_id).lower() == person.id.lower()
        return str(owner_id) == person.id

    async def deliver(self, msg: IncomingMessage) -> str:
        cfg = self.db.get(msg.connector_id)
        if cfg is None or not cfg.enabled or cfg.bot_id != msg.bot_id:
            return IGNORED
        bots = self._bots()
        if bots is None:
            return IGNORED
        try:
            bot = bots.get_bot(cfg.bot_id)
        except RpcError:
            return IGNORED  # bot gone
        seen_key = f"msg:{msg.place.channel}:{msg.message_id}"
        if self.db.seen(cfg.id, seen_key):
            return IGNORED
        self.db.mark_seen(cfg.id, seen_key)
        self._touch(cfg.id)
        if not msg.place.is_dm and not msg.mentioned and self._open_thread(msg.place) is None:
            return IGNORED  # a reply in a thread the bot does not own
        owner = self.is_owner(cfg, msg.person)
        if (
            not owner
            and not msg.place.is_dm
            and not msg.mentioned
            and not self._may_ask(bot, msg.person)
        ):
            # Someone not in the bot's people writes in a thread the bot owns without calling
            # it: that is talk around the bot, not a request, so no notice and no access request.
            # orca: tmp/orca/src/main/telegram/telegram-router.ts:182-193
            return IGNORED
        if bot.paused:
            self._notice(cfg.id, msg, PAUSED_NOTICE)
            return REFUSED
        if not owner and not await self._allowed(cfg, bot, msg):
            return REFUSED
        lock_key = f"home:{bot.id}" if msg.place.is_dm else msg.place.key
        async with self._lock(lock_key):
            if msg.place.is_dm:
                bc = await bots.ensure_chat(bot.id)
                chat = _ChatRef(bc.id, bc.chat_session_id)
            else:
                chat = self._open_thread(msg.place)
                if chat is None:
                    bc = await bots.ensure_chat(
                        bot.id, kind="thread", title=prompts.place_label(msg.place)
                    )
                    self.db.put_thread(place=msg.place, bot_id=bot.id, bot_chat_id=bc.id)
                    chat = _ChatRef(bc.id, bc.chat_session_id)
                else:
                    self.db.touch_thread(msg.place.key)
        text = prompts.build_prompt(msg, owner=owner)
        author = prompts.author_label(msg, owner=owner)
        origin = TurnOrigin(
            connector_id=cfg.id,
            place=msg.place,
            message_id=msg.message_id,
            bot_chat_id=chat.id,
            person=msg.person,
            owner=owner,
        )
        entry = (text, author, origin)
        label = self._place_label(msg.place)
        display = {
            "display_text": msg.text.strip(),
            "source": MessageSource(
                kind=msg.place.kind,
                connector_id=cfg.id,
                place_label=label,
                url=msg.place.url,
                asker_name=prompts.asker_name(msg),
                asker=msg.person.asker,
                is_owner=owner,
                mentioned=msg.mentioned,
            ).model_dump(mode="json", exclude_none=True),
        }
        cs = chat.chat_session_id
        self._awaiting.setdefault(cs, []).append(entry)
        try:
            await bots.wake(bot.id, text, bot_chat_id=chat.id, author=author, display=display)
        except RpcError as e:
            self._forget_awaiting(cs, entry)
            if e.data and e.data.get("code") == "bot_paused":
                self._notice(cfg.id, msg, PAUSED_NOTICE)
                return REFUSED
            log.warning("connector %s: wake failed: %s", cfg.id, redact(e.message))
            return IGNORED
        except Exception:
            self._forget_awaiting(cs, entry)
            raise
        bot_activity.record(
            self.daemon,
            bot.id,
            "asked",
            connector_kind=msg.place.kind,
            place_label=label,
            url=msg.place.url,
            who=None if owner else prompts.asker_name(msg),
            is_owner=owner,
            quote=prompts.inline_untrusted(msg.text, 120) or None,
            bot_chat_id=chat.id,
        )
        return QUEUED if any(e is entry for e in self._awaiting.get(cs, ())) else STARTED

    @staticmethod
    def _place_label(place: Place) -> str:
        """What the screen calls the place: its label, "DM", or the channel."""
        return prompts.inline_untrusted(place.label or ("DM" if place.is_dm else place.channel), 80)

    def _forget_awaiting(self, cs: str, entry: Any) -> None:
        lst = self._awaiting.get(cs)
        if lst is None:
            return
        self._awaiting[cs] = [e for e in lst if e is not entry]
        if not self._awaiting[cs]:
            self._awaiting.pop(cs, None)

    def _may_ask(self, bot: Any, person: Any) -> bool:
        access = self.daemon.service("access") if self.daemon.has_service("access") else None
        if access is not None:
            return bool(access.check(bot.id, person))
        bots = self._bots()
        return bool(bots and bots.can_ask(bot.id, person.asker))

    async def _allowed(self, cfg: ConnectorConfig, bot: Any, msg: IncomingMessage) -> bool:
        access = self.daemon.service("access") if self.daemon.has_service("access") else None
        if access is not None:
            ok = bool(access.check(bot.id, msg.person))
        else:
            bots = self._bots()
            ok = bool(bots and bots.can_ask(bot.id, msg.person.asker))
        if ok:
            return True
        first = True
        if access is not None:
            try:
                req = await access.request(
                    bot_id=bot.id,
                    connector_id=cfg.id,
                    person=msg.person,
                    place=msg.place,
                    text=msg.text,
                )
                first = int(getattr(req, "count", 1) or 1) <= 1
            except Exception as e:
                log.warning("access request failed: %s", redact(str(e)))
        else:
            key = (bot.id, msg.person.asker)
            last = self._refusal_noticed.get(key)
            now = now_ms()
            first = last is None or now - last > REFUSAL_NOTICE_EVERY_MS
            if first:
                self._refusal_noticed[key] = now
                self._record_refusal(bot, msg)
        if first:
            self._notice(cfg.id, msg, ACCESS_NOTICE)
        return False

    def _record_refusal(self, bot: Any, msg: IncomingMessage) -> None:
        """Without lane N's access service, the owner still hears about it (Activity inbox)."""
        if not self.daemon.has_service("attention"):
            return
        who = prompts.asker_name(msg)
        try:
            self.daemon.service("attention").record(
                kind="needs_you",  # ActivityEntry.kind takes needs_you / done / failed only
                subject=f"bot:{bot.id}",
                title=f"{who} ({msg.person.asker}) asked {bot.name} via "
                f"{KIND_LABEL[msg.place.kind]}",
                body=f"{msg.person.asker} is not in {bot.name}'s members, so the message was "
                "not taken. Add them to the bot's members if you trust them.",
            )
        except Exception:
            log.exception("recording an access refusal")

    def _notice(self, connector_id: str, msg: IncomingMessage, text: str) -> None:
        self.enqueue(
            connector_id,
            msg.place,
            text,
            origin="notice",
            reply_to=msg.message_id,
            person=msg.person,
        )

    def emit(self, ev: ConnectorEvent) -> None:
        self._touch(ev.connector_id)
        if not self.daemon.has_service("automations"):
            return
        try:
            self.daemon.service("automations").on_event(ev)
        except Exception:
            log.exception("automations.on_event failed for %s %s", ev.source, ev.event)

    # ------------------------------------------------------------------ turn origins

    def _on_chat_event(self, topic: str, payload: Any) -> None:
        ev = payload.get("event") if isinstance(payload, dict) else None
        if not isinstance(ev, dict):
            return
        cs = ev.get("chat_id")
        kind = ev.get("kind")
        data = ev.get("data") or {}
        if not cs:
            return
        if kind == "user_message":
            waiting = self._awaiting.get(cs)
            sent = self._sent.get(cs)
            if not waiting and not sent:
                return  # not a chat we woke: nothing to keep in line
            origin: TurnOrigin | None = None
            if waiting:
                for i, (text, author, o) in enumerate(waiting):
                    if text == data.get("text") and author == data.get("author"):
                        origin = o
                        del waiting[i]
                        break
                if not waiting:
                    self._awaiting.pop(cs, None)
            self._sent.setdefault(cs, deque()).append(origin)
        elif kind == "turn_started":
            sent = self._sent.get(cs)
            origin = sent.popleft() if sent else None
            if sent is not None and not sent:
                self._sent.pop(cs, None)
            if origin is not None:
                self._current[cs] = origin
            else:
                self._current.pop(cs, None)
        elif kind == "system" and data.get("dropped"):
            self._sent.pop(cs, None)  # interrupt() dropped the chat's queued sends

    def origin_of(self, chat_session_id: str) -> Place | None:
        o = self._current.get(chat_session_id)
        return o.place if o else None

    def _on_turn_end(self, chat_id: str, outcome: str) -> None:
        """Synchronous on purpose (module doc): ChatService starts its next turn right after."""
        origin = self._current.pop(chat_id, None)
        if origin is None:
            return
        try:
            text = self.daemon.service("chat").last_turn_text(chat_id)
        except Exception:
            log.exception("reading the last turn of %s", chat_id)
            return
        if not text and outcome == "failure":
            text = FAILED_TURN_TEXT
        if not text:
            return
        if self.db.get(origin.connector_id) is None:
            return
        self.enqueue(
            origin.connector_id,
            origin.place,
            text,
            origin="turn_end",
            reply_to=origin.message_id,
            bot_chat_id=origin.bot_chat_id,
        )

    async def reply_from_chat(self, bot_chat_id: str, text: str, files: list[str]) -> Place | None:
        row = self.db.bot_chat(bot_chat_id)
        if row is None:
            return None
        origin = self._current.get(row["chat_session_id"])
        reply_to: str | None = None
        if origin is not None:
            connector_id, place, reply_to = origin.connector_id, origin.place, origin.message_id
        else:
            t = self.db.thread_of_chat(bot_chat_id)
            if t is None:
                return None
            connector_id, place = t.connector_id, t.place
        if self.db.get(connector_id) is None:
            return None
        body = text.strip()
        if files:
            names = ", ".join(Path(f).name for f in files)
            body = (body + "\n" if body else "") + f"(files in pepo, not attached here: {names})"
        if not body:
            return None
        self.enqueue(
            connector_id,
            place,
            body,
            origin="bot_reply",
            reply_to=reply_to,
            bot_chat_id=bot_chat_id,
        )
        return place

    # ------------------------------------------------------------------ outbox

    async def post(
        self,
        connector_id: str,
        place: Place,
        text: str,
        *,
        origin: OutboxOrigin,
        reply_to: str | None = None,
        bot_chat_id: str | None = None,
        person: Person | None = None,
    ) -> OutboxEntry:
        return self.enqueue(
            connector_id,
            place,
            text,
            origin=origin,
            reply_to=reply_to,
            bot_chat_id=bot_chat_id,
            person=person,
        )

    def enqueue(
        self,
        connector_id: str,
        place: Place,
        text: str,
        *,
        origin: OutboxOrigin,
        reply_to: str | None = None,
        bot_chat_id: str | None = None,
        person: Person | None = None,
    ) -> OutboxEntry:
        """Write the entry to disk now, try it soon (the sender task). created_at is strictly
        increasing within this hub: entries are sent in created_at order, so two posts made in
        the same millisecond keep the order they were made in."""
        self._last_created = max(now_ms(), self._last_created + 1)
        entry = OutboxEntry(
            id=new_entry_id(),
            connector_id=connector_id,
            place=place,
            text=text,
            origin=origin,
            reply_to=reply_to,
            bot_chat_id=bot_chat_id,
            person=person,
            created_at=self._last_created,
        )
        self.outbox.write(entry)
        self._kick.set()
        return entry

    def outbox_entries(self) -> list[OutboxEntry]:
        return self.outbox.entries()

    async def flush(self, now: int | None = None) -> int:
        """One pass over the outbox: send what is due to connected connectors, in order per
        connector (a failed entry holds back the later ones of its connector). Returns the
        number sent."""
        async with self._flush_lock:
            now = now_ms() if now is None else now
            sent = 0
            held: set[str] = set()
            for e in self.outbox.entries():
                if too_old(e, now):
                    log.warning(
                        "outbox %s dropped: older than a day (%s, %d tries, last error: %s)",
                        e.id,
                        e.connector_id,
                        e.attempts,
                        e.last_error,
                    )
                    self.outbox.remove(e.id)
                    self._posted(
                        e, False, e.last_error or "waited more than a day to go out", tried=False
                    )
                    continue
                if self.db.get(e.connector_id) is None:
                    log.warning("outbox %s dropped: connector %s is gone", e.id, e.connector_id)
                    self.outbox.remove(e.id)
                    self._posted(e, False, "the connector was removed", tried=False)
                    continue
                if e.connector_id in held:
                    continue
                conn = self._running.get(e.connector_id)
                st = self._status.get(e.connector_id)
                if conn is None or st is None or st.state != "connected" or e.next_try_at > now:
                    held.add(e.connector_id)
                    continue
                try:
                    if e.origin == "notice" and e.person is not None:
                        await conn.notice(e.place, e.person, e.text)
                    else:
                        await conn.post(e.place, e.text, reply_to=e.reply_to)
                except ConnectorPostError as err:
                    if not err.retryable:
                        log.warning("outbox %s dropped: %s", e.id, redact(str(err)))
                        self.outbox.remove(e.id)
                        self._posted(e, False, str(err) or type(err).__name__)
                        continue
                    self._retry_later(e, err, now)
                    held.add(e.connector_id)
                except Exception as err:
                    self._retry_later(e, err, now)
                    held.add(e.connector_id)
                else:
                    self.outbox.remove(e.id)
                    self._posted(e, True)
                    sent += 1
            return sent

    def _posted(
        self, e: OutboxEntry, ok: bool, error: str | None = None, *, tried: bool = True
    ) -> None:
        """v2.6: tell the bot's chat (a "posted" event) and its activity that an answer went out,
        or finally did not. Notices and posts not tied to a bot chat record nothing. tried: this
        pass tried to post it (a drop without a try keeps the count it had)."""
        if e.origin == "notice" or not e.bot_chat_id:
            return
        try:
            row = self.db.bot_chat(e.bot_chat_id)
            if row is None:
                return
            data = PostedData(
                connector_id=e.connector_id,
                kind=e.place.kind,
                place_label=self._place_label(e.place),
                url=e.place.url,
                ok=ok,
                error=None if ok else (redact(error or "") or "unknown error")[:300],
                origin=e.origin,
                outbox_id=e.id,
                attempts=e.attempts + 1 if tried else e.attempts,
            )
            if self.daemon.has_service("chat"):
                self.daemon.service("chat").append_event(
                    row["chat_session_id"], "posted", data.model_dump(mode="json")
                )
            bot_activity.record(
                self.daemon,
                row["bot_id"],
                "posted" if ok else "post_failed",
                connector_kind=e.place.kind,
                place_label=data.place_label,
                url=e.place.url,
                title=None if ok else data.error,
                bot_chat_id=e.bot_chat_id,
            )
        except Exception:
            log.exception("recording that outbox %s was posted", e.id)

    def _retry_later(self, e: OutboxEntry, err: BaseException, now: int) -> None:
        attempts = e.attempts + 1
        msg = redact(str(err) or type(err).__name__)[:500]
        log.info("outbox %s: try %d failed: %s", e.id, attempts, msg)
        self.outbox.write(
            e.model_copy(
                update={
                    "attempts": attempts,
                    "next_try_at": now + retry_delay_ms(attempts),
                    "last_error": msg,
                }
            )
        )

    def _next_wake_s(self) -> float:
        now = now_ms()
        due: list[int] = []
        first: set[str] = set()
        for e in self.outbox.entries():
            if e.connector_id in first:
                continue  # held behind its connector's oldest entry
            first.add(e.connector_id)
            st = self._status.get(e.connector_id)
            if st is not None and st.state == "connected":
                due.append(e.next_try_at)
        if not due:
            return IDLE_WAKE_S
        return max(0.0, min(IDLE_WAKE_S, (min(due) - now) / 1000))

    async def _send_loop(self) -> None:
        while not self._closing:
            self._kick.clear()
            try:
                await self.flush()
            except Exception:
                log.exception("outbox pass failed")
            wait = max(self._next_wake_s(), 0.05)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._kick.wait(), wait)
