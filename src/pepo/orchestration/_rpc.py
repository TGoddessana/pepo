"""Shared by the rpc_*.py handler modules."""

from __future__ import annotations

from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext

from .service import Orchestrator


def orch_of(cc: CallContext) -> Orchestrator:
    try:
        return cc.daemon.service("orchestration")
    except KeyError:
        raise RpcError(ErrorCode.UNAVAILABLE, "orchestration service not running") from None
