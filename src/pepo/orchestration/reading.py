"""worker-list, worker-show and worker-read: what a worker is doing and what it wrote.

Ported from orca (stablyai/orca @ 19f0a42, MIT):
- which command is owed next: tmp/orca/src/shared/orchestration/fleet/
  orchestration-fleet-next-action.ts:13-98
- the terminal's accounting state: tmp/orca/src/main/runtime/orchestration/terminal-authority/
  release/worker-terminal-ownership.ts:98-131
- worker-list pages, newest first: tmp/orca/src/main/runtime/rpc/methods/orchestration/worker/
  worker-list-method.ts; worker-read's sources and fallback: worker/output/worker-output.ts
The state itself comes from the backend's observe() (backends/*_life.py)."""

from __future__ import annotations

import base64
import json
import sqlite3
from typing import Any

from pepo.contracts import rpc
from pepo.contracts.models import AgentWait, Dispatch, WorkerView
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import (
    DispatchStatus,
    Liveness,
    TerminalState,
    WorkerState,
)

from . import text
from .backends import output
from .backends.base import Observation, Phase, WorkerRef
from .core import ACTIVE_DISPATCH, SETTLED_WORKER, OrchestratorCore
from .delivery import PASSIVE

RELEASE_STATES = {
    "released": TerminalState.RELEASED,
    "unknown": TerminalState.RELEASE_UNKNOWN,
    "pending": TerminalState.RELEASE_PENDING,
}
RELEASABLE = (WorkerState.SUCCEEDED, WorkerState.FAILED)  # worker-terminal-ownership.ts:98
PHASES: dict[str | None, Phase] = {
    None: "starting",
    "working": "working",
    "waiting": "waiting",
    "blocked": "waiting",
    "done": "idle",
}
UNOBSERVED_WARNING = (
    "pepo can't see what this agent does: it isn't woken by mail, its stop isn't reported, and it"
    " is never closed automatically. Read it with worker-read."
)


def _cmd(*words: str) -> str:
    return " ".join((text.CLI, "orchestration", *words))


def _encode(after: tuple[int, str]) -> str:
    return base64.urlsafe_b64encode(json.dumps(after).encode()).decode()


def _decode(cursor: str) -> tuple[int, str]:
    try:
        at, did = json.loads(base64.urlsafe_b64decode(cursor))
        return int(at), str(did)
    except (ValueError, TypeError):
        raise RpcError(ErrorCode.INVALID_PARAMS, "The worker-list cursor is invalid.") from None


