"""approve, deny and the TUI's approval methods (lane D)."""

from __future__ import annotations

from typing import Any

from pepo.contracts import rpc
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, rpc_method

from ._rpc import orch_of
from .receipts import mutation


@rpc_method("orchestration.approve")
@mutation("orchestration.approve")
async def approve(cc: CallContext, p: rpc.ApprovalAnswerParams) -> Any:
    return await orch_of(cc).approval_answer(cc.caller, "allow", p)


@rpc_method("orchestration.deny")
@mutation("orchestration.deny")
async def deny(cc: CallContext, p: rpc.ApprovalAnswerParams) -> Any:
    return await orch_of(cc).approval_answer(cc.caller, "deny", p)


@rpc_method("orchestration.approval-decide")
async def approval_decide(cc: CallContext, p: rpc.ApprovalDecideParams) -> Any:
    if not cc.is_person:
        raise RpcError(
            ErrorCode.REFUSED, "only a person in pepo's app can answer with approval-decide"
        )
    return await orch_of(cc).approval_decide(p)


@rpc_method("orchestration.approval-list")
async def approval_list(cc: CallContext, p: rpc.ApprovalListParams) -> Any:
    return orch_of(cc).approval_list(p)
