"""bot.* handlers of lane F (bot core) and service('bots'). Loaded through pepo.bots.rpc.

Who may do what (CallContext.caller):
- reads (bot.list, bot.get): anyone connected;
- bot.create, bot.pause, bot.delete: the owner only. A bot proposes a new bot to its owner instead
  (orca: tmp/orca/src/cli/specs/bot.ts:13-41, `bot create --offer`);
- bot.update, bot.chat.open: the owner, or a bot for itself;
- bot.chat.send: the owner into any bot chat; a bot only into another of its own chats (orca:
  tmp/orca/src/main/bots/bot-request-policy.ts:109-121, "You are already in that chat");
- bot.reply: a bot chat only, as that bot.
A bot may only act as itself: any write naming another bot from a bot chat is refused.
"""

from __future__ import annotations

from typing import Any

from pepo.contracts import rpc
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method

from .core_service import BotCoreService


async def setup(daemon: DaemonContext) -> None:
    svc = BotCoreService(daemon)
    daemon.register_service("bots", svc)
    if daemon.has_service("chat"):
        svc.chat_service()  # hooks on_turn_end now, so queued messages go after a restart too


def _svc(cc: CallContext) -> BotCoreService:
    try:
        return cc.daemon.service("bots")
    except KeyError:
        raise RpcError(ErrorCode.UNAVAILABLE, "bots service not running") from None


def _owner_only(cc: CallContext, what: str) -> None:
    if not cc.is_owner:
        raise RpcError(
            ErrorCode.REFUSED,
            f"only the owner can {what}",
            {"code": "not_owner", "caller": cc.caller},
        )


SELF = "self"


def _resolve(svc: BotCoreService, cc: CallContext, ref: str) -> Any:
    """A bot by id or name; "self" is the calling bot (`pepo bot ...` run from its chat)."""
    if ref == SELF and svc.ctl.find(SELF) is None:
        found = svc.bot_of_caller(cc.caller)
        if found is None:
            raise RpcError(ErrorCode.INVALID_PARAMS, "which bot? pass --bot <name>")
        return found[0]
    return svc.get_bot(ref)


def _as_itself(svc: BotCoreService, cc: CallContext, ref: str) -> Any:
    """The target bot; from a bot chat it must be the calling bot."""
    acting = svc.acting_bot(cc)
    bot = _resolve(svc, cc, ref)
    if acting is not None and acting.id != bot.id:
        raise RpcError(
            ErrorCode.REFUSED,
            f"you are {acting.name}; a bot acts only as itself",
            {"code": "not_self", "bot": acting.id},
        )
    return bot


@rpc_method("bot.create")
async def bot_create(cc: CallContext, p: rpc.BotCreateParams) -> Any:
    _owner_only(cc, "create a bot; tell your owner which bot you would make and why")
    return await _svc(cc).ctl.create(
        name=p.name,
        soul=p.soul,
        agent=p.agent,
        model=p.model,
        permission_mode=p.permission_mode,
        template=p.template,
        purpose=p.purpose,
    )


@rpc_method("bot.list")
async def bot_list(cc: CallContext, p: rpc.Empty) -> Any:
    return rpc.BotList(bots=_svc(cc).list_bots())


@rpc_method("bot.get")
async def bot_get(cc: CallContext, p: rpc.BotRef) -> Any:
    svc = _svc(cc)
    bot = _resolve(svc, cc, p.bot)
    chats = svc.ctl.chats(bot.id)
    needs, working = svc.ctl.counts(bot.id)
    # chat_status: the sidebar shows a running turn after a TUI restart
    status = {c.chat_session_id: svc.status_of(c.chat_session_id) for c in chats if not c.closed_at}
    return rpc.dump(
        rpc.BotDetail(bot=bot, chats=chats, needs_you=needs, working=working, chat_status=status)
    )


