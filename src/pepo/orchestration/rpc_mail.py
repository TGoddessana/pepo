"""orchestration.send / reply / ask / check / inbox handlers (lane C)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pepo.contracts import rpc
from pepo.contracts.runtime import CallContext, rpc_method

from ._rpc import orch_of
from .delivery import never_gone
from .receipts import mutation


def client_gone(cc: CallContext) -> Callable[[], bool]:
    """Whether the caller hung up: a waiting check or ask must not take mail nobody will read."""
    return cc.extra.get("client_gone", never_gone)


@rpc_method("orchestration.send")
@mutation("orchestration.send")
async def send(cc: CallContext, p: rpc.SendParams) -> Any:
    return await orch_of(cc).send_command(cc.caller, p)


@rpc_method("orchestration.reply")
@mutation("orchestration.reply")
async def reply(cc: CallContext, p: rpc.ReplyParams) -> Any:
    return await orch_of(cc).reply(cc.caller, p.message_id, p.body, p.type.value)


@rpc_method("orchestration.ask")
@mutation("orchestration.ask")
async def ask(cc: CallContext, p: rpc.AskParams) -> Any:
    return await orch_of(cc).ask_command(cc.caller, p, client_gone(cc))


@rpc_method("orchestration.check")
@mutation("orchestration.check")
async def check(cc: CallContext, p: rpc.CheckParams) -> Any:
    return await orch_of(cc).check_command(cc.caller, p, client_gone(cc))


@rpc_method("orchestration.inbox")
async def inbox(cc: CallContext, p: rpc.InboxParams) -> Any:
    return orch_of(cc).inbox_command(None if cc.is_owner else cc.caller, p)
