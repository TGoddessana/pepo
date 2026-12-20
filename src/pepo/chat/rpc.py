"""chat.* handlers and service('chat') (lane E). See pepo.chat.service for the decisions."""

from __future__ import annotations

from typing import Any

from pepo.contracts import rpc
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method

from .service import ChatManager


async def setup(daemon: DaemonContext) -> None:
    mgr = ChatManager(daemon)
    mgr.recover()
    daemon.register_service("chat", mgr)
    mgr.start_reaper()
    if daemon.has_service("attention"):  # set up before us (SETUP_ORDER)
        daemon.service("attention").add_source("chat", mgr.needs_you)


async def shutdown(daemon: DaemonContext) -> None:
    if daemon.has_service("chat"):
        await daemon.service("chat").shutdown()


def _mgr(cc: CallContext) -> ChatManager:
    try:
        return cc.daemon.service("chat")
    except KeyError:
        raise RpcError(ErrorCode.UNAVAILABLE, "chat service not running") from None


def _owner_only(cc: CallContext, what: str) -> None:
    # A chat's own process must not approve its own tool calls through the socket.
    if not cc.is_owner:
        raise RpcError(ErrorCode.REFUSED, f"only the owner can {what}", {"caller": cc.caller})


def _is_worker(cc: CallContext, chat_id: str) -> bool:
    """A worker's own chat, or a borrowed one (worker-start --terminal chat:<id>) at work."""
    if _mgr(cc).get(chat_id).owner == "worker":
        return True
    q = "SELECT 1 FROM dispatch_contexts WHERE assignee_handle=? AND status IN (%s) LIMIT 1"
    return (
        cc.daemon.store.conn.execute(q % "'pending','dispatched'", (f"chat:{chat_id}",)).fetchone()
        is not None
    )


@rpc_method("chat.start")
async def chat_start(cc: CallContext, p: rpc.ChatStartParams) -> Any:
    return await _mgr(cc).start(
        cwd=p.cwd,
        agent=p.agent,
        title=p.title,
        model=p.model,
        permission_mode=p.permission_mode,
        system_prompt=p.system_prompt,
        prompt=p.prompt,
        resume=p.resume,
    )


@rpc_method("chat.send")
async def chat_send(cc: CallContext, p: rpc.ChatSendParams) -> Any:
    await _mgr(cc).send(p.chat_id, p.text, p.author)
    return rpc.Ok()


@rpc_method("chat.interrupt")
async def chat_interrupt(cc: CallContext, p: rpc.ChatRef) -> Any:
    await _mgr(cc).interrupt(p.chat_id)
    return rpc.Ok()


@rpc_method("chat.history")
async def chat_history(cc: CallContext, p: rpc.ChatHistoryParams) -> Any:
    return _mgr(cc).history(p.chat_id, p.after_seq, p.limit)


@rpc_method("chat.permission.respond")
async def chat_permission_respond(cc: CallContext, p: rpc.PermissionRespondParams) -> Any:
    _owner_only(cc, "answer permission requests")
    # "owner" also covers a CLI call without a token, which an agent can make: an allow from there
    # would go around coordinator_approvals (docs/07 section 4).
    if p.decision.decision != "deny" and not cc.is_person and _is_worker(cc, p.chat_id):
        raise RpcError(ErrorCode.REFUSED, "only a person in pepo's app can allow a worker's prompt")
    await _mgr(cc).respond_permission(p.chat_id, p.request_id, p.decision)
    return rpc.Ok()


@rpc_method("chat.question.answer")
async def chat_question_answer(cc: CallContext, p: rpc.QuestionAnswerParams) -> Any:
    _owner_only(cc, "answer questions")
    if not cc.is_person and _is_worker(cc, p.chat_id):
        raise RpcError(
            ErrorCode.REFUSED, "only a person in pepo's app can answer a worker's question card"
        )
    await _mgr(cc).answer_question(p.chat_id, p.request_id, p.answers)
    return rpc.Ok()
