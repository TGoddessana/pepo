"""A bot offers its owner to connect a service, in the chat where it needs it (contracts v2.7).

orca: `orca bot connectors --offer <slack|linear|github|google>` shows a Connect card in the chat
(tmp/orca/src/shared/bots/bot-connector-offer.ts, main/bots/bot-preamble.ts:47). Here the bot runs
`pepo bot connectors --offer <kind>`; the chat shows a card with Connect and Skip, and what the
owner does comes back to the bot as its next turn, so it goes on by itself.

An offer is two "system" chat events, so it needs no table and survives a daemon restart:
  {"text", "connector_offer": {"offer_id", "kind", "connector_id"?}}
  {"text", "connector_offer_resolved": {"offer_id", "kind", "outcome": "connected" | "skipped"}}
Tokens never pass here: the card's form sends them with connectors.set-token.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from pepo.contracts import rpc
from pepo.contracts.connectors import KIND_LABEL
from pepo.contracts.ids import new_id
from pepo.contracts.models import NeedsYouEntry
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, DaemonContext

log = logging.getLogger("pepo.connectors.offers")

OFFER = "connector_offer"
RESOLVED = "connector_offer_resolved"
# user_message data.source.kind of a turn pepo starts for setup: the chat does not show it
SETUP_SOURCE = "setup"


def open_offers(conn: Any) -> list[dict[str, Any]]:
    """Offers nobody answered, oldest first: {offer_id, kind, connector_id, chat_id, at, bot_id,
    bot_name, bot_chat_id}."""
    rows = conn.execute(
        "SELECT e.chat_id, e.data, e.at, bc.id AS bot_chat_id, b.id AS bot_id, b.name"
        " FROM chat_events e JOIN bot_chats bc ON bc.chat_session_id = e.chat_id"
        " JOIN bots b ON b.id = bc.bot_id"
        f" WHERE e.kind='system' AND json_extract(e.data, '$.{OFFER}') IS NOT NULL"
        " AND bc.closed_at IS NULL AND NOT EXISTS (SELECT 1 FROM chat_events r"
        "  WHERE r.chat_id = e.chat_id AND r.kind='system' AND r.seq > e.seq"
        f"  AND json_extract(r.data, '$.{RESOLVED}.offer_id')"
        f"   = json_extract(e.data, '$.{OFFER}.offer_id'))"
        " ORDER BY e.at, e.seq"
    ).fetchall()
    return [
        {
            **json.loads(r["data"])[OFFER],
            "chat_id": r["chat_id"],
            "at": r["at"],
            "bot_id": r["bot_id"],
            "bot_name": r["name"],
            "bot_chat_id": r["bot_chat_id"],
        }
        for r in rows
    ]


def needs_you(daemon: DaemonContext) -> list[NeedsYouEntry]:
    """Needs you source "connector_offers"."""
    return [
        NeedsYouEntry(
            key=f"connector:{o['offer_id']}",
            kind="connector",
            ref=o["offer_id"],
            title=f"Connect {KIND_LABEL.get(o['kind'], o['kind'])}",
            source=o["bot_name"],
            bot_id=o["bot_id"],
            chat_id=o["chat_id"],
            at=o["at"],
        )
        for o in open_offers(daemon.store.conn)
    ]


def _changed(daemon: DaemonContext) -> None:
    if daemon.has_service("attention"):
        daemon.service("attention").changed()


def offer(cc: CallContext, hub: Any, kind: str) -> rpc.ConnectorOffered:
    """The bot in `cc` offers `kind` in its own chat. Connected already: nothing is shown."""
    bots = cc.daemon.service("bots") if cc.daemon.has_service("bots") else None
    found = bots.bot_of_caller(cc.caller) if bots is not None else None
    if found is None:
        raise RpcError(
            ErrorCode.REFUSED,
            "an offer comes from a bot's own chat; connect a service yourself with "
            "`pepo connectors add`",
            {"code": "not_a_bot_chat", "caller": cc.caller},
        )
    bot, bc = found
    label = KIND_LABEL[kind]
    if hub.loader(kind) is None:
        raise RpcError(
            ErrorCode.REFUSED, f"{label} is not available yet", {"code": "kind_unavailable"}
        )
    connector_id = None
    for cfg in hub.list(bot.id):
        if cfg.kind != kind:
            continue
        st = hub.status_of(cfg.id)
        if st is not None and st.state in ("connected", "connecting"):
            return rpc.ConnectorOffered(state="connected", connector_id=cfg.id)
        connector_id = cfg.id  # there, but it lacks a token or fails: the card finishes it
    for o in open_offers(cc.daemon.store.conn):
        if o["chat_id"] == bc.chat_session_id and o["kind"] == kind:
            return rpc.ConnectorOffered(state="offered", offer_id=o["offer_id"])
    data: dict[str, Any] = {"offer_id": new_id("connector_offer"), "kind": kind}
    if connector_id:
        data["connector_id"] = connector_id
    cc.daemon.service("chat").append_event(
        bc.chat_session_id, "system", {"text": f"{bot.name} offers to connect {label}", OFFER: data}
    )
    _changed(cc.daemon)
    return rpc.ConnectorOffered(state="offered", offer_id=data["offer_id"])


async def resolve(cc: CallContext, hub: Any, p: rpc.ConnectorResolveOfferParams) -> None:
    """The owner connected the service or skipped it: close the card and tell the bot."""
    daemon = cc.daemon
    o = next((x for x in open_offers(daemon.store.conn) if x["offer_id"] == p.offer_id), None)
    if o is None:
        raise RpcError(ErrorCode.NOT_FOUND, "that offer is closed already")
    label = KIND_LABEL.get(o["kind"], o["kind"])
    if p.outcome == "connected":
        ok = [
            c.id
            for c in hub.list(o["bot_id"])
            if c.kind == o["kind"] and (st := hub.status_of(c.id)) and st.state == "connected"
        ]
        if not ok:
            raise RpcError(ErrorCode.CONFLICT, f"{label} is not connected yet")
        text = f"{label} is connected"
        tell = (
            f"[pepo: your owner connected {label}. Go on with what you needed it for; don't "
            "explain the connection.]"
        )
    else:
        text = f"{label} was skipped"
        tell = (
            f"[pepo: your owner skipped connecting {label}. Don't offer it again unless they ask. "
            "Go on without it, or say in one line what you can't do.]"
        )
    daemon.service("chat").append_event(
        o["chat_id"],
        "system",
        {
            "text": text,
            RESOLVED: {"offer_id": o["offer_id"], "kind": o["kind"], "outcome": p.outcome},
        },
    )
    _changed(daemon)
    try:
        await daemon.service("bots").wake(
            o["bot_id"], tell, bot_chat_id=o["bot_chat_id"], author="pepo", display=setup_display()
        )
    except RpcError as e:  # a paused bot: the card is closed all the same
        log.info("offer %s: the bot was not told: %s", o["offer_id"], e.message)


def setup_display() -> dict[str, Any]:
    return {"display_text": "", "source": {"kind": SETUP_SOURCE}}
