"""connectors.* handlers and service('connectors') (P3 lane K). See pepo.connectors.hub.

Who may call: reads (list, threads, outbox, test) anyone connected; writes (add, update, remove,
set-token) the owner only. A token enters only through connectors.set-token and never leaves:
no result, event or log line carries one.
"""

from __future__ import annotations

import logging
from typing import Any

from pepo.contracts import rpc
from pepo.contracts.connectors import CONNECTOR_KINDS, SECRET_KEYS, redact
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method

from . import offers
from .hub import ConnectorHub

log = logging.getLogger("pepo.connectors")

OFFERS = "connector_offers"  # the Needs you source's name

# Setting names that look like a secret: tokens go through set-token, never into settings.
_SECRETISH = ("token", "secret", "password", "api_key", "apikey")


async def setup(daemon: DaemonContext) -> None:
    hub = ConnectorHub(daemon)
    daemon.register_service("connectors", hub)
    await hub.start()
    if daemon.has_service("attention"):
        daemon.service("attention").add_source(OFFERS, lambda: offers.needs_you(daemon))


async def shutdown(daemon: DaemonContext) -> None:
    if daemon.has_service("attention"):
        daemon.service("attention").remove_source(OFFERS)
    if daemon.has_service("connectors"):
        await daemon.service("connectors").stop()


def _hub(cc: CallContext) -> ConnectorHub:
    try:
        return cc.daemon.service("connectors")
    except KeyError:
        raise RpcError(ErrorCode.UNAVAILABLE, "connectors service not running") from None


def _owner_only(cc: CallContext, what: str) -> None:
    if not cc.is_owner:
        raise RpcError(
            ErrorCode.REFUSED,
            f"only the owner can {what}",
            {"code": "not_owner", "caller": cc.caller},
        )


def _bot_id(cc: CallContext, ref: str) -> str:
    if not cc.daemon.has_service("bots"):
        raise RpcError(ErrorCode.UNAVAILABLE, "bots service not running")
    bots = cc.daemon.service("bots")
    if ref == "self":
        found = bots.bot_of_caller(cc.caller)
        if found is None:
            raise RpcError(ErrorCode.INVALID_PARAMS, "which bot? pass --bot <name>")
        return found[0].id
    return bots.get_bot(ref).id


def _check_settings(kind: str, settings: dict[str, Any]) -> None:
    for k in settings:
        low = k.lower()
        if k in SECRET_KEYS.get(kind, ()) or any(s in low for s in _SECRETISH):
            raise RpcError(
                ErrorCode.INVALID_PARAMS,
                f"setting {k!r} looks like a secret; set tokens with "
                "`pepo connectors set-token <id> <name>`",
                {"setting": k},
            )


@rpc_method("connectors.list")
async def connectors_list(cc: CallContext, p: rpc.ConnectorListParams) -> Any:
    hub = _hub(cc)
    bot_id = _bot_id(cc, p.bot) if p.bot else None
    configs = hub.list(bot_id)
    ids = {c.id for c in configs}
    return rpc.ConnectorList(
        connectors=configs, statuses=[s for s in hub.statuses() if s.connector_id in ids]
    )


@rpc_method("connectors.add")
async def connectors_add(cc: CallContext, p: rpc.ConnectorAddParams) -> Any:
    _owner_only(cc, "add a connector")
    if p.kind not in CONNECTOR_KINDS:
        raise RpcError(ErrorCode.INVALID_PARAMS, f"unknown connector kind {p.kind!r}")
    _check_settings(p.kind, p.settings)
    bot_id = _bot_id(cc, p.bot)
    return await _hub(cc).add(bot_id=bot_id, kind=p.kind, label=p.label, settings=p.settings)


@rpc_method("connectors.update")
async def connectors_update(cc: CallContext, p: rpc.ConnectorUpdateParams) -> Any:
    _owner_only(cc, "change a connector")
    hub = _hub(cc)
    cfg = hub.get(p.connector_id)
    if p.settings:
        _check_settings(cfg.kind, p.settings)
    return await hub.update(p.connector_id, label=p.label, settings=p.settings, enabled=p.enabled)


@rpc_method("connectors.remove")
async def connectors_remove(cc: CallContext, p: rpc.ConnectorRef) -> Any:
    _owner_only(cc, "remove a connector")
    await _hub(cc).remove(p.connector_id)
    return rpc.Ok()


@rpc_method("connectors.set-token")
async def connectors_set_token(cc: CallContext, p: rpc.ConnectorSetTokenParams) -> Any:
    _owner_only(cc, "set a connector token")
    try:
        return await _hub(cc).set_token(p.connector_id, p.key, p.value)
    except RpcError:
        raise
    except Exception as e:  # never let the value reach the server's exception log
        log.warning("set-token for %s failed: %s", p.connector_id, redact(type(e).__name__))
        raise RpcError(ErrorCode.INTERNAL, "storing the token failed") from None


@rpc_method("connectors.test")
async def connectors_test(cc: CallContext, p: rpc.ConnectorRef) -> Any:
    return await _hub(cc).test(p.connector_id)


@rpc_method("connectors.offer")
async def connectors_offer(cc: CallContext, p: rpc.ConnectorOfferParams) -> Any:
    return offers.offer(cc, _hub(cc), p.kind)


@rpc_method("connectors.resolve-offer")
async def connectors_resolve_offer(cc: CallContext, p: rpc.ConnectorResolveOfferParams) -> Any:
    _owner_only(cc, "answer a connector offer")
    await offers.resolve(cc, _hub(cc), p)
    return rpc.Ok()


@rpc_method("connectors.threads")
async def connectors_threads(cc: CallContext, p: rpc.ConnectorThreadsParams) -> Any:
    hub = _hub(cc)
    bot_id = _bot_id(cc, p.bot) if p.bot else None
    return rpc.ConnectorThreads(threads=hub.db.threads(bot_id, p.limit))


@rpc_method("connectors.outbox")
async def connectors_outbox(cc: CallContext, p: rpc.Empty) -> Any:
    return rpc.ConnectorOutbox(entries=_hub(cc).outbox_entries())
