"""service("access") (v2.3, lane N; contracts.connectors.AccessService): who outside pepo may ask a
bot, and requests from people who may not yet.

- check: the person's `<kind>:<id>` is listed in bot.members (pepo.bots.policy.can_ask, orca's
  canAskBot: tmp/orca/cloud/packages/connector-contract/src/bot-askers.ts:14-26). The owner's own
  accounts are recognized by the hub (ConnectorConfig.settings.owner_id) before this is asked.
- request: one pending row per (bot, person); a repeat bumps `count` and keeps the newest text and
  place (the hub sends ACCESS_NOTICE itself). A new request tells the owner once (Activity +
  desktop notice: orca announces each request once, tmp/orca/src/main/bots/
  bot-access-request-watch.ts:52-72,186-199) and shows in Needs you (kind "access").
- approve (owner only): adds BotMember(kind, id, name) to bot.members unless already listed (then
  only the request closes), refused when the bot has BOT_MAX_MEMBERS (orca: tmp/orca/src/shared/
  bots/bot-access-request.ts:99-128, grantAccessRequest), marks it approved and, with deliver,
  hands the held message to the bot: through the connectors hub when it runs (so the answer goes
  back to the thread), else into the Home Chat with an "asked by" line.
- deny (owner only): marks it denied. Nothing is sent to the person.
"""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
from typing import Any

from pepo.contracts.connectors import (
    KIND_LABEL,
    AccessRequest,
    IncomingMessage,
    Person,
    Place,
)
from pepo.contracts.ids import now_ms
from pepo.contracts.models import BotMember, NeedsYouEntry
from pepo.contracts.rpc import AccessChangedEvent, ErrorCode, RpcError
from pepo.contracts.runtime import DaemonContext

from . import policy
from .activity import record as record_activity

log = logging.getLogger("pepo.bots.access")

TEXT_MAX = 4_000  # a held message; longer text is cut (the person can say it again once let in)
DETAIL_MAX = 200


def new_access_id() -> str:
    return f"acc_{secrets.token_hex(6)}"


def _one_line(text: str, max_len: int) -> str:
    from pepo.connectors.prompt import inline_untrusted

    return inline_untrusted(text, max_len)


def _place_label(place: Place) -> str:
    """What the screen calls the place (the hub's rule): its label, "DM", or the channel, one
    line; it comes from outside (a group's title)."""
    return _one_line(place.label or ("DM" if place.is_dm else place.channel), 80)


def person_name(p: Person) -> str:
    """The name a request goes by. # orca: tmp/orca/src/shared/bots/bot-access-request.ts:29-32"""
    return (p.name or "").strip() or p.id


def _row(r: sqlite3.Row) -> AccessRequest:
    return AccessRequest(
        id=r["id"],
        bot_id=r["bot_id"],
        connector_id=r["connector_id"],
        person=Person(kind=r["person_kind"], id=r["person_id"], name=r["person_name"]),
        place=Place.model_validate(json.loads(r["place"])),
        text=r["text"],
        status=r["status"],
        count=r["count"],
        created_at=r["created_at"],
        updated_at=r["updated_at"],
        decided_at=r["decided_at"],
    )


def asked_by_header(req: AccessRequest) -> str:
    """The line a held message opens with when it goes to the Home Chat without the hub."""
    kind = KIND_LABEL.get(req.person.kind, req.person.kind)
    where = f" in {req.place.label}" if req.place.label else ""
    return (
        f"[pepo: asked by {person_name(req.person)} via {kind}{where}. Your owner just let them "
        f"ask you; this is the message they sent while they waited. Your answer stays in this "
        f"chat; it is not posted to {kind}.]"
    )


