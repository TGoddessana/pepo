"""orchestration.worker-* handlers (lane B; worker-list, -show and -read: lane C)."""

from __future__ import annotations

from typing import Any

from pepo.contracts import rpc
from pepo.contracts.runtime import CallContext, rpc_method

from ._rpc import orch_of
from .receipts import mutation


@rpc_method("orchestration.worker-start")
@mutation("orchestration.worker-start")
async def worker_start(cc: CallContext, p: rpc.WorkerStartParams) -> Any:
    return await orch_of(cc).start_worker(cc.caller, p)


@rpc_method("orchestration.worker-stop")
@mutation("orchestration.worker-stop")
async def worker_stop(cc: CallContext, p: rpc.WorkerStopParams) -> Any:
    return await orch_of(cc).worker_stop(cc.caller, p.dispatch_id, person=cc.is_person)


@rpc_method("orchestration.worker-keep-open")
@mutation("orchestration.worker-keep-open")
async def worker_keep_open(cc: CallContext, p: rpc.WorkerActParams) -> Any:
    return await orch_of(cc).worker_keep_open(cc.caller, p.dispatch_id, person=cc.is_person)


@rpc_method("orchestration.worker-release")
@mutation("orchestration.worker-release")
async def worker_release(cc: CallContext, p: rpc.WorkerActParams) -> Any:
    return await orch_of(cc).worker_release(cc.caller, p.dispatch_id, person=cc.is_person)


@rpc_method("orchestration.worker-abandon")
@mutation("orchestration.worker-abandon")
async def worker_abandon(cc: CallContext, p: rpc.WorkerActParams) -> Any:
    return await orch_of(cc).worker_abandon(cc.caller, p.dispatch_id)


@rpc_method("orchestration.worker-list")
async def worker_list(cc: CallContext, p: rpc.WorkerListParams) -> Any:
    o = orch_of(cc)
    coordinators: list[str] | None = None
    if p.chat_id:
        coordinators = o.coordinators_for_chat(p.chat_id)
    elif p.coordinator:
        coordinators = [p.coordinator]
    return o.worker_list(cc.caller, p, coordinators)


@rpc_method("orchestration.worker-show")
async def worker_show(cc: CallContext, p: rpc.WorkerRef) -> Any:
    return orch_of(cc).worker_show(p.dispatch_id)


@rpc_method("orchestration.worker-read")
async def worker_read(cc: CallContext, p: rpc.WorkerReadParams) -> Any:
    return orch_of(cc).worker_read(p)