class ReadingMixin(OrchestratorCore):
    # ------------------------------------------------------------------ one worker

    def _observation(self, ref: WorkerRef | None) -> Observation:
        if ref is None:
            return Observation()
        return self.backends.of(ref).observe(ref)

    def worker_view(self, dispatch_id: str) -> WorkerView:
        """One worker as worker-list, worker-show and run-show print it, its `next` included."""
        return self._view_of(self.get_dispatch(dispatch_id))

    def _view_of(self, d: Dispatch) -> WorkerView:
        ref = self.ref_for_dispatch(d.id)
        if ref is not None and not d.terminal_id and not d.chat_session_id:
            # an unsupervised worker has no worker row to name where it works
            d = d.model_copy(
                update={"terminal_id": ref.terminal_id, "chat_session_id": ref.chat_id}
            )
        seen = self._observation(ref)
        waiting, phase = seen.waiting, seen.phase
        approvals = self.open_approvals(d.id)  # type: ignore[attr-defined]
        if approvals:
            a = approvals[0]
            waiting = AgentWait(
                kind="permission", text=a.title, approval_id=a.id, since=a.created_at
            )
        task = self.conn.execute(
            "SELECT title, status, result FROM tasks WHERE id=?", (d.task_id,)
        ).fetchone()
        active = d.status.value in ACTIVE_DISPATCH
        unobserved = ref is not None and self.backends.of(ref) is self.backends.unobserved
        state = terminal_state(d, seen.liveness)
        todo = next_command(d, state, seen.liveness, waiting is not None)
        asked = self._open_question(d) if active else None
        if asked is not None and waiting is None and phase in ("idle", "working"):
            # its own question is for its coordinator, not for a person at its screen
            # (orca: worker-terminal-attention-query.ts pending_input)
            waiting = AgentWait(kind="question", text=asked["question"], since=asked["created_at"])
            phase = "waiting"
            todo = _cmd("reply", "--id", asked["id"], "--body '...'")
        note = self._progress(d)
        return WorkerView(
            dispatch=d,
            task_title=task["title"] if task else None,
            task_status=task["status"] if task else None,
            liveness=seen.liveness,
            terminal_state=state,
            phase=phase,
            agent_status=seen.agent_status,
            waiting=waiting,
            last_text=seen.last_text,
            state_at=seen.state_at,
            progress="\n".join(x for x in (note["subject"], note["body"]) if x) if note else None,
            progress_at=note["created_at"] if note else None,
            result=task["result"] if task and not active else None,
            helpers=self._helpers_of(d),
            warnings=[UNOBSERVED_WARNING]
            if unobserved and seen.liveness != Liveness.EXITED
            else [],
            next=todo,
        )

    def _open_question(self, d: Dispatch) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM decision_gates WHERE kind='ask' AND status='pending' AND asker=?"
            " AND task_id=? ORDER BY created_at DESC LIMIT 1",
            (d.assignee_handle, d.task_id),
        ).fetchone()

    def _progress(self, d: Dispatch) -> sqlite3.Row | None:
        """Its newest passive note: task-update --note, or a status to its own coordinator
        (orca: worker-status-note.ts records both as dispatch progress)."""
        return self.conn.execute(
            "SELECT subject, body, created_at FROM messages WHERE to_handle=?"
            f" AND json_extract(payload, '$.{PASSIVE}')=? ORDER BY seq DESC LIMIT 1",
            (d.creator_handle or "owner", d.id),
        ).fetchone()

    def _helpers_of(self, d: Dispatch) -> list[str]:
        """The Dispatches this worker started, not those of an earlier Task in the same terminal."""
        return self._helper_ids(self._dispatch_row(d.id))  # type: ignore[attr-defined]

    def worker_show(self, dispatch_id: str) -> rpc.WorkerShown:
        view = self.worker_view(dispatch_id)
        if view.next == _cmd("worker-show", "--dispatch", dispatch_id):
            view.next = None  # this is it
        return rpc.WorkerShown(
            **{name: getattr(view, name) for name in WorkerView.model_fields},
            approvals=self.open_approvals(dispatch_id),  # type: ignore[attr-defined]
        )

    # ------------------------------------------------------------------ worker-list

    def worker_list(
        self, caller: str, p: rpc.WorkerListParams, coordinators: list[str] | None
    ) -> rpc.WorkerList:
        """Oldest first and whole without `limit`, as it always was; a page is newest first."""
        scope = "flag" if p.run_id else "all"
        if p.run_id is None and coordinators is None and caller != "owner":
            # orca: cli/orchestration/workers/worker-list-run-scope.ts, the caller's bound Run with
            # its workers' helpers, or every Run when it coordinates none
            run = self.latest_run(caller)  # type: ignore[attr-defined]
            if run is not None:
                p, scope = p.model_copy(update={"run_id": run.id}), "bound"
        paged = p.limit is not None or p.cursor is not None
        rows = self.list_dispatches(
            run_id=p.run_id, coordinators=coordinators, active_only=p.active_only
        )
        if paged:
            rows.sort(key=lambda d: (d.created_at, d.id), reverse=True)
        if p.cursor is not None:
            after = _decode(p.cursor)
            rows = [d for d in rows if (d.created_at, d.id) < after]
        limit = p.limit or (100 if paged else len(rows))
        views: list[WorkerView] = []
        more = False
        for d in rows:
            if p.terminal_state is not None or len(views) < limit:
                view = self._view_of(d)
                if p.terminal_state is not None and view.terminal_state != p.terminal_state:
                    continue
            if len(views) >= limit:
                more = True
                break
            views.append(view)
        last = views[-1].dispatch if more else None
        return rpc.WorkerList(
            dispatches=[v.dispatch for v in views],
            workers=views,
            next_cursor=_encode((last.created_at, last.id)) if last is not None else None,
            scope=scope,  # type: ignore[arg-type]
            next=next((v.next for v in views if v.next), None),
        )

    # ------------------------------------------------------------------ worker-read

    def worker_read(self, p: rpc.WorkerReadParams) -> rpc.WorkerOutput:
        """The transcript when there is one, else the terminal, and why. A cursor goes on with the
        source it came from."""
        d = self.get_dispatch(p.dispatch_id)
        ref = self.ref_for_dispatch(d.id)
        if ref is None:
            why = f": {d.last_error}" if d.last_error else ""
            raise RpcError(ErrorCode.BAD_STATE, f"Dispatch {d.id} has no worker to read{why}")
        cursor = output.decode_cursor(d.id, p.cursor)
        source = p.source
        if cursor is not None:
            if source not in ("auto", cursor.source):
                raise RpcError(
                    ErrorCode.INVALID_PARAMS,
                    f"The worker-read cursor is pinned to {cursor.source} output.",
                    {"code": "cursor_invalid"},
                )
            source = cursor.source
        backend: Any = self.backends.of(ref)
        fallback = None
        try:
            page = backend.read_page(
                ref, "transcript" if source == "auto" else source, cursor, p.limit
            )
        except output.NoTranscript as e:
            if source != "auto" or ref.mode == "chat":
                raise RpcError(
                    ErrorCode.BAD_STATE,
                    f"Structured output is unavailable for Dispatch {d.id}: {e.reason}.",
                    {"code": "transcript_required", "reason": e.reason},
                ) from None
            fallback = e.reason
            page = backend.read_page(ref, "terminal", None, p.limit)
        view = self._view_of(d)
        self._redact(ref, page)
        at = output.encode_cursor(d.id, page)
        return rpc.WorkerOutput(
            dispatch_id=d.id,
            source=page.source,
            entries=page.entries,
            lines=page.lines,
            cursor=at,
            limited=page.limited,
            fallback_reason=fallback,
            archived=view.terminal_state == TerminalState.RELEASED
            or view.liveness == Liveness.EXITED,
            liveness=view.liveness,
            worker_state=d.worker_state,
            warnings=[*page.warnings, *view.warnings],
            next=_cmd("worker-read", "--dispatch", d.id, "--cursor", at) if page.more else None,
        )

    def _redact(self, ref: WorkerRef, page: output.Page) -> None:
        """A worker that printed its environment showed the token that speaks as it."""
        rows: list[sqlite3.Row] = self.conn.execute(
            "SELECT caller_token FROM agent_sessions WHERE id=?1"
            " UNION SELECT caller_token FROM chat_sessions WHERE id=?2",
            (ref.agent_session_id, ref.chat_id),
        ).fetchall()
        for token in (r[0] for r in rows if r[0]):
            page.lines = [ln.replace(token, "[redacted]") for ln in page.lines]
            for e in page.entries:
                e.text = e.text.replace(token, "[redacted]")


