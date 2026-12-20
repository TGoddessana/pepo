"""bot.overview (contracts v2.6). Loaded through pepo.bots.rpc."""

from __future__ import annotations

from typing import Any

from pepo.contracts import rpc
from pepo.contracts.ids import now_ms
from pepo.contracts.runtime import CallContext, rpc_method

from .overview import build


@rpc_method("bot.overview")
async def overview(cc: CallContext, p: rpc.BotOverviewParams) -> Any:
    only = cc.daemon.service("bots").get_bot(p.bot).id if p.bot is not None else None
    at = now_ms()
    return rpc.BotOverviewList(bots=build(cc.daemon, only, at), at=at)
