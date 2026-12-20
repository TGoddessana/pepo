"""Tidy up's daemon part (v2.3, lane N): the runner on the shared tick and bot.tidy-up.run.
Loaded through pepo.bots.rpc after look_around_rpc (which owns the tick)."""

from __future__ import annotations

from typing import Any

from pepo.contracts import rpc
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method

from .look_around_rpc import TICKS
from .tidy_up import TidyUpRunner

SERVICE = "bots.tidy_up"


async def setup(daemon: DaemonContext) -> None:
    runner = TidyUpRunner(daemon)
    runner.close_stale()
    daemon.register_service(SERVICE, runner)
    if daemon.has_service(TICKS):
        daemon.service(TICKS).add(runner.tick)


def runner(daemon: Any) -> TidyUpRunner:
    try:
        return daemon.service(SERVICE)
    except KeyError:
        raise RpcError(ErrorCode.UNAVAILABLE, "tidy up not running") from None


@rpc_method("bot.tidy-up.run")
async def tidy_up_run(cc: CallContext, p: rpc.BotRef) -> Any:
    if not cc.is_owner:
        raise RpcError(
            ErrorCode.REFUSED, "only the owner can start a tidy-up", {"code": "not_owner"}
        )
    bot = cc.daemon.service("bots").get_bot(p.bot)
    await runner(cc.daemon).run(bot)
    return rpc.Ok()
