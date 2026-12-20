"""bot.activity.list and service 'bot_activity' (contracts v2.6). Loaded through pepo.bots.rpc."""

from __future__ import annotations

from typing import Any

from pepo.contracts import rpc
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method

from .activity import SERVICE, BotActivity


async def setup(daemon: DaemonContext) -> None:
    svc = BotActivity(daemon)
    daemon.register_service(SERVICE, svc)
    svc.start()


@rpc_method("bot.activity.list")
async def activity_list(cc: CallContext, p: rpc.BotActivityListParams) -> Any:
    bot_id = None
    if p.bot is not None:
        bot_id = cc.daemon.service("bots").get_bot(p.bot).id
    return rpc.BotActivityList(entries=cc.daemon.service(SERVICE).list(bot_id, p.limit, p.before))
