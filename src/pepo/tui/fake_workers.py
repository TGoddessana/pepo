"""v2.8-shaped fake workers for a chat (docs/07 section 6): records are dumped contract models, so a
shape change breaks here first.

    client = FakeClient(demo_data())
    crew = install(client, now_ms=DEMO_NOW, chat_id="chat-1")
    await crew.ask(client, "dsp_login", "Bash", "pnpm db:migrate")   # a permission prompt opens
"""

from __future__ import annotations

from typing import Any, Literal

from pepo.contracts.models import AgentWait, Dispatch, Terminal, WorkerApproval, WorkerView
from pepo.contracts.rpc import ErrorCode, RpcError, WorkerReleased, WorkerStopped, dump
from pepo.contracts.status import (
    DispatchStatus,
    Liveness,
    TaskStatus,
    TerminalState,
    WorkerState,
)

M = 60_000


class Crew:
    """The workers of one chat, changed by the calls a person makes."""

    def __init__(self, now: int, chat_id: str, *, views: bool = True) -> None:
        self.now = now
        self.chat_id = chat_id
        self.with_views = views  # False: a daemon that does not send WorkerViews yet
        self.views: dict[str, WorkerView] = {}
        self.approvals: dict[str, WorkerApproval] = {}

    def add(
        self,
        name: str,
        *,
        phase: Literal["starting", "working", "waiting", "idle", "exited", "unknown"] = "working",
        text: str | None = None,
        minutes: int = 4,
        agent: str = "claude",
        waiting: AgentWait | None = None,
        worker_state: WorkerState = WorkerState.READY,
        status: DispatchStatus = DispatchStatus.DISPATCHED,
        error: str | None = None,
        **kw: Any,
    ) -> Dispatch:
        at = self.now - minutes * M
        d = Dispatch(
            id=f"dsp_{name}",
            run_id="run_1",
            task_id=f"task_{name}",
            status=status,
            worker_state=worker_state,
            assignee_handle=f"terminal:term-{name}",
            creator_handle=f"chat:{self.chat_id}",
            terminal_id=f"term-{name}",
            worktree_id=f"wt-{name}",
            worktree_name=f"wk-{name}",
            agent_session_id=f"ag-{name}",
            agent=agent,
            mode="terminal",
            task_title=f"The {name} task",
            last_error=error,
            created_at=at,
            updated_at=at,
        ).model_copy(update=kw)
        codex = agent == "codex"
        self.views[d.id] = WorkerView(
            dispatch=d,
            task_title=d.task_title,
            task_status=TaskStatus.FAILED
            if worker_state == WorkerState.FAILED
            else TaskStatus.DISPATCHED,
            liveness=Liveness.UNVERIFIABLE if codex else Liveness.LIVE,
            terminal_state=TerminalState.ACTIVE,
            phase="unknown" if codex else phase,
            waiting=waiting,
            last_text=text,
            state_at=at,
        )
        return d

    def set(self, dispatch_id: str, **kw: Any) -> Dispatch:
        v = self.views[dispatch_id]
        d = v.dispatch.model_copy(update=kw)
        self.views[dispatch_id] = v.model_copy(update={"dispatch": d})
        return d

    def prompt(
        self, dispatch_id: str, tool: str, detail: str, *, at: int | None = None, **kw: Any
    ) -> WorkerApproval:
        a = WorkerApproval(
            id=f"apr_{len(self.approvals) + 1}",
            dispatch_id=dispatch_id,
            task_id=self.views[dispatch_id].dispatch.task_id,
            terminal_id=self.views[dispatch_id].dispatch.terminal_id,
            tool=tool,
            title=f"Allow {tool}?",
            detail=detail,
            allowed_actions=["allow", "deny"],
            created_at=self.now - M if at is None else at,
        ).model_copy(update=kw)
        self.approvals[a.id] = a
        return a

    async def ask(
        self, client: Any, dispatch_id: str, tool: str, detail: str, **kw: Any
    ) -> WorkerApproval:
        a = self.prompt(dispatch_id, tool, detail, **kw)
        await client.emit("orchestration.approval", {"approval": dump(a)})
        return a

    def close(self, approval_id: str, by: str, decision: str | None, **kw: Any) -> WorkerApproval:
        a = self.approvals[approval_id].model_copy(
            update={
                "state": "answered",
                "closed_by": by,
                "decision": decision,
                "allowed_actions": [],
                "closed_at": self.now,
                **kw,
            }
        )
        self.approvals[approval_id] = a
        return a


