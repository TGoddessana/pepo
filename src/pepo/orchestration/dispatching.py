"""Unsupervised Dispatches (dispatch to an open terminal or chat), dispatch-show and brief.
Port of tmp/orca/src/main/runtime/rpc/methods/orchestration/runs/dispatch-methods.ts,
dispatch-brief-method.ts and db/dispatch-context/dispatch-context-store.ts.

An unsupervised worker is a dispatch_contexts row with no worker_dispatches row: its report, exit and
stopped turns count like any worker's, but pepo never closes or stops its process."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from typing import Any

from pepo.bots.display import pepo_display
from pepo.contracts import rpc
from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.models import Task
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import TaskStatus

from . import text
from .backends.submit import what_blocks
from .core import SETTLED_WORKER, OrchestratorCore, _as_dict

log = logging.getLogger("pepo.orchestration")

# orca: rpc/methods/orchestration/receipt-next.ts (AWAIT_WAKE)
AWAIT_WAKE = "pepo wakes you when workers report; end your turn when you're done."
DRY_RUN_ID = "dsp_dryrun"
PREVIEW_ID = "dsp_preview"


class DispatchingMixin(OrchestratorCore):
    def __init__(self, daemon: Any):
        super().__init__(daemon)
        self._chat_ends_watched = False
        daemon.add_listener(["agent.status"], self._watch_unsupervised)

    # ------------------------------------------------------------------ dispatch

    async def dispatch(self, caller: str, p: rpc.DispatchParams) -> rpc.DispatchReceipt:
        task = self.get_task(p.task_id)
        run = self.coordinated_run(caller, p.run_id or task.run_id)
        if task.run_id != run.id:
            raise RpcError(ErrorCode.NOT_FOUND, f"Task {task.id} was not found in Run {run.id}.")
        to = self._assignee(caller, p.to) if p.to else None
        if p.dry_run:  # a preview: nothing is checked or changed
            return rpc.DispatchReceipt(dry_run=True, preamble=self._preamble(task, DRY_RUN_ID, to))
        if to is None:
            raise RpcError(ErrorCode.INVALID_PARAMS, "Missing --to")
        self._check_depth(self._creator_dispatch(caller))  # type: ignore[attr-defined]
        if p.inject:
            self._takes_a_brief(caller, to, task.id)

        did = new_id("dispatch")
        at = now_ms()
        with self.daemon.store.tx() as c:
            task = self.get_task(p.task_id)
            if task.status != TaskStatus.READY:
                raise self._not_startable(
                    task,
                    f"Task {task.id} is {task.status.value}; only ready tasks can be dispatched",
                )
            self._takes_new_work(to, task.id)
            # A start that is no --retry-of counts its failures from 0 (docs/07 section 1; orca
            # carries the Task's highest count here, dispatch-context-store.ts:86-90).
            c.execute(
                "INSERT INTO dispatch_contexts(id, run_id, task_id, status, assignee_handle,"
                " creator_handle, created_at, updated_at) VALUES (?,?,?,'dispatched',?,?,?,?)",
                (did, task.run_id, task.id, to, caller, at, at),
            )
            c.execute("UPDATE tasks SET status='dispatched' WHERE id=?", (task.id,))
        self._publish_dispatch(did)
        self._watch_chat_ends()

        preamble = self._preamble(task, did, to)
        if p.inject:
            try:
                await self._inject(to, task, preamble)
            except Exception as e:
                why = e.message if isinstance(e, RpcError) else f"{type(e).__name__}: {e}"
                self._fail_dispatch(did, f"start failed: {why}", count=True, reason="start_failed")
                raise
        return rpc.DispatchReceipt(
            dispatch=self.get_dispatch(did),
            injected=p.inject,
            preamble=preamble if p.return_preamble else None,
            next=AWAIT_WAKE
            if p.inject
            else f"The worker has no brief yet: it reads its own with `pepo orchestration brief"
            f" --dispatch {did}`.",
        )

    def _assignee(self, caller: str, to: str) -> str:
        """An open terminal or chat. A bot's chat is asked by mail: it reports as the bot."""
        handle = self.resolve_recipient(caller, to)
        kind, _, ref = handle.partition(":")
        if kind == "chat":
            if not self.conn.execute("SELECT 1 FROM chat_sessions WHERE id=?", (ref,)).fetchone():
                raise RpcError(ErrorCode.NOT_FOUND, f"chat not found: {ref}")
            bot = self.conn.execute(
                "SELECT b.name FROM bot_chats bc JOIN bots b ON b.id = bc.bot_id"
                " WHERE bc.chat_session_id=?",
                (ref,),
            ).fetchone()
            if bot is None:
                return handle
            handle = f"bot:{bot[0]}"
        elif kind == "terminal":
            return handle
        raise RpcError(
            ErrorCode.INVALID_PARAMS,
            f"dispatch takes an open terminal or chat, not {handle}."
            " Use `pepo orchestration send` to ask a bot.",
        )

    def _takes_a_brief(self, caller: str, to: str, task_id: str) -> None:
        """--inject types into the agent, so one must be there to read it."""
        if to == caller:
            # orca: dispatch-methods.ts (terminal_is_coordinator): it would answer itself forever
            what = "terminal" if to.startswith("terminal:") else "chat"
            raise RpcError(
                ErrorCode.REFUSED,
                f"{what.capitalize()} {to} is this coordinator's own {what}. Dispatch to a"
                " different agent, or use worker-start to create one.",
                {"code": "terminal_is_coordinator"},
            )
        kind, _, ref = to.partition(":")
        if kind == "chat":
            return  # a busy chat queues it
        a = self.caller_agent(to)
        running = self.conn.execute(
            "SELECT worktree_id FROM terminals WHERE id=? AND status='running'", (ref,)
        ).fetchone()
        if a is None or a["ended_at"] is not None or running is None:
            wt = running["worktree_id"] if running is not None else None
            hint = f"pepo orchestration worker-start --task {task_id}" + (
                f" --worktree {wt}" if wt else ""
            )
            raise RpcError(
                ErrorCode.UNAVAILABLE,
                f"Cannot dispatch --inject to {to}: no recognized agent detected. Start one in the"
                " terminal, let it finish launching, then retry; or have pepo start one in its"
                f" workspace: {hint}.",
                {"code": "inject_rejected", "reason": "no_agent_detected", "next": hint},
            )
        # Enter would answer an open prompt, a startup dialog included. orca does not check this.
        blocked = what_blocks(self, ref)
        if blocked is not None:
            raise blocked.refusal(
                f"Cannot dispatch --inject to {to}: it", "Retry once that clears."
            )

    def _takes_new_work(self, handle: str, task_id: str) -> None:
        """orca: db/worker-terminal/worker-terminal-transfer.ts (newWorkRefusal). A finished
        worker's own terminal still closes on its clock, so only worker-start may take it over."""
        busy = self.worker_dispatch_of(handle, active_only=True)
        if busy is not None:
            raise RpcError(
                ErrorCode.CONFLICT,
                f"{handle} already has an active dispatch ({busy['id']} for task"
                f" {busy['task_id']})",
                {"dispatch_id": busy["id"]},
            )
        col = "terminal_id" if handle.startswith("terminal:") else "chat_session_id"
        held = self.conn.execute(
            f"SELECT dispatch_id, release_state FROM worker_dispatches WHERE {col}=?"
            f" AND owns_terminal=1 AND state IN ({','.join('?' * len(SETTLED_WORKER))})"
            " AND closed_at IS NULL AND release_state IS NOT 'released'"
            " ORDER BY rowid DESC LIMIT 1",
            (handle.partition(":")[2], *SETTLED_WORKER),
        ).fetchone()
        if held is None:
            return
        if held["release_state"]:
            raise RpcError(
                ErrorCode.CONFLICT,
                f"{handle} has a release in progress; wait for cleanup or use another terminal.",
                {"code": "terminal_release_in_progress"},
            )
        how = f"pepo orchestration worker-start --task {task_id} --terminal {handle}"
        raise RpcError(
            ErrorCode.REFUSED,
            f"{handle} is still held by finished Dispatch {held['dispatch_id']}. Start this Task on"
            f" it with `{how}`.",
            {"dispatch_id": held["dispatch_id"], "next": how},
        )

    async def _inject(self, to: str, task: Task, preamble: str) -> None:
        ref = self.ref_for_handle(to)
        assert ref is not None
        title = task.title or task.spec.strip().partition("\n")[0] or "task"
        display = pepo_display("mail", title, task.spec)
        await self.backends.of(ref).give_brief(ref, preamble, display)  # type: ignore[attr-defined]

    # ------------------------------------------------------------------ what it was told

    def _preamble(self, task: Task, dispatch_id: str, handle: str | None) -> str:
        chat = bool(handle and handle.startswith("chat:"))
        return self._brief_text(task, dispatch_id, chat=chat)  # type: ignore[attr-defined]

    def _brief_of(self, d: sqlite3.Row) -> str:
        """The words the worker started with when its agent still has them (a fresh agent's brief
        also tells the earlier work), else rebuilt from the Task and the Dispatch."""
        if d["agent_session_id"]:
            row = self.conn.execute(
                "SELECT prompt FROM agent_sessions WHERE id=?", (d["agent_session_id"],)
            ).fetchone()
            prompt = row["prompt"] if row else None
            if text.is_dispatch_prompt(prompt):
                head = prompt.partition(text.DISPATCH_TASK_MARKER)[0]
                if f"Your dispatch ID is: {d['id']}\n" in head:
                    return prompt
        return self._preamble(self.get_task(d["task_id"]), d["id"], d["assignee_handle"])

    def dispatch_show(self, p: rpc.DispatchShowParams) -> rpc.DispatchShown:
        task = self.get_task(p.task_id)
        rows = self.conn.execute(
            "SELECT id FROM dispatch_contexts WHERE task_id=? ORDER BY rowid", (task.id,)
        ).fetchall()
        attempts = [self.get_dispatch(r[0]) for r in rows]
        last = attempts[-1] if attempts else None
        preamble = None
        if p.preamble:
            row = self._dispatch_row(last.id) if last else None
            preamble = self._brief_of(row) if row else self._preamble(task, PREVIEW_ID, None)
        return rpc.DispatchShown(dispatch=last, attempts=attempts, preamble=preamble)

    def brief(self, dispatch_id: str) -> rpc.Brief:
        d = self._dispatch_row(dispatch_id)
        if d is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"Dispatch {dispatch_id} was not found.")
        return rpc.Brief(dispatch_id=d["id"], task_id=d["task_id"], text=self._brief_of(d))

    # ------------------------------------------------------------------ its agent, as pepo sees it

    def _unsupervised_of(self, handle: str) -> str | None:
        d = self.worker_dispatch_of(handle, active_only=True)
        return d["id"] if d is not None and not d["supervised"] else None

    def _watch_unsupervised(self, topic: str, data: Any) -> None:
        """LifecycleMixin follows agents that have a worker row; this follows the others, by the
        terminal or chat the Dispatch names (orca: workers/lifecycle/worker-exit-observation.ts,
        getActiveDispatchForTerminal covers both)."""
        if self._closed:
            return
        ev = _as_dict(data)
        a = ev.get("agent") or {}
        if not a.get("id"):
            return
        for kind, ref in (("terminal", a.get("terminal_id")), ("chat", a.get("chat_session_id"))):
            did = self._unsupervised_of(f"{kind}:{ref}") if ref else None
            if did is not None:
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    return
                self._spawn(self._worker_status(did, a, ev.get("transition")))
                return

    async def settle_plain_exit(self, terminal_id: str) -> None:
        """A terminal without an agent row closed: no agent.status ends its Dispatch, so this does
        (delivery._terminal_exited calls it for every terminal)."""
        handle = f"terminal:{terminal_id}"
        did = self._unsupervised_of(handle)
        if did is not None and self.caller_agent(handle) is None:
            await self._worker_exited(self._dispatch_row(did), None)  # type: ignore[attr-defined]

    def _watch_chat_ends(self) -> None:
        chat = self._svc("chat")
        if chat is None or self._chat_ends_watched:
            return
        self._chat_ends_watched = True
        chat.on_turn_end(self._unsupervised_chat_turn_end)

    async def _unsupervised_chat_turn_end(self, chat_id: str, outcome: str) -> None:
        """A plain chat has no agent session, so no agent.status says that its turn ended."""
        handle = f"chat:{chat_id}"
        did = self._unsupervised_of(handle)
        if did is None or self.caller_agent(handle) is not None:
            return
        agent = {"id": handle, "state_at": now_ms(), "ended_at": None}
        await self._worker_status(
            did, agent, "errored" if outcome == "failure" else "turn-finished"
        )
