"""Which workers belong to a bot: a bot's chat starts the lineage, and every worker under it, at any
depth, stays in it. Those workers start as chats (docs/07 section 1) and may run plain `pepo`
commands quietly (pepo.chat.auto_allow), so this module imports nothing.

orca stamps the lineage on the Dispatch row
(tmp/orca/src/main/runtime/rpc/methods/orchestration/worker/start/worker-chat-lineage.ts:17-40);
pepo reads it back from the rows it already has: creator_handle, retry_of, follow_up_of.
"""

from __future__ import annotations

import sqlite3
from typing import Any


def in_bot_lineage(conn: sqlite3.Connection, handle: str | None, *earlier: str | None) -> bool:
    """Whether a worker that `handle` starts now belongs to a bot. earlier: the Dispatch it retries
    or follows up; a retry or follow-up stays in its lineage, whoever asks for it
    (worker-chat-lineage.ts:33-38)."""
    seen: set[str] = set()
    if any(_dispatch_in_lineage(conn, did, seen) for did in earlier if did):
        return True
    return _handle_in_lineage(conn, handle, None, seen)


def _handle_in_lineage(
    conn: sqlite3.Connection, handle: str | None, before: int | None, seen: set[str]
) -> bool:
    kind, _, ref = (handle or "").partition(":")
    if kind in ("bot", "bot-chat"):
        return True
    if kind not in ("terminal", "chat") or not ref:
        return False
    if kind == "chat" and _one(conn, "SELECT 1 FROM bot_chats WHERE chat_session_id=?", ref):
        return True
    q = "SELECT id FROM dispatch_contexts WHERE assignee_handle=?"
    args: list[Any] = [handle]
    if before is not None:  # an ancestor: the work it had when it started the child
        q += " AND created_at<=?"
        args.append(before)
    elif kind == "terminal":
        # a borrowed terminal is the user's again once its Dispatch ends (orca: dispatch-depth.ts:155)
        q += " AND status IN ('pending','dispatched')"
    q += " ORDER BY status IN ('pending','dispatched') DESC, created_at DESC LIMIT 1"
    row = _one(conn, q, *args)
    return row is not None and _dispatch_in_lineage(conn, row[0], seen)


def _dispatch_in_lineage(conn: sqlite3.Connection, dispatch_id: str, seen: set[str]) -> bool:
    if dispatch_id in seen:
        return False
    seen.add(dispatch_id)
    d = _one(
        conn,
        "SELECT creator_handle, retry_of, follow_up_of, created_at FROM dispatch_contexts"
        " WHERE id=?",
        dispatch_id,
    )
    if d is None:
        return False
    if any(_dispatch_in_lineage(conn, e, seen) for e in (d["retry_of"], d["follow_up_of"]) if e):
        return True
    return _handle_in_lineage(conn, d["creator_handle"], d["created_at"], seen)


def _one(conn: sqlite3.Connection, sql: str, *args: Any) -> sqlite3.Row | None:
    return conn.execute(sql, args).fetchone()
