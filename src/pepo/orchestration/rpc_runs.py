"""orchestration.* handlers: runs, tasks, gates, unsupervised dispatch, receipts, reset (lane A)."""

from __future__ import annotations

from typing import Any

from pepo.contracts import rpc
from pepo.contracts.runtime import CallContext, rpc_method

from ._rpc import orch_of
from .receipts import mutation


@rpc_method("orchestration.run-create")
@mutation("orchestration.run-create")
async def run_create(cc: CallContext, p: rpc.RunCreateParams) -> Any:
    return orch_of(cc).create_run(p.objective, p.coordinator or cc.caller)


@rpc_method("orchestration.run-use")
@mutation("orchestration.run-use")
async def run_use(cc: CallContext, p: rpc.RunUseParams) -> Any:
    return orch_of(cc).use_run(cc.caller, p.run_id)


@rpc_method("orchestration.run-current")
async def run_current(cc: CallContext, p: rpc.Empty) -> Any:
    return orch_of(cc).current_run(cc.caller)


@rpc_method("orchestration.run-list")
async def run_list(cc: CallContext, p: rpc.RunListParams) -> Any:
    return orch_of(cc).list_runs(p.limit, p.cursor)


@rpc_method("orchestration.run-show")
async def run_show(cc: CallContext, p: rpc.RunShowParams) -> Any:
    return orch_of(cc).show_run(p.run_id)


@rpc_method("orchestration.task-create")
@mutation("orchestration.task-create")
async def task_create(cc: CallContext, p: rpc.TaskCreateParams) -> Any:
    orch_of(cc).coordinated_run(cc.caller, p.run_id)
    return orch_of(cc).create_task(
        run_id=p.run_id,
        spec=p.spec,
        title=p.title,
        deps=p.deps,
        parent_id=p.parent_id,
        created_by=cc.caller,
    )


@rpc_method("orchestration.task-list")
async def task_list(cc: CallContext, p: rpc.TaskListParams) -> Any:
    o = orch_of(cc)
    run = o.inspected_run(cc.caller, p.run_id)
    run_id = run.id if run is not None else None
    return rpc.TaskList(tasks=o.list_tasks(run_id, p.status), run_id=run_id)


@rpc_method("orchestration.task-update")
@mutation("orchestration.task-update")
async def task_update(cc: CallContext, p: rpc.TaskUpdateParams) -> Any:
    o = orch_of(cc)
    if p.note is not None:
        return await o.task_note(cc.caller, p.task_id, p.note, has_status=p.status is not None)
    o.coordinated_run(cc.caller, o.get_task(p.task_id).run_id)
    return o.update_task(p.task_id, p.status, p.result)


@rpc_method("orchestration.gate-create")
@mutation("orchestration.gate-create")
async def gate_create(cc: CallContext, p: rpc.GateCreateParams) -> Any:
    return orch_of(cc).gate_create(cc.caller, p)


@rpc_method("orchestration.gate-resolve")
@mutation("orchestration.gate-resolve")
async def gate_resolve(cc: CallContext, p: rpc.GateResolveParams) -> Any:
    return orch_of(cc).gate_resolve(cc.caller, p)


@rpc_method("orchestration.gate-list")
async def gate_list(cc: CallContext, p: rpc.GateListParams) -> Any:
    return orch_of(cc).gate_list(cc.caller, p)


@rpc_method("orchestration.dispatch")
@mutation("orchestration.dispatch")
async def dispatch(cc: CallContext, p: rpc.DispatchParams) -> Any:
    return await orch_of(cc).dispatch(cc.caller, p)


@rpc_method("orchestration.dispatch-show")
async def dispatch_show(cc: CallContext, p: rpc.DispatchShowParams) -> Any:
    return orch_of(cc).dispatch_show(p)


@rpc_method("orchestration.brief")
async def brief(cc: CallContext, p: rpc.WorkerRef) -> Any:
    o = orch_of(cc)
    brief = o.brief(p.dispatch_id)
    d = o.get_dispatch(p.dispatch_id)
    mine = (d.assignee_handle, d.creator_handle, o.get_run(d.run_id).coordinator_handle)
    if not cc.is_owner and cc.caller not in mine:  # orca: dispatch-brief-delivery.ts:195-212
        raise rpc.RpcError(
            rpc.ErrorCode.REFUSED,
            f"Dispatch {p.dispatch_id} does not belong to this worker or Run.",
        )
    return brief


@rpc_method("orchestration.request-show")
async def request_show(cc: CallContext, p: rpc.RequestShowParams) -> Any:
    return orch_of(cc).request_show(cc.caller, p.request_id)


@rpc_method("orchestration.reset")
@mutation("orchestration.reset")
async def reset(cc: CallContext, p: rpc.ResetParams) -> Any:
    return await orch_of(cc).reset(cc.caller, p)
