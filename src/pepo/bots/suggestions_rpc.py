"""bot.suggest and bot.suggestion.* handlers (v2.3, lane N). Loaded through pepo.bots.rpc.

- bot.suggest: from a Look around chat (kind "look", still open) as that bot, or from the owner
  with `bot` (orca lets only a look suggest: tmp/orca/src/main/bots/bot-look-around-state.ts:
  77-84,163-166; pepo lets the owner add one by hand too). Anyone else is refused.
- bot.suggestion.list: the owner (every bot) or a bot's own chat (its own).
- bot.suggestion.start: owner only. The suggestion's `ask` goes to the bot's Home Chat as the
  owner wrote it (orca: "The message Start puts in the bot's message box",
  tmp/orca/src/shared/bots/bot-look-around.ts:125-126), then it is marked started.
- bot.suggestion.dismiss: owner only.
"""

from __future__ import annotations

from typing import Any

from pepo.contracts import rpc
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method

from .display import pepo_display
from .look_around import LOOK_KIND
from .suggestions import REFUSALS, SuggestionStore

SERVICE = "bots.suggestions"


async def setup(daemon: DaemonContext) -> None:
    daemon.register_service(SERVICE, SuggestionStore(daemon))


def store(daemon: Any) -> SuggestionStore:
    try:
        return daemon.service(SERVICE)
    except KeyError:
        raise RpcError(ErrorCode.UNAVAILABLE, "suggestions not running") from None


def _owner_only(cc: CallContext, what: str) -> None:
    if not cc.is_owner:
        raise RpcError(
            ErrorCode.REFUSED,
            f"only the owner can {what}",
            {"code": "not_owner", "caller": cc.caller},
        )


@rpc_method("bot.suggest")
async def bot_suggest(cc: CallContext, p: rpc.SuggestParams) -> Any:
    bots = cc.daemon.service("bots")
    run: str | None = None
    if cc.is_owner:
        if not p.bot:
            raise RpcError(ErrorCode.INVALID_PARAMS, "which bot? pass --bot <name>")
        bot = bots.get_bot(p.bot)
    else:
        found = bots.bot_of_caller(cc.caller)
        if found is None or found[1].kind != LOOK_KIND or found[1].closed_at is not None:
            raise RpcError(ErrorCode.REFUSED, REFUSALS["not_a_look"], {"code": "not_a_look"})
        bot, bc = found
        if p.bot and p.bot != "self":
            other = bots.ctl.find(p.bot)
            if other is None or other.id != bot.id:
                raise RpcError(
                    ErrorCode.REFUSED,
                    f"you are {bot.name}; a bot suggests only for itself",
                    {"code": "not_self"},
                )
        run = bc.id
    return store(cc.daemon).suggest(
        bot.id, title=p.title, ask=p.ask, why=p.why, link=p.link, run=run
    )


@rpc_method("bot.suggestion.list")
async def suggestion_list(cc: CallContext, p: rpc.SuggestionListParams) -> Any:
    bots = cc.daemon.service("bots")
    bot_id = bots.get_bot(p.bot).id if p.bot and p.bot != "self" else None
    if not cc.is_owner:
        found = bots.bot_of_caller(cc.caller)
        if found is None:
            _owner_only(cc, "list suggestions")
        if bot_id is not None and bot_id != found[0].id:
            raise RpcError(
                ErrorCode.REFUSED, "a bot sees only its own suggestions", {"code": "not_self"}
            )
        bot_id = found[0].id
    st = store(cc.daemon)
    looked = st.looked_at()
    if bot_id is not None:
        looked = {k: v for k, v in looked.items() if k == bot_id}
    return rpc.SuggestionList(suggestions=st.list(bot_id, p.status, p.limit), looked_at=looked)


@rpc_method("bot.suggestion.start")
async def suggestion_start(cc: CallContext, p: rpc.SuggestionRef) -> Any:
    _owner_only(cc, "start a suggestion")
    st = store(cc.daemon)
    s = st.get(p.id)
    if s is None:
        raise RpcError(ErrorCode.NOT_FOUND, f"no suggestion {p.id}", {"id": p.id})
    if s.status != "new":
        raise RpcError(ErrorCode.BAD_STATE, f"already {s.status}", {"code": f"already_{s.status}"})
    # Sent first: a paused bot refuses, and the suggestion stays to start later.
    await cc.daemon.service("bots").wake(
        s.bot_id, s.ask, author="owner", display=pepo_display("suggestion", s.title, s.ask)
    )
    return st.resolve(s.id, "started")


@rpc_method("bot.suggestion.dismiss")
async def suggestion_dismiss(cc: CallContext, p: rpc.SuggestionRef) -> Any:
    _owner_only(cc, "dismiss a suggestion")
    return store(cc.daemon).resolve(p.id, "dismissed")
