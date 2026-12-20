"""automations.* handlers and service('automations') (P3 lane J). Names follow orca's CLI
(tmp/orca/src/cli/specs/automations.ts). See pepo.automations.service for the decisions."""

from __future__ import annotations

from typing import Any

from pepo.contracts import rpc
from pepo.contracts.automations import EVENT_KINDS
from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method

from . import params as prm
from . import schedule as sch
from .service import AutomationManager

SERVICE = "automations"
SHOW_RUNS = 20


async def setup(daemon: DaemonContext) -> None:
    mgr = AutomationManager(daemon)
    daemon.register_service(SERVICE, mgr)
    await mgr.start()


async def shutdown(daemon: DaemonContext) -> None:
    if daemon.has_service(SERVICE):
        await daemon.service(SERVICE).stop()


def _mgr(cc: CallContext) -> AutomationManager:
    try:
        return cc.daemon.service(SERVICE)
    except KeyError:
        raise RpcError(ErrorCode.UNAVAILABLE, "automations are not running") from None


def _bot_id(cc: CallContext, ref: str | None) -> str | None:
    if not ref:
        return None
    if ref == "self":
        found = (
            cc.daemon.service("bots").bot_of_caller(cc.caller)
            if cc.daemon.has_service("bots")
            else None
        )
        if found is None:
            raise RpcError(ErrorCode.INVALID_PARAMS, "which bot? pass --bot <name>")
        return str(found[0].id)
    if not cc.daemon.has_service("bots"):
        raise RpcError(ErrorCode.UNAVAILABLE, "bots are not running")
    return str(cc.daemon.service("bots").get_bot(ref).id)


def _writable(cc: CallContext, mgr: AutomationManager, automation_id: str) -> Any:
    actor = prm.actor_of(cc.daemon, cc)
    a = mgr.store.get(automation_id)
    prm.check_actor_may_edit(actor, a)
    return a


def detail(mgr: AutomationManager, a: Any) -> rpc.AutomationDetail:
    kind = "rrule" if a.rrule else "cron" if a.cron else None
    text = sch.describe(kind, a.rrule or a.cron, a.timezone)
    if text is None and a.once is not None:
        text = "Once, on its first event" + (" or at its deadline" if a.once.by else "")
    elif text is None and a.on:
        text = "On events"
    return rpc.AutomationDetail(
        automation=a,
        runs=mgr.store.runs_of(a.id, limit=SHOW_RUNS),
        schedule_text=text,
        results_text=prm.results_text(a),
    )


@rpc_method("automations.list")
async def automations_list(cc: CallContext, p: rpc.AutomationListParams) -> Any:
    mgr = _mgr(cc)
    return rpc.AutomationList(
        automations=mgr.store.list(bot_id=_bot_id(cc, p.bot), include_disabled=p.include_disabled)
    )


@rpc_method("automations.show")
async def automations_show(cc: CallContext, p: rpc.AutomationRef) -> Any:
    mgr = _mgr(cc)
    return detail(mgr, mgr.store.get(p.id))


@rpc_method("automations.create")
async def automations_create(cc: CallContext, p: rpc.AutomationCreateParams) -> Any:
    mgr = _mgr(cc)
    actor = prm.actor_of(cc.daemon, cc)
    a = prm.build_create(cc.daemon, actor, p, now_ms())
    return mgr.store.insert(a)


@rpc_method("automations.edit")
async def automations_edit(cc: CallContext, p: rpc.AutomationEditParams) -> Any:
    mgr = _mgr(cc)
    a = _writable(cc, mgr, p.id)
    return mgr.store.save(prm.apply_edit(cc.daemon, a, p, now_ms()))


@rpc_method("automations.remove")
async def automations_remove(cc: CallContext, p: rpc.AutomationRef) -> Any:
    mgr = _mgr(cc)
    _writable(cc, mgr, p.id)
    mgr.remove(p.id)
    return rpc.Ok()


@rpc_method("automations.run")
async def automations_run(cc: CallContext, p: rpc.AutomationRef) -> Any:
    mgr = _mgr(cc)
    _writable(cc, mgr, p.id)
    return await mgr.run_now(p.id)


@rpc_method("automations.cancel-run")
async def automations_cancel_run(cc: CallContext, p: rpc.AutomationRunRef) -> Any:
    mgr = _mgr(cc)
    run = mgr.store.run(p.run_id)
    _writable(cc, mgr, run.automation_id)
    return mgr.cancel_run(p.run_id)


@rpc_method("automations.runs")
async def automations_runs(cc: CallContext, p: rpc.AutomationRunsParams) -> Any:
    mgr = _mgr(cc)
    return rpc.AutomationRunList(
        runs=mgr.store.query_runs(
            automation_id=p.automation_id,
            bot_id=_bot_id(cc, p.bot),
            statuses=p.status,
            limit=p.limit,
            before=p.before,
        )
    )


@rpc_method("automations.trigger-options")
async def automations_trigger_options(cc: CallContext, p: rpc.Empty) -> Any:
    """Every source's events; sources with a connected connector first."""
    connected: list[str] = []
    if cc.daemon.has_service("connectors"):
        try:
            for st in cc.daemon.service("connectors").statuses():
                if st.state == "connected" and st.kind not in connected:
                    connected.append(st.kind)
        except Exception:
            connected = []
    order = [k for k in connected if k in EVENT_KINDS] + [
        k for k in EVENT_KINDS if k not in connected
    ]
    return rpc.TriggerOptions(sources={k: list(EVENT_KINDS[k]) for k in order})