def demo_crew(now: int, chat_id: str) -> Crew:
    """The four rows of the docs/07 drawing."""
    crew = Crew(now, chat_id)
    crew.add("login", text="adding the form", minutes=4)
    crew.add("docs", agent="codex", minutes=6)
    crew.add(
        "payment",
        phase="waiting",
        waiting=AgentWait(kind="question", text="Stripe or Toss?", since=now - M),
        minutes=12,
    )
    crew.add(
        "search",
        phase="idle",
        worker_state=WorkerState.FAILED,
        status=DispatchStatus.FAILED,
        error="no access to the repo",
        minutes=9,
    )
    return crew


def install(client: Any, *, now_ms: int, chat_id: str, crew: Crew | None = None) -> Crew:
    """Add the orchestration methods the screens call to a FakeClient."""
    crew = crew or demo_crew(now_ms, chat_id)

    def worker_list(p: dict[str, Any]) -> dict[str, Any]:
        rows = list(crew.views.values())
        if p.get("chat_id") not in (None, crew.chat_id):
            rows = []
        if p.get("active_only"):
            rows = [v for v in rows if v.dispatch.status in ("pending", "dispatched")]
        if p.get("terminal_state") == "reclaimable":
            rows = [v for v in rows if v.dispatch.auto_close_at is not None]
        out: dict[str, Any] = {"dispatches": [dump(v.dispatch) for v in rows]}
        if crew.with_views:
            out["workers"] = [dump(v) for v in rows]
        return out

    async def worker_stop(p: dict[str, Any]) -> dict[str, Any]:
        d = crew.set(
            p["dispatch_id"], status=DispatchStatus.FAILED, worker_state=WorkerState.STOPPED
        )
        await client.emit("orchestration.dispatch", {"dispatch": dump(d)})
        return dump(WorkerStopped(dispatch_id=d.id, state=WorkerState.STOPPED))

    async def keep_open(p: dict[str, Any]) -> dict[str, Any]:
        d = crew.set(p["dispatch_id"], keep_open=True, auto_close_at=None)
        await client.emit("orchestration.dispatch", {"dispatch": dump(d)})
        return dump(WorkerReleased(dispatch_id=d.id, state="retained", reason="user_requested"))

    def approval_list(p: dict[str, Any]) -> dict[str, Any]:
        rows = [a for a in crew.approvals.values() if p.get("chat_id") in (None, crew.chat_id)]
        if p.get("open_only", True):
            rows = [a for a in rows if a.state == "open"]
        return {"approvals": [dump(a) for a in rows]}

    async def approval_decide(p: dict[str, Any]) -> dict[str, Any]:
        a = crew.approvals.get(p["approval_id"])
        if a is None or a.state != "open":
            raise RpcError(ErrorCode.BAD_STATE, "this prompt is already closed")
        a = crew.close(a.id, "person", p["decision"], outcome_reason=p.get("reason"))
        await client.emit("orchestration.approval", {"approval": dump(a)})
        return {"ok": True, "approval": dump(a)}

    client.handlers.update(
        {
            "orchestration.worker-list": worker_list,
            "orchestration.worker-stop": worker_stop,
            "orchestration.worker-keep-open": keep_open,
            "orchestration.approval-list": approval_list,
            "orchestration.approval-decide": approval_decide,
        }
    )
    have = {x.id for x in client.terminals}
    for v in crew.views.values():
        tid = v.dispatch.terminal_id
        if tid and tid not in have:
            client.terminals.append(
                Terminal(
                    id=tid,
                    worktree_id=None,
                    kind="agent",
                    title="claude",
                    cwd="/tmp",
                    argv=["claude"],
                    created_at=v.dispatch.created_at,
                )
            )
    return crew
