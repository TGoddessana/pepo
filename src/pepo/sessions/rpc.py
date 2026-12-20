"""sessions.* handlers, service('sessions') (contracts v2.13, docs/11 section 3)."""

from __future__ import annotations

from typing import Any

from pepo.contracts import p5_data as c
from pepo.contracts import r2_data as r2
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method

from .service import SessionService


async def setup(daemon: DaemonContext) -> None:
    daemon.register_service("sessions", SessionService(daemon))


async def shutdown(daemon: DaemonContext) -> None:
    if daemon.has_service("sessions"):
        daemon.service("sessions").shutdown()


def _svc(cc: CallContext) -> SessionService:
    try:
        return cc.daemon.service("sessions")
    except KeyError:
        raise RpcError(ErrorCode.UNAVAILABLE, "sessions service not running") from None


def _owner(cc: CallContext, what: str) -> SessionService:
    if not cc.is_owner:
        raise RpcError(ErrorCode.REFUSED, f"only the owner can {what}")
    return _svc(cc)


@rpc_method("sessions.list")
async def sessions_list(cc: CallContext, p: c.SessionListParams) -> Any:
    svc = _svc(cc)
    if p.refresh:
        await svc.scan()
    else:
        svc.scan_if_stale()
    return svc.list(p)


@rpc_method("sessions.search")
async def sessions_search(cc: CallContext, p: c.SessionSearchParams) -> Any:
    svc = _svc(cc)
    svc.scan_if_stale()
    return svc.search(p)


@rpc_method("sessions.show")
async def sessions_show(cc: CallContext, p: c.SessionShowParams) -> Any:
    return await _svc(cc).show(p)


@rpc_method("sessions.resume")
async def sessions_resume(cc: CallContext, p: c.SessionResumeParams) -> Any:
    # it starts an agent with the person's permission choice, like agent.launch from the owner
    return await _owner(cc, "resume a past session").resume(p)


@rpc_method("sessions.status")
async def sessions_status(cc: CallContext, p: c.Nothing) -> Any:
    return _svc(cc).status()


@rpc_method("sessions.set-search")
async def sessions_set_search(cc: CallContext, p: c.SessionSearchSetParams) -> Any:
    return await _owner(cc, "turn session search on or off").set_search(p)


@rpc_method("sessions.reindex")
async def sessions_reindex(cc: CallContext, p: c.Nothing) -> Any:
    return await _svc(cc).scan()


@rpc_method("sessions.clear-index")
async def sessions_clear_index(cc: CallContext, p: c.Nothing) -> Any:
    return await _owner(cc, "clear search data").clear_index()


@rpc_method("sessions.subagents")
async def sessions_subagents(cc: CallContext, p: r2.SessionSubagentsParams) -> Any:
    return await _svc(cc).subagents(p)


@rpc_method("sessions.delete")
async def sessions_delete(cc: CallContext, p: r2.SessionDeleteParams) -> Any:
    # it removes an agent's own record of a conversation: never something an agent may do
    return await _owner(cc, "delete a past session").delete(p)