def terminal_state(d: Dispatch, liveness: Liveness) -> TerminalState:
    """Accounting for the process, apart from the Task's outcome."""
    if d.release_state is not None:
        return RELEASE_STATES[d.release_state]
    if d.closed_at is not None:
        return TerminalState.RELEASED
    if not d.supervised or not d.owns_terminal or d.keep_open:
        return TerminalState.RETAINED
    if d.worker_state in RELEASABLE:
        # its process is gone already (a worker that exited, a start that failed): nothing is owed
        gone = liveness == Liveness.EXITED or not d.assignee_handle
        return TerminalState.RELEASED if gone else TerminalState.RECLAIMABLE
    if d.worker_state in SETTLED_WORKER:
        return TerminalState.RETAINED if liveness != Liveness.EXITED else TerminalState.RELEASED
    return TerminalState.ACTIVE


def next_command(
    d: Dispatch, state: TerminalState, liveness: Liveness, waiting: bool
) -> str | None:
    """The command its coordinator owes this worker now, or None."""
    if state == TerminalState.RELEASED or d.auto_close_at is not None:
        return None
    if state == TerminalState.RECLAIMABLE:
        return _cmd("worker-release", "--dispatch", d.id)
    if d.worker_state in SETTLED_WORKER or d.status == DispatchStatus.COMPLETED:
        return None
    if d.status.value not in ACTIVE_DISPATCH:
        return None  # an unsupervised worker's settled Dispatch
    if liveness == Liveness.EXITED and not waiting:
        if d.chat_session_id:  # mail starts it again, with its history
            return _cmd(
                f"send --to dispatch:{d.id} --subject 'Continue'"
                " --body 'Continue the interrupted task.'"
            )
        return _cmd("worker-read", "--dispatch", d.id)
    if not waiting and (
        liveness == Liveness.UNVERIFIABLE or d.worker_state in (WorkerState.READY, None)
    ):
        return None
    return _cmd("worker-show", "--dispatch", d.id)
