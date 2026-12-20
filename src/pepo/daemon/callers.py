"""Caller binding for system.hello.

A process the daemon launches (agent terminal, chat session, bot chat) gets PEPO_CALLER and a random
PEPO_CALLER_TOKEN; the client sends both on hello and the daemon checks the token against the
store before it trusts the identity for bot.* / orchestration.* writes.
orca passes the caller's handle from the process env (orca: tmp/orca/src/cli/bots/bot.ts:151,
ORCA_TERMINAL_HANDLE) without a secret; the token check is pepo's addition (contracts v1).
"""

from __future__ import annotations

import hmac

from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import Store

OWNER = "owner"


def _tokens(store: Store, caller: str) -> list[str]:
    kind, _, ref = caller.partition(":")
    if not ref:
        return []
    if kind == "terminal":
        sql = (
            "SELECT caller_token FROM agent_sessions "
            "WHERE terminal_id=? AND caller_token IS NOT NULL"
        )
    elif kind == "chat":
        sql = "SELECT caller_token FROM chat_sessions WHERE id=? AND caller_token IS NOT NULL"
    elif kind == "bot-chat":
        sql = (
            "SELECT cs.caller_token FROM bot_chats bc "
            "JOIN chat_sessions cs ON cs.id = bc.chat_session_id "
            "WHERE bc.id=? AND cs.caller_token IS NOT NULL"
        )
    else:
        return []
    return [r[0] for r in store.conn.execute(sql, (ref,)).fetchall() if r[0]]


def verify_caller(store: Store, caller: str | None, token: str | None) -> str:
    """Return the bound caller, or raise RpcError(REFUSED)."""
    if caller is None or caller == OWNER:
        # The socket is 0600: whoever connects is the user. "owner" needs no token.
        return OWNER
    if not token:
        raise RpcError(ErrorCode.REFUSED, f"caller {caller!r} needs a token", {"caller": caller})
    candidates = _tokens(store, caller)
    if not any(hmac.compare_digest(token.encode(), t.encode()) for t in candidates):
        raise RpcError(ErrorCode.REFUSED, f"bad token for caller {caller!r}", {"caller": caller})
    return caller
