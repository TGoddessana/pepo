"""bot.access.* handlers and service("access") (v2.3, lane N). Loaded through pepo.bots.rpc.

Who may do what: list for the owner (every bot) or a bot's own chat (its own requests); approve
and deny for the owner only (a bot never lets people in itself; docs/04 section 7).
"""

from __future__ import annotations

from typing import Any

from pepo.contracts import rpc
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method

from .access import AccessManager


async def setup(daemon: DaemonContext) -> None:
    mgr = AccessManager(daemon)
    daemon.register_service("access", mgr)
    if daemon.has_service("attention"):
        att = daemon.service("attention")
        att.add_source("access", mgr.needs_you)

        def on_bot(topic: str, data: Any) -> None:
            if isinstance(data, dict) and data.get("removed"):
                att.changed()  # its requests went with it (ON DELETE CASCADE)

        daemon.add_listener(["bot.changed"], on_bot)


def _mgr(cc: CallContext) -> AccessManager:
    try:
        return cc.daemon.service("access")
    except KeyError:
        raise RpcError(ErrorCode.UNAVAILABLE, "access service not running") from None


def _owner_only(cc: CallContext, what: str) -> None:
    if not cc.is_owner:
        raise RpcError(
            ErrorCode.REFUSED,
            f"only the owner can {what}; tell your owner who asked and what they wanted",
            {"code": "not_owner", "caller": cc.caller},
        )


@rpc_method("bot.access.list")
async def access_list(cc: CallContext, p: rpc.AccessListParams) -> Any:
    mgr = _mgr(cc)
    bots = cc.daemon.service("bots")
    bot_id = bots.get_bot(p.bot).id if p.bot and p.bot != "self" else None
    if not cc.is_owner:
        found = bots.bot_of_caller(cc.caller)
        if found is None:
            _owner_only(cc, "list access requests")
        own = found[0].id
        if bot_id is not None and bot_id != own:
            raise RpcError(
                ErrorCode.REFUSED, "a bot sees only its own requests", {"code": "not_self"}
            )
        bot_id = own
    return rpc.AccessList(requests=mgr.list(bot_id, p.status))


@rpc_method("bot.access.approve")
async def access_approve(cc: CallContext, p: rpc.AccessDecideParams) -> Any:
    _owner_only(cc, "let someone ask a bot")
    return await _mgr(cc).approve(p.request_id, deliver=p.deliver)


@rpc_method("bot.access.deny")
async def access_deny(cc: CallContext, p: rpc.AccessDecideParams) -> Any:
    _owner_only(cc, "turn down an access request")
    return await _mgr(cc).deny(p.request_id)
