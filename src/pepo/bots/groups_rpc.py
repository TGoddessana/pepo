"""bot.group.* handlers (lane H). Chained from pepo/bots/rpc.py after core (lane F) and items (G).

Writes (create, post, stop, member changes) are the owner's: a bot speaks in a room only through
its own turns (its final reply), as in orca, where rooms are driven from the app.
"""

from __future__ import annotations

from pepo.contracts.models import BotGroup
from pepo.contracts.rpc import (
    Empty,
    ErrorCode,
    GroupCreateParams,
    GroupList,
    GroupMembers,
    GroupMembersParams,
    GroupPosted,
    GroupPostParams,
    GroupStopParams,
    Ok,
    RpcError,
)
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method

from .groups import SERVICE, GroupRuntime


async def setup(daemon: DaemonContext) -> None:
    rt = GroupRuntime(daemon)
    rt.db.reset_turns()
    rt.hook()
    daemon.register_service(SERVICE, rt)


async def shutdown(daemon: DaemonContext) -> None:
    if daemon.has_service(SERVICE):
        await daemon.service(SERVICE).close()


def _rt(cc: CallContext) -> GroupRuntime:
    if not cc.daemon.has_service(SERVICE):
        raise RpcError(ErrorCode.UNAVAILABLE, "bot groups are not set up")
    return cc.daemon.service(SERVICE)


def _owner(cc: CallContext) -> None:
    if not cc.is_owner:
        raise RpcError(ErrorCode.REFUSED, "only the owner can change a group room")


@rpc_method("bot.group.create")
async def group_create(cc: CallContext, p: GroupCreateParams) -> BotGroup:
    _owner(cc)
    return await _rt(cc).create(p.name, p.bots, p.reply_mode, p.default_bot)


@rpc_method("bot.group.post")
async def group_post(cc: CallContext, p: GroupPostParams) -> GroupPosted:
    _owner(cc)
    return await _rt(cc).post(p.group_id, p.text)


@rpc_method("bot.group.stop")
async def group_stop(cc: CallContext, p: GroupStopParams) -> Ok:
    """The whole room, or one member when `bot` is given (orca BotGroupStop.botId)."""
    _owner(cc)
    await _rt(cc).stop(p.group_id, p.bot)
    return Ok()


@rpc_method("bot.group.members")
async def group_members(cc: CallContext, p: GroupMembersParams) -> GroupMembers:
    if p.add or p.remove:
        _owner(cc)
    return await _rt(cc).members(p.group_id, p.add, p.remove)


@rpc_method("bot.group.list")
async def group_list(cc: CallContext, p: Empty) -> GroupList:
    return _rt(cc).list()
