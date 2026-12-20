"""Shared base of service('orchestration'): constants, rows, identity, events, background tasks.

Every other module here is a mixin on OrchestratorCore, one per part of the work, so lanes can own
whole files (docs/07 section 7). service.Orchestrator puts them together."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from pepo.contracts.models import Dispatch, Message, Run, Task
from pepo.contracts.rpc import (
    DispatchChangedEvent,
    ErrorCode,
    OrchestrationSettings,
    RpcError,
)
from pepo.contracts.runtime import DaemonContext
from pepo.settings import orchestration_settings

from .backends.base import WorkerRef

if TYPE_CHECKING:
    from .backends import Backends

log = logging.getLogger("pepo.orchestration")

HANDLE_KINDS = ("terminal", "chat", "bot", "bot-chat", "dispatch", "run")
ACTIVE_DISPATCH = ("pending", "dispatched")
SETTLED_WORKER = ("failed", "succeeded", "stopped", "abandoned")
# A pointer typed into a terminal waits this long for the agent's turn to start before another
# pointer may be typed (the UserPromptSubmit hook clears it sooner).
POINTER_GRACE_S = 10.0
INBOX_LIMIT = 200
NOTE_MAX = 500  # orca: task-update --note (<= 500 chars)
# BotService.wake errors for a chat that is gone (not found) or closed (refused)
CHAT_GONE = (ErrorCode.NOT_FOUND, ErrorCode.REFUSED)
# mail from a worker that tells its coordinator where it stands (orca: OUTBOUND_REPORT_TYPES)
REPORT_TYPES = ("status", "question", "escalation", "worker_done", "merge_ready", "handoff")


def _json(v: Any) -> str | None:
    return None if v is None else json.dumps(v, ensure_ascii=False)


def _message(row: sqlite3.Row) -> Message:
    d = dict(row)
    d["payload"] = json.loads(d["payload"]) if d.get("payload") else None
    d["read"] = bool(d["read"])
    return Message.model_validate(d)


def _task(row: sqlite3.Row) -> Task:
    d = dict(row)
    d["deps"] = json.loads(d["deps"] or "[]")
    return Task.model_validate(d)


def _as_dict(data: BaseModel | dict[str, Any]) -> dict[str, Any]:
    return data.model_dump(mode="json") if isinstance(data, BaseModel) else data


def not_built(what: str) -> RpcError:
    return RpcError(ErrorCode.UNAVAILABLE, f"{what} is not available in this build")


class OrchestratorCore:
    def __init__(self, daemon: DaemonContext):
        self.daemon = daemon
        self.pointer_grace_s = POINTER_GRACE_S
        self._closed = False
        self._tasks: set[asyncio.Task[Any]] = set()
        self._awaiting: dict[str, float] = {}  # terminal id -> when a pointer was typed
        self._locks: dict[str, asyncio.Lock] = {}
        self._gates: dict[str, asyncio.Future[str]] = {}
        self._escalated: set[tuple[str, int]] = set()  # (dispatch id, agent state_at)
        self._turn_after: dict[str, int] = {}  # agent session -> newest message seq at turn start
        self._chat_hooked = False
        # set by service.Orchestrator: the backends need the whole service
        self.backends: Backends

    # ------------------------------------------------------------------ settings and agents

    @property
    def settings(self) -> OrchestrationSettings:
        """Read on each use, so a change applies to the next worker at once."""
        return orchestration_settings(self.daemon.paths)

    def ref_for_handle(self, handle: str) -> WorkerRef | None:
        """The agent behind a mailbox handle, also one that is no worker (a coordinator). A
        terminal with no agent gets agent "", which no backend can wake."""
        kind, _, ref = handle.partition(":")
        if kind not in ("terminal", "chat") or not ref:
            return None
        a = self.caller_agent(handle)
        d = self.worker_dispatch_of(handle)
        agent = a["agent"] if a is not None else ("claude" if kind == "chat" else "")
        return WorkerRef(
            handle=handle,
            agent=agent,
            mode="chat" if kind == "chat" else "terminal",
            dispatch_id=d["id"] if d is not None else None,
            terminal_id=ref if kind == "terminal" else None,
            chat_id=ref if kind == "chat" else None,
            agent_session_id=a["id"] if a is not None else None,
            worktree_id=a["worktree_id"] if a is not None else None,
            owns_terminal=bool(d["owns_terminal"]) if d is not None else False,
        )

    def ref_for_dispatch(self, dispatch_id: str) -> WorkerRef | None:
        """The agent of one Dispatch, or None before it has one."""
        d = self._dispatch_row(dispatch_id)
        if d is None or not d["assignee_handle"]:
            return None
        ref = self.ref_for_handle(d["assignee_handle"])
        if ref is None:
            return None
        return replace(
            ref,
            dispatch_id=dispatch_id,
            agent_session_id=d["agent_session_id"] or ref.agent_session_id,
            worktree_id=d["worktree_id"] or ref.worktree_id,
            owns_terminal=bool(d["owns_terminal"]),
        )

    @property
    def conn(self) -> sqlite3.Connection:
        return self.daemon.store.conn

    def _svc(self, name: str) -> Any | None:
        return self.daemon.service(name) if self.daemon.has_service(name) else None

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("orchestration task failed", exc_info=task.exception())

    async def idle(self) -> None:
        """Wait for scheduled deliveries and reports (tests)."""
        while self._tasks:
            await asyncio.sleep(0)  # finished tasks leave the set in their done callback
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
            await asyncio.sleep(0)  # finished tasks leave _tasks in a callback: let it run

    async def shutdown(self) -> None:
        self._closed = True
        for t in list(self._tasks):
            t.cancel()
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        for f in self._gates.values():
            if not f.done():
                f.cancel()

    def _publish_dispatch(self, dispatch_id: str) -> None:
        d = self.get_dispatch(dispatch_id)
        self.daemon.publish("orchestration.dispatch", DispatchChangedEvent(dispatch=d))

    def _lock(self, handle: str) -> asyncio.Lock:
        return self._locks.setdefault(handle, asyncio.Lock())

    def get_run(self, run_id: str) -> Run:
        row = self.conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"run not found: {run_id}")
        return Run.model_validate(dict(row))

    def get_task(self, task_id: str) -> Task:
        row = self.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"task not found: {task_id}")
        return _task(row)

    def _dispatch_row(self, dispatch_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT dc.*, wd.state AS worker_state, wd.worktree_id, wd.terminal_id,"
            " wd.agent_session_id, wd.chat_session_id, wd.last_error,"
            " wd.dispatch_id IS NOT NULL AS supervised, COALESCE(wd.host, 'local') AS host,"
            " COALESCE(wd.owns_terminal, 0) AS owns_terminal,"
            " COALESCE(wd.keep_open, 0) AS keep_open, wd.auto_close_at, wd.closed_at,"
            " wd.release_state, wd.start_options,"
            " a.agent AS agent, a.mode AS mode, t.title AS task_title"
            " FROM dispatch_contexts dc LEFT JOIN worker_dispatches wd ON wd.dispatch_id = dc.id"
            " LEFT JOIN agent_sessions a ON a.id = wd.agent_session_id"
            " LEFT JOIN tasks t ON t.id = dc.task_id"
            " WHERE dc.id=?",
            (dispatch_id,),
        ).fetchone()

    def get_dispatch(self, dispatch_id: str) -> Dispatch:
        row = self._dispatch_row(dispatch_id)
        if row is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"dispatch not found: {dispatch_id}")
        d = dict(row)
        d["worktree_name"] = self._worktree_name(d.get("worktree_id"))
        return Dispatch.model_validate(d)

    def list_dispatches(
        self,
        *,
        run_id: str | None = None,
        coordinators: list[str] | None = None,
        active_only: bool = False,
    ) -> list[Dispatch]:
        q = (
            "SELECT dc.id FROM dispatch_contexts dc"
            " LEFT JOIN worker_dispatches wd ON wd.dispatch_id = dc.id WHERE 1=1"
        )
        args: list[Any] = []
        if run_id:
            q += " AND dc.run_id=?"
            args.append(run_id)
        if coordinators is not None:
            if not coordinators:
                return []
            q += f" AND dc.creator_handle IN ({','.join('?' * len(coordinators))})"
            args += coordinators
        if active_only:
            q += " AND dc.status IN ('pending','dispatched')"
        q += " ORDER BY dc.created_at"
        return [self.get_dispatch(r[0]) for r in self.conn.execute(q, args)]

    def coordinators_for_chat(self, chat_id: str) -> list[str]:
        """Handles a chat view coordinates as: the chat itself and its bot chat (lane F)."""
        out = [f"chat:{chat_id}", f"bot-chat:{chat_id}"]
        rows = self.conn.execute(
            "SELECT id FROM bot_chats WHERE chat_session_id=? OR id=?", (chat_id, chat_id)
        ).fetchall()
        out += [f"bot-chat:{r[0]}" for r in rows]
        return list(dict.fromkeys(out))

    def get_message(self, message_id: str) -> Message:
        row = self.conn.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
        if row is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"message not found: {message_id}")
        return self._msg(row)

    def _worktree_name(self, worktree_id: str | None) -> str | None:
        if not worktree_id:
            return None
        row = self.conn.execute("SELECT name FROM worktrees WHERE id=?", (worktree_id,)).fetchone()
        return row[0] if row else None

    def _msg(self, row: sqlite3.Row) -> Message:
        """A message with its sender's worktree name, so banners name the worktree (orca's
        banner shows only the handle; its worker ids carry the path, pepo's do not)."""
        msg = _message(row)
        kind, _, ref = msg.from_handle.partition(":")
        wt: str | None = None
        if kind in ("terminal", "chat"):
            wt = self.caller_worktree_id(msg.from_handle)
        elif kind == "dispatch":
            d = self._dispatch_row(ref)
            wt = d["worktree_id"] if d is not None else None
        if wt:
            msg.from_worktree_name = self._worktree_name(wt)
        return msg

    def caller_agent(self, caller: str) -> sqlite3.Row | None:
        kind, _, ref = caller.partition(":")
        if kind == "terminal":
            sql = (
                "SELECT * FROM agent_sessions WHERE terminal_id=? ORDER BY created_at DESC LIMIT 1"
            )
        elif kind == "chat":
            sql = (
                "SELECT * FROM agent_sessions WHERE chat_session_id=?"
                " ORDER BY created_at DESC LIMIT 1"
            )
        else:
            return None
        return self.conn.execute(sql, (ref,)).fetchone()

    def caller_worktree_id(self, caller: str) -> str | None:
        a = self.caller_agent(caller)
        if a is not None and a["worktree_id"]:
            return a["worktree_id"]
        kind, _, ref = caller.partition(":")
        if kind == "terminal":
            row = self.conn.execute(
                "SELECT worktree_id FROM terminals WHERE id=?", (ref,)
            ).fetchone()
            return row[0] if row else None
        if kind == "chat":
            row = self.conn.execute("SELECT cwd FROM chat_sessions WHERE id=?", (ref,)).fetchone()
            if row:
                wt = self.conn.execute(
                    "SELECT id FROM worktrees WHERE path=? AND archived_at IS NULL", (row[0],)
                ).fetchone()
                return wt[0] if wt else None
        return None

    def worker_dispatch_of(self, handle: str, active_only: bool = False) -> sqlite3.Row | None:
        """The newest Dispatch this handle works (its active one first)."""
        q = "SELECT id FROM dispatch_contexts WHERE assignee_handle=?"
        if active_only:
            q += " AND status IN ('pending','dispatched')"
        q += " ORDER BY status IN ('pending','dispatched') DESC, created_at DESC LIMIT 1"
        row = self.conn.execute(q, (handle,)).fetchone()
        return self._dispatch_row(row[0]) if row else None
