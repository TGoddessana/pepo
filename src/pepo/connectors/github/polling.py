"""What the two polling connectors (GitHub, Linear) share: the poll loop with backoff and status,
the bot's handle / label / mention, who asked at a place (for the "asked by" line), mention
matching, splitting long posts and ISO time cursors.

Lane M keeps this in the github package (lane K owns pepo/connectors/ itself); pepo.connectors.
linear imports it from here.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
from datetime import UTC, datetime
from typing import Any

from pepo.contracts.connectors import (
    DEFAULT_POLL_S,
    ENV_POLL_S,
    OUTBOX_MAX_AGE_MS,
    ConnectorContext,
    ConnectorState,
    IncomingMessage,
    Place,
    bot_handle,
    redact,
)
from pepo.contracts.ids import now_ms

from .asked_by import with_asked_by

MAX_BACKOFF_S = 15 * 60
RATE_LIMIT_BASE_S = 60  # GitHub: "wait at least one minute" after a secondary limit with no hint
ASKERS_PREFIX = "askers:"


class PollError(Exception):
    """A failed call to the service. `code` is one of: missing (no gh binary), auth, needs_token,
    rate_limited, forbidden, not_found, validation, network, unknown. `message` is redacted."""

    def __init__(self, code: str, message: str, *, retry_after: float | None = None):
        self.code = code
        self.message = redact(message)
        self.retry_after = retry_after
        super().__init__(self.message)

    @property
    def retryable_post(self) -> bool:
        """For ConnectorPostError: a post that hit these will not work by waiting."""
        return self.code not in ("auth", "needs_token", "forbidden", "not_found", "validation")


def poll_interval_s() -> float:
    raw = os.environ.get(ENV_POLL_S)
    if raw:
        with contextlib.suppress(ValueError):
            v = float(raw)
            if v > 0:
                return v
    return float(DEFAULT_POLL_S)


def backoff_s(code: str, failures: int, interval: float, retry_after: float | None = None) -> float:
    """Seconds to wait after the `failures`-th failure in a row. A rate limit waits at least what
    the service asked (or a minute), doubling; anything else doubles from the poll interval. Both
    stop at 15 minutes."""
    n = max(1, failures)
    if code == "rate_limited":
        base = max(retry_after or 0.0, RATE_LIMIT_BASE_S)
        return min(max(base * 2 ** (n - 1), interval), MAX_BACKOFF_S)
    return min(interval * 2 ** (n - 1), max(MAX_BACKOFF_S, interval))


def iso_now(*, ms: bool = True, back_ms: int = 0) -> str:
    """Now (minus back_ms) in UTC. GitHub stamps are whole seconds, so its cursors start on a
    whole second."""
    t = now_ms() - back_ms
    return ms_iso(t) if ms else ms_iso(t - t % 1000)[:-5] + "Z"


def iso_ms(value: str | None) -> int:
    """GitHub / Linear ISO time ("2026-12-11T10:00:00Z", with or without ms) -> epoch ms."""
    if not value:
        return 0
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return 0


def ms_iso(ms: int) -> str:
    dt = datetime.fromtimestamp(ms / 1000, UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}Z"


def body_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode()).hexdigest()[:24]


def mention_regex(mention: str) -> re.Pattern[str]:
    """`@scout` matches "@scout," and "(@Scout)" but not "@scout-bot" or "me@scout"."""
    return re.compile(r"(?<![\w@.-])" + re.escape(mention) + r"(?![\w-])", re.IGNORECASE)


def split_text(text: str, limit: int) -> list[str]:
    """Split a long post at paragraph, then line, then space boundaries, each part <= limit."""
    text = text.strip()
    if len(text) <= limit:
        return [text]
    parts: list[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        cut = -1
        for sep in ("\n\n", "\n", " "):
            cut = window.rfind(sep)
            if cut > limit // 2:
                break
        if cut <= 0:
            cut = limit
        parts.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest:
        parts.append(rest)
    return parts


class PollingConnector:
    """Base for GitHub and Linear. Subclasses implement `_poll()` (one pass; raise PollError) and
    `_post_body()`; this class runs the loop, sets the status once per change and keeps who asked
    at each place."""

    kind = ""
    service_label = ""
    # A first pass starts its time cursors this far back: the service's clock may run behind
    # ours, and a mention made right after connecting must not fall before the cursor. Events
    # from those few seconds before connecting may fire once; seen keys stop repeats.
    FIRST_POLL_SLACK_MS = 5_000

    def __init__(self, ctx: ConnectorContext):
        self.ctx = ctx
        self.log = logging.getLogger(f"pepo.connectors.{self.kind}")
        self._task: asyncio.Task[None] | None = None
        self._last_status: tuple[str, str | None] | None = None
        self._failures = 0
        self._wake = asyncio.Event()
        # Problems with one part (a repo that is gone) that do not stop the rest; shown in the
        # connected status detail.
        self.warnings: list[str] = []

    # ------------------------------------------------------------- settings

    @property
    def settings(self) -> dict[str, Any]:
        return self.ctx.config.settings

    @property
    def bot_name(self) -> str | None:
        """The bot's display name. ConnectorContext has no field for it in contracts v2.3, so this
        reads `ctx.bot_name` when the hub provides one, else settings["bot_name"], else the bots
        row of ctx.config.bot_id through the hub's daemon store (lane K's HubContext keeps the
        hub as `ctx.hub`, the hub keeps the DaemonContext as `.daemon`)."""
        name = getattr(self.ctx, "bot_name", None) or self.settings.get("bot_name")
        if not name:
            name = self._bot_name_from_store()
        return str(name) if name else None

    def _bot_name_from_store(self) -> str | None:
        store = getattr(getattr(getattr(self.ctx, "hub", None), "daemon", None), "store", None)
        conn = getattr(store, "conn", None)
        if conn is None:
            return None
        try:
            row = conn.execute(
                "SELECT name FROM bots WHERE id=?", (self.ctx.config.bot_id,)
            ).fetchone()
        except Exception:  # a closed or foreign store: no name rather than a crash
            return None
        return str(row[0]) if row and row[0] else None

    @property
    def handle(self) -> str | None:
        name = self.bot_name
        if name:
            return bot_handle(name)
        h = self.settings.get("handle")
        return str(h) if h else None

    @property
    def label(self) -> str | None:
        lab = self.settings.get("label")
        if lab:
            return str(lab)
        return f"bot:{self.handle}" if self.handle else None

    @property
    def mention(self) -> str | None:
        m = self.settings.get("mention")
        if m:
            return str(m)
        return f"@{self.handle}" if self.handle else None

    def mentions_bot(self, text: str | None) -> bool:
        m = self.mention
        return bool(m and text and mention_regex(m).search(text))

    def learn(self, **values: Any) -> None:
        """Store learned settings through the hub and keep the local copy current."""
        changed = {k: v for k, v in values.items() if self.settings.get(k) != v}
        if not changed:
            return
        self.ctx.update_settings(**changed)
        self.settings.update(changed)

    # ------------------------------------------------------------- status and loop

    def status(self, state: ConnectorState, detail: str | None = None) -> None:
        detail = redact(detail) if detail else None
        if self._last_status == (state, detail):
            return
        self._last_status = (state, detail)
        self.ctx.set_status(state, detail)

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._last_status = None
        self.status("connecting")
        self._task = asyncio.create_task(self._run(), name=f"{self.kind}:{self.ctx.config.id}")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await self._close()
        self.status("off")

    def poke(self) -> None:
        """Poll now instead of waiting for the interval (tests, `pepo connectors test`)."""
        self._wake.set()

    async def _close(self) -> None:  # subclasses free clients here
        return None

    async def _run(self) -> None:
        interval = poll_interval_s()
        while True:
            delay = interval
            self._wake.clear()  # before the pass: a poke during it starts the next one at once
            try:
                await self.poll_once()
                self._failures = 0
                detail = "; ".join([f"polling every {interval:g}s", *self.warnings])
                self.status("connected", detail[:500])
            except asyncio.CancelledError:
                raise
            except PollError as e:
                self._failures += 1
                delay = backoff_s(e.code, self._failures, interval, e.retry_after)
                state: ConnectorState = "needs_token" if e.code == "needs_token" else "error"
                self.status(state, f"{e.message} (retrying in {delay:g}s)")
                self.log.warning("%s poll failed: %s", self.kind, e.message)
            except Exception as e:  # a bug must not end the loop; never log the raw repr
                self._failures += 1
                delay = backoff_s("unknown", self._failures, interval)
                self.status("error", f"{type(e).__name__}: {redact(str(e))[:200]}")
                self.log.warning("%s poll crashed: %s", self.kind, redact(repr(e))[:500])
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=delay)

    async def poll_once(self) -> None:
        self.warnings = []
        await self._poll()

    async def _poll(self) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    # ------------------------------------------------------------- who asked

    def _owner_id(self) -> str | None:
        v = self.settings.get("owner_id")
        return str(v) if v else None

    @property
    def self_id(self) -> str | None:
        """The account pepo writes as (GitHub login, Linear viewer id); learned on start."""
        return None

    def is_owner(self, person_id: str | None) -> bool:
        """The owner's account (settings.owner_id) or the account pepo writes as: both are the
        owner on these services."""
        if not person_id:
            return False
        ids = {i.lower() for i in (self._owner_id(), self.self_id) if i}
        return person_id.lower() in ids

    def remember_asker(self, place: Place, person_id: str, name: str | None) -> None:
        """Owner writes end with "asked by <names> via <Bot>" when a teammate asked at this place
        (tmp/orca/src/main/bots/bot-owner-writes.ts:23-36). The owner asking again clears it."""
        key = ASKERS_PREFIX + place.key
        if self.is_owner(person_id):
            if self.ctx.cursor(key):
                self.ctx.set_cursor(key, "")
            return
        prev = self._askers(place)
        names = [n for n in prev if n != (name or person_id)] + [name or person_id]
        self.ctx.set_cursor(key, json.dumps({"names": names[-10:], "at": now_ms()}))

    def _askers(self, place: Place) -> list[str]:
        raw = self.ctx.cursor(ASKERS_PREFIX + place.key)
        if not raw:
            return []
        try:
            rec = json.loads(raw)
        except ValueError:
            return []
        if now_ms() - int(rec.get("at", 0)) > OUTBOX_MAX_AGE_MS:
            return []
        return [str(n) for n in rec.get("names", []) if n]

    def with_asked_by(self, place: Place, text: str) -> str:
        return with_asked_by(text, self._askers(place), self.bot_name or self.handle or "pepo")

    async def hand_in(self, msg: IncomingMessage) -> str:
        """deliver() plus the asker note. Raises whatever deliver raises (the caller keeps the
        cursor before this item so the next poll tries again)."""
        result = await self.ctx.deliver(msg)
        if result in ("started", "queued"):
            self.remember_asker(msg.place, msg.person.id, msg.person.name)
        return result