@rpc_method("bot.update")
async def bot_update(cc: CallContext, p: rpc.BotUpdateParams) -> Any:
    svc = _svc(cc)
    bot = _as_itself(svc, cc, p.bot)
    if not cc.is_owner and (
        p.name is not None
        or p.permission_mode is not None
        or p.stale_days is not None
        or p.members is not None
        or p.look_around is not None
        or p.tidy_up is not None
    ):
        # A bot may pick its own model (orca's `bot set --model`, tmp/orca/src/cli/specs/bot.ts:
        # 55-62), never its name, its permissions, who may ask it or how its owner's Items view
        # ages.
        _owner_only(
            cc,
            "rename a bot or change its permission mode, members, stale days, Look around or "
            "Tidy up",
        )
    return await svc.ctl.update(
        bot.id,
        name=p.name,
        model=p.model,
        permission_mode=p.permission_mode,
        stale_days=p.stale_days,
        members=p.members,
        look_around=p.look_around,  # v2.3: partial, see look_around.patch_look_around
        tidy_up=p.tidy_up,
    )


@rpc_method("bot.pause")
async def bot_pause(cc: CallContext, p: rpc.BotPauseParams) -> Any:
    _owner_only(cc, "pause or resume a bot")
    return await _svc(cc).set_paused(p.bot, p.paused)


@rpc_method("bot.delete")
async def bot_delete(cc: CallContext, p: rpc.BotDeleteParams) -> Any:
    _owner_only(cc, "delete a bot")
    # The home folder stays unless purge (orca's deleteFolder).
    await _svc(cc).delete(p.bot, delete_folder=p.purge)
    return rpc.Ok()


@rpc_method("bot.chat.open")
async def bot_chat_open(cc: CallContext, p: rpc.BotChatOpenParams) -> Any:
    svc = _svc(cc)
    bot = _as_itself(svc, cc, p.bot)
    bc = await svc.ensure_chat(bot.id, kind=p.kind, title=p.title)
    chat = svc.ctl.chat_session(bc.chat_session_id)
    if chat is None:
        raise RpcError(ErrorCode.NOT_FOUND, f"chat session {bc.chat_session_id} is gone")
    return rpc.BotChatOpened(bot_chat=bc, chat=chat)


@rpc_method("bot.kickoff")
async def bot_kickoff(cc: CallContext, p: rpc.BotRef) -> Any:
    _owner_only(cc, "start a new bot's first chat")
    svc = _svc(cc)
    bc = await svc.kickoff(p.bot)
    chat = svc.ctl.chat_session(bc.chat_session_id)
    if chat is None:
        raise RpcError(ErrorCode.NOT_FOUND, f"chat session {bc.chat_session_id} is gone")
    return rpc.BotChatOpened(bot_chat=bc, chat=chat)


@rpc_method("bot.chat.send")
async def bot_chat_send(cc: CallContext, p: rpc.BotChatSendParams) -> Any:
    svc = _svc(cc)
    bc = svc.ctl.bot_chat(p.bot_chat_id)
    if bc is None:
        raise RpcError(ErrorCode.NOT_FOUND, f"no bot chat {p.bot_chat_id}")
    if not p.text.strip():
        raise RpcError(ErrorCode.INVALID_PARAMS, "Missing --text")
    acting = svc.acting_bot(cc)
    author = "owner"
    if acting is not None:
        if acting.id != bc.bot_id:
            raise RpcError(
                ErrorCode.REFUSED,
                "another bot's chats take requests through "
                "`pepo orchestration send --to bot:<name>`",
                {"code": "not_self"},
            )
        found = svc.bot_of_caller(cc.caller)
        if found is not None and found[1].id == bc.id:
            raise RpcError(
                ErrorCode.REFUSED,
                "You are already in that chat; nothing was sent. Do the work here.",
                {"code": "bot_self"},
            )
        author = acting.name
    await svc.send_to_chat(bc.id, p.text, author)
    return rpc.Ok()


@rpc_method("bot.reply")
async def bot_reply(cc: CallContext, p: rpc.BotReplyParams) -> Any:
    _, posted_to = await _svc(cc).reply(cc.caller, p.text, p.files)
    return rpc.BotReplied(posted_to=posted_to)
