"""Domain module for attention: service('attention') and needs_you.* / activity.* handlers."""

from __future__ import annotations

from pepo.contracts.rpc import (
    ActivityList,
    ActivityListParams,
    ActivityReadParams,
    Empty,
    NeedsYouList,
    Ok,
)
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method

from . import Attention


async def setup(daemon: DaemonContext) -> None:
    if not daemon.has_service("attention"):
        daemon.register_service("attention", Attention(daemon))
    # Sources registered so far (or none): compute once so the badge starts right.
    daemon.service("attention").changed()


async def shutdown(daemon: DaemonContext) -> None:
    if daemon.has_service("attention"):
        daemon.service("attention").close()


def _att(cc: CallContext) -> Attention:
    return cc.daemon.service("attention")


@rpc_method("needs_you.list")
async def needs_you_list(cc: CallContext, p: Empty) -> NeedsYouList:
    return NeedsYouList(entries=_att(cc).entries)


@rpc_method("activity.list")
async def activity_list(cc: CallContext, p: ActivityListParams) -> ActivityList:
    return ActivityList(
        entries=_att(cc).list_activity(kind=p.kind, unread_only=p.unread_only, limit=p.limit)
    )


@rpc_method("activity.read")
async def activity_read(cc: CallContext, p: ActivityReadParams) -> Ok:
    _att(cc).mark_read(p.ids)
    return Ok()
