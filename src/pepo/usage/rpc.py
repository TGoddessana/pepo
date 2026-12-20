"""usage.* handlers, service('usage') (contracts v2.13, docs/11 section 2)."""

from __future__ import annotations

from typing import Any

from pepo.contracts import p5_data as c
from pepo.contracts import r2_data as r2
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method

from . import polling
from .service import UsageService
from .statusline import cleanup_stamps


async def setup(daemon: DaemonContext) -> None:
    svc = UsageService(daemon)
    daemon.register_service("usage", svc)
    daemon.add_listener(["agent.status"], svc.on_agent_status)
    daemon.add_listener(["workspace.updated"], svc.on_workspace_updated)
    daemon.add_listener(["accounts.changed"], svc.on_accounts_changed)
    cleanup_stamps(daemon.paths)
    if daemon.has_service("accounts"):
        # automatic account switching acts on each new plan usage reading
        on_reading = daemon.service("accounts").auto.on_reading
        if on_reading not in svc.on_limits:
            svc.on_limits.append(on_reading)
    # usage polling runs on its own clock; in a sandbox home (tests) only when a stand-in
    # server is named, so no test ever asks a real provider
    if any(polling.url_for(p) for p in polling.POLLED):
        svc.poller.start()


async def shutdown(daemon: DaemonContext) -> None:
    if daemon.has_service("usage"):
        daemon.service("usage").shutdown()


def _svc(cc: CallContext) -> UsageService:
    try:
        return cc.daemon.service("usage")
    except KeyError:
        raise RpcError(ErrorCode.UNAVAILABLE, "usage service not running") from None


@rpc_method("usage.summary")
async def usage_summary(cc: CallContext, p: c.UsageQuery) -> Any:
    svc = _svc(cc)
    svc.refresh_if_stale()
    return svc.snapshot(p)


@rpc_method("usage.refresh")
async def usage_refresh(cc: CallContext, p: c.UsageRefreshParams) -> Any:
    return c.UsageScanStates(scan=await _svc(cc).refresh(p.provider, p.force))


@rpc_method("usage.set-enabled")
async def usage_set_enabled(cc: CallContext, p: c.UsageEnableParams) -> Any:
    if not cc.is_owner:
        # it decides which of the person's records pepo reads
        raise RpcError(ErrorCode.REFUSED, "only the owner can turn usage tracking on or off")
    return c.UsageScanStates(scan=await _svc(cc).set_enabled(p.provider, p.enabled))


@rpc_method("usage.stats")
async def usage_stats(cc: CallContext, p: c.Nothing) -> Any:
    return _svc(cc).stats()


@rpc_method("usage.limits")
async def usage_limits(cc: CallContext, p: c.Nothing) -> Any:
    return await _svc(cc).limits()


@rpc_method("usage.report-limits")
async def usage_report_limits(cc: CallContext, p: c.LimitsReportParams) -> Any:
    _svc(cc).report_limits(p)
    return c.Done()


def _polling_state(svc: UsageService) -> r2.UsagePollingState:
    from pepo.settings import read_settings

    return r2.UsagePollingState(
        claude_enabled=read_settings(svc.daemon.paths).claude_oauth_usage_enabled,
        interval_ms=polling.POLL_MS,
        # the providers asked now: not Claude with its switch off, not an agent that is Off
        providers=[p for p in polling.POLLED if svc.poller.enabled(p)],
        can_ask=any(polling.url_for(p) for p in polling.POLLED),
    )


@rpc_method("usage.poll-limits")
async def usage_poll_limits(cc: CallContext, p: r2.LimitsPollParams) -> Any:
    if not cc.is_owner:
        # it reads each account's own sign-in for the request
        raise RpcError(ErrorCode.REFUSED, "only the owner can refresh plan usage")
    if p.provider not in (None, "all", *polling.POLLED):
        raise RpcError(ErrorCode.INVALID_PARAMS, f"pepo cannot ask {p.provider} for plan usage")
    return await _svc(cc).poll_limits(p.provider, p.force)


@rpc_method("usage.polling")
async def usage_polling(cc: CallContext, p: c.Nothing) -> Any:
    return _polling_state(_svc(cc))


@rpc_method("usage.set-polling")
async def usage_set_polling(cc: CallContext, p: r2.UsagePollingParams) -> Any:
    if not cc.is_owner:
        raise RpcError(ErrorCode.REFUSED, "only the owner can turn usage polling on or off")
    from pepo.contracts import rpc
    from pepo.settings import read_settings, update_settings

    svc = _svc(cc)
    try:
        update_settings(svc.daemon.paths, {"claude_oauth_usage_enabled": p.enabled})
    except (OSError, ValueError) as e:
        raise RpcError(ErrorCode.BAD_STATE, f"settings.json was not changed: {e}") from None
    svc.daemon.publish(
        "settings.changed",
        rpc.SettingsChangedEvent(
            settings=read_settings(svc.daemon.paths), changed=["claude_oauth_usage_enabled"]
        ),
    )
    if p.enabled:
        svc.poller.attempts = {k: v for k, v in svc.poller.attempts.items() if k[0] != "claude"}
    return _polling_state(svc)