class AccessManager:
    """Implements contracts.connectors.AccessService."""

    def __init__(self, daemon: DaemonContext):
        self.daemon = daemon

    @property
    def conn(self) -> sqlite3.Connection:
        return self.daemon.store.conn

    def bots(self) -> Any:
        return self.daemon.service("bots")

    def _changed(self, req: AccessRequest) -> None:
        self.daemon.publish("bot.access.changed", AccessChangedEvent(request=req))
        if self.daemon.has_service("attention"):
            self.daemon.service("attention").changed()

    # ------------------------------------------------------------------ AccessService

    def check(self, bot_id: str, person: Person) -> bool:
        bot = self.bots().ctl.find(bot_id)
        return bot is not None and policy.can_ask(bot, person.asker)

    async def request(
        self, *, bot_id: str, connector_id: str, person: Person, place: Place, text: str
    ) -> AccessRequest:
        bot = self.bots().get_bot(bot_id)
        text = text[:TEXT_MAX]
        now = now_ms()
        place_json = place.model_dump_json()
        with self.daemon.store.tx() as c:
            r = c.execute(
                "SELECT id FROM access_requests WHERE bot_id=? AND person_kind=? AND person_id=?"
                " AND status='pending'",
                (bot.id, person.kind, person.id),
            ).fetchone()
            if r is not None:
                rid, new = r["id"], False
                c.execute(
                    "UPDATE access_requests SET count=count+1, text=?, place=?, connector_id=?,"
                    " person_name=COALESCE(?, person_name), updated_at=? WHERE id=?",
                    (text, place_json, connector_id, person.name, now, rid),
                )
            else:
                rid, new = new_access_id(), True
                c.execute(
                    "INSERT INTO access_requests(id, bot_id, connector_id, person_kind, person_id,"
                    " person_name, place, text, status, count, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,'pending',1,?,?)",
                    (
                        rid,
                        bot.id,
                        connector_id,
                        person.kind,
                        person.id,
                        person.name,
                        place_json,
                        text,
                        now,
                        now,
                    ),
                )
        req = self.get(rid)
        self._changed(req)
        if new:
            record_activity(
                self.daemon,
                bot.id,
                "access_requested",
                connector_kind=place.kind,
                place_label=_place_label(place),
                url=place.url,
                who=_one_line(person_name(person), 80) or person.id,
                quote=_one_line(text, 120) or None,
                ref=req.id,
            )
        if new and self.daemon.has_service("attention"):
            try:
                self.daemon.service("attention").record(
                    kind="needs_you",
                    subject=f"access:{req.id}",
                    title=self.title(req, bot.name),
                    body=self.source(req),
                )
            except Exception:
                log.exception("recording access request %s", req.id)
        return req

    # ------------------------------------------------------------------ reads

    def get(self, request_id: str) -> AccessRequest:
        r = self.conn.execute("SELECT * FROM access_requests WHERE id=?", (request_id,)).fetchone()
        if r is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"no access request {request_id}")
        return _row(r)

    def list(
        self, bot_id: str | None = None, status: str | None = "pending"
    ) -> list[AccessRequest]:
        sql, args = "SELECT * FROM access_requests WHERE 1=1", []
        if bot_id:
            sql += " AND bot_id=?"
            args.append(bot_id)
        if status:
            sql += " AND status=?"
            args.append(status)
        rows = self.conn.execute(sql + " ORDER BY updated_at DESC, id LIMIT 500", args).fetchall()
        return [_row(r) for r in rows]

    @staticmethod
    def title(req: AccessRequest, bot_name: str) -> str:
        return f"{person_name(req.person)} asked {bot_name} for access"

    @staticmethod
    def source(req: AccessRequest) -> str:
        return KIND_LABEL.get(req.person.kind, req.person.kind)

    def needs_you(self) -> list[NeedsYouEntry]:
        """Attention source "access": one row per pending request."""
        rows = self.conn.execute(
            "SELECT a.*, b.name AS bot_name FROM access_requests a JOIN bots b ON b.id=a.bot_id"
            " WHERE a.status='pending' ORDER BY a.updated_at"
        ).fetchall()
        out = []
        for r in rows:
            req = _row(r)
            out.append(
                NeedsYouEntry(
                    key=f"access:{req.id}",
                    kind="access",
                    ref=req.id,
                    title=self.title(req, r["bot_name"]),
                    detail=req.text[:DETAIL_MAX],
                    source=self.source(req),
                    bot_id=req.bot_id,
                    at=req.updated_at,
                )
            )
        return out

    # ------------------------------------------------------------------ decisions

    def _decide(self, req: AccessRequest, status: str) -> AccessRequest:
        now = now_ms()
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE access_requests SET status=?, decided_at=?, updated_at=? WHERE id=?"
                " AND status='pending'",
                (status, now, now, req.id),
            )
        out = self.get(req.id)
        self._changed(out)
        return out

    def _pending(self, request_id: str) -> AccessRequest:
        req = self.get(request_id)
        if req.status != "pending":
            raise RpcError(
                ErrorCode.BAD_STATE,
                f"that request was already {req.status}",
                {"code": f"already_{req.status}", "id": req.id},
            )
        return req

    async def approve(self, request_id: str, *, deliver: bool = True) -> AccessRequest:
        req = self._pending(request_id)
        svc = self.bots()
        bot = svc.get_bot(req.bot_id)
        if not policy.can_ask(bot, req.person.asker):
            if len(bot.members) >= policy.BOT_MAX_MEMBERS:
                raise RpcError(
                    ErrorCode.REFUSED,
                    f"{bot.name} already has {policy.BOT_MAX_MEMBERS} people; remove someone first",
                    {"code": "full"},
                )
            member = BotMember(kind=req.person.kind, id=req.person.id, name=req.person.name)
            await svc.ctl.update(bot.id, members=[*bot.members, member])
        out = self._decide(req, "approved")
        if deliver:
            await self.deliver(out)
        return out

    async def deny(self, request_id: str) -> AccessRequest:
        return self._decide(self._pending(request_id), "denied")

    async def deliver(self, req: AccessRequest) -> str:
        """Hand the held message to the bot. Returns the hub's answer, or "home" / "skipped"."""
        if self.daemon.has_service("connectors"):
            msg = IncomingMessage(
                connector_id=req.connector_id,
                bot_id=req.bot_id,
                place=req.place,
                person=req.person,
                text=req.text,
                message_id=f"access:{req.id}",
                at=now_ms(),
            )
            try:
                return str(await self.daemon.service("connectors").deliver(msg))
            except Exception:
                log.exception("delivering access request %s through the hub", req.id)
                return "skipped"
        label = f"{person_name(req.person)} via {KIND_LABEL.get(req.person.kind, req.person.kind)}"
        try:
            await self.bots().wake(
                req.bot_id,
                f"{asked_by_header(req)}\n\n{req.text}",
                author=label,
                display={
                    "display_text": req.text.strip(),
                    "source": {
                        "kind": req.place.kind,
                        "connector_id": req.connector_id,
                        "place_label": _place_label(req.place),
                        "url": req.place.url,
                        "asker_name": _one_line(person_name(req.person), 80) or req.person.id,
                        "asker": req.person.asker,
                        "is_owner": False,
                    },
                },
            )
        except RpcError as e:
            log.info("access request %s not delivered: %s", req.id, e.message)
            return "skipped"
        return "home"
