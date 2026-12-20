"""Domain module for notify: registers service('notify') (a pepo.notify.Notifier) and, v2.9,
notify.test (Settings > Notifications "Send test notification", docs/08 section 4).

Other lanes normally go through service('attention').record(..., notify=True) instead of calling
this directly.
"""

from __future__ import annotations

from typing import Any

from pepo.contracts import rpc
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method

from . import Notifier, desktop


async def setup(daemon: DaemonContext) -> None:
    if not daemon.has_service("notify"):
        daemon.register_service("notify", Notifier())


async def shutdown(daemon: DaemonContext) -> None:
    if daemon.has_service("notify"):
        await daemon.service("notify").drain()


@rpc_method("notify.test")
async def notify_test(cc: CallContext, p: rpc.Empty) -> Any:
    # orca NotificationsPane "Send test notification"; the person's button only
    if not cc.is_person:
        raise RpcError(
            ErrorCode.REFUSED, "only a person in pepo's app can send a test notification"
        )
    from .policy import notification_settings

    # the sound the page shows, so "Send test notification" is what the next one will be
    if not await desktop("pepo", "Test notification", notification_settings(cc.daemon).sound):
        raise RpcError(ErrorCode.UNAVAILABLE, "the notification could not be shown")
    return rpc.Ok()
