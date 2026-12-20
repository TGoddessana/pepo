"""accounts.* handlers, service('accounts') (contracts v2.13, docs/11 section 4).

Every change is the owner's call: the person in pepo's app, or the person's own `pepo accounts`
in a shell. An agent pepo launched carries its caller identity and is refused, so it cannot move
itself or others to another account. Reading the list is open (it holds no secret).
"""

from __future__ import annotations

from typing import Any

from pepo.contracts import p5_data as c
from pepo.contracts import r2_data as r2
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method

from .service import AccountService


async def setup(daemon: DaemonContext) -> None:
    svc = AccountService(daemon)
    daemon.register_service("accounts", svc)
    daemon.add_listener(["agent.status"], svc.on_agent_status)
    # automatic switching reads plan usage as service('usage') stores it (it is set up after
    # accounts, so it is looked up when the first reading arrives)
    daemon.add_listener(["usage.updated"], lambda topic, data: _hook_usage(daemon, svc))
    try:
        svc.cleanup_pending()
    except Exception:  # never keep the daemon from starting
        import logging

        logging.getLogger("pepo.accounts").exception("pending sign-in cleanup failed")


async def shutdown(daemon: DaemonContext) -> None:
    if daemon.has_service("accounts"):
        daemon.service("accounts").shutdown()


def _hook_usage(daemon: DaemonContext, svc: AccountService) -> None:
    """Once: let the usage service tell accounts about each new reading."""
    if getattr(svc, "_usage_hooked", False) or not daemon.has_service("usage"):
        return
    usage = daemon.service("usage")
    listeners = getattr(usage, "on_limits", None)
    if listeners is not None and svc.auto.on_reading not in listeners:
        listeners.append(svc.auto.on_reading)
    svc._usage_hooked = True  # type: ignore[attr-defined]


def _svc(cc: CallContext) -> AccountService:
    try:
        return cc.daemon.service("accounts")
    except KeyError:
        raise RpcError(ErrorCode.UNAVAILABLE, "accounts service not running") from None


def _owner(cc: CallContext) -> AccountService:
    if not cc.is_owner:
        raise RpcError(ErrorCode.REFUSED, "only the owner can change AI provider accounts")
    return _svc(cc)


@rpc_method("accounts.list")
async def accounts_list(cc: CallContext, p: c.Nothing) -> Any:
    return _svc(cc).state()


@rpc_method("accounts.add")
async def accounts_add(cc: CallContext, p: c.AccountAddParams) -> Any:
    return await _owner(cc).begin(p.provider, p.account_id)


@rpc_method("accounts.finish")
async def accounts_finish(cc: CallContext, p: c.AccountRef) -> Any:
    return await _owner(cc).finish(p.provider, p.account_id)


@rpc_method("accounts.cancel")
async def accounts_cancel(cc: CallContext, p: c.AccountRef) -> Any:
    await _owner(cc).cancel(p.provider, p.account_id)
    return c.Done()


@rpc_method("accounts.select")
async def accounts_select(cc: CallContext, p: c.AccountSelectParams) -> Any:
    return await _owner(cc).select(p.provider, p.account_id, p.running)


@rpc_method("accounts.remove")
async def accounts_remove(cc: CallContext, p: c.AccountRef) -> Any:
    return await _owner(cc).remove(p.provider, p.account_id)


@rpc_method("accounts.rename")
async def accounts_rename(cc: CallContext, p: c.AccountRenameParams) -> Any:
    return _owner(cc).rename(p.provider, p.account_id, p.name)


@rpc_method("accounts.sessions")
async def accounts_sessions(cc: CallContext, p: c.AccountSessionsParams) -> Any:
    return c.AccountSessions(sessions=_svc(cc).other_sessions(p.provider))


@rpc_method("accounts.restart-sessions")
async def accounts_restart(cc: CallContext, p: c.AccountRestartParams) -> Any:
    return await _owner(cc).restart_sessions(p.provider, p.agent_session_ids)


@rpc_method("accounts.set-automatic")
async def accounts_set_automatic(cc: CallContext, p: r2.AccountAutomaticParams) -> Any:
    return _owner(cc).set_automatic(p.enabled, p.provider, p.order, p.paused)
