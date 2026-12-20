"""Worker dock (chat add-on) and the sidebar nesting workers under their coordinator."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from textual.app import App, ComposeResult

from pepo.contracts.models import AgentSession, Dispatch, Worktree
from pepo.contracts.rpc import dump
from pepo.contracts.status import DispatchStatus, WorkerState
from pepo.tui import ext
from pepo.tui.fake_client import DEMO_NOW, FakeClient
from pepo.tui.state import TuiState
from pepo.tui.theme import THEMES
from pepo.tui.widgets.sidebar import Sidebar
from pepo.tui.widgets.worker_dock import DockRows, WorkerDock

M = 60_000


class Host:
    def __init__(self, client: FakeClient) -> None:
        self.client = client
        self.listeners: list[tuple[frozenset[str], Any]] = []

    def now(self) -> int:
        return DEMO_NOW

    def add_listener(self, topics: list[str], cb: Any) -> Callable[[], None]:
        entry = (frozenset(topics), cb)
        self.listeners.append(entry)
        return lambda: self.listeners.remove(entry)

    async def emit(self, topic: str, data: dict[str, Any]) -> None:
        for topics, cb in list(self.listeners):
            if topic in topics or "*" in topics:
                r = cb(topic, data)
                if asyncio.iscoroutine(r):
                    await r

    async def open_view(self, ov: ext.OpenView) -> None:
        pass

    async def open_agent(self, agent_id: str) -> None:
        pass


def worker(i: int, **kw: Any) -> tuple[Dispatch, AgentSession, Worktree]:
    wt = Worktree(
        id=f"wt-w{i}",
        project_id="p",
        name=f"lobster-{i}",
        path=f"/w/{i}",
        branch=f"w{i}",
        created_at=DEMO_NOW - 10 * M,
    )
    a = AgentSession(
        id=f"ag-w{i}",
        agent="claude",
        mode="terminal",
        worktree_id=wt.id,
        terminal_id=f"term-w{i}",
        parent_session_id="ag-coord",
        state="working",
        list_status="working",
        last_text=f"running tests {i}",
        state_at=DEMO_NOW - 2 * M,
        created_at=DEMO_NOW - 10 * M,
    )
    d = Dispatch(
        id=f"dsp-{i}",
        run_id="run-1",
        task_id=f"task-{i}",
        status="dispatched",
        assignee_handle=f"terminal:term-w{i}",
        worker_state="ready",
        worktree_id=wt.id,
        agent_session_id=a.id,
        created_at=DEMO_NOW - 10 * M + i,
        updated_at=DEMO_NOW - 10 * M,
        **kw,
    )
    return d, a, wt


class DockApp(App):
    def __init__(self, dock: WorkerDock) -> None:
        super().__init__()
        for th in THEMES:  # before the stylesheet is parsed: the dock uses $pane-sidebar
            self.register_theme(th)
        self.theme = THEMES[0].name
        self.dock = dock

    def compose(self) -> ComposeResult:
        yield self.dock


def make_client(n: int = 2) -> tuple[FakeClient, list[Dispatch]]:
    client = FakeClient(now_ms=DEMO_NOW)
    ds = []
    for i in range(1, n + 1):
        d, a, wt = worker(i)
        ds.append(d)
        client.agents.append(a)
        client.worktrees.append(wt)
    stopped: list[str] = []
    client.stopped = stopped  # type: ignore[attr-defined]

    def worker_list(p: dict[str, Any]) -> dict[str, Any]:
        assert p == {"chat_id": "chat-1"}
        return {"dispatches": [dump(d) for d in ds]}

    def worker_stop(p: dict[str, Any]) -> dict[str, Any]:
        stopped.append(p["dispatch_id"])
        for k, d in enumerate(ds):
            if d.id == p["dispatch_id"]:
                ds[k] = d.model_copy(
                    update={"status": DispatchStatus.FAILED, "worker_state": WorkerState.STOPPED}
                )
        return {"ok": True}

    client.handlers["orchestration.worker-list"] = worker_list
    client.handlers["orchestration.worker-stop"] = worker_stop
    return client, ds


def plain(dock: WorkerDock) -> list[str]:
    return [
        " ".join(left.plain.split()) + " | " + " ".join(right.plain.split())
        for left, right in dock.query_one(DockRows).lines
    ]


async def test_dock_lists_running_workers_and_follows_events():
    client, ds = make_client(2)
    host = Host(client)
    dock = WorkerDock(ext.ViewContext(host), "chat-1")
    async with DockApp(dock).run_test(size=(80, 12)) as pilot:
        await pilot.pause()
        assert dock.has_class("-has-workers") and dock.display
        assert plain(dock) == [
            "● lobster-1 claude · running tests 1 | 2m stop",
            "● lobster-2 claude · running tests 2 | 2m stop",
        ]
        assert dock.query_one("#dock-label").render().plain == "WORKERS  2 running"

        # agent.status moves a worker; its last line changes
        _, a1, _ = worker(1)
        a1 = a1.model_copy(update={"last_text": "writing the fix", "state_at": DEMO_NOW})
        await host.emit("agent.status", {"agent": dump(a1)})
        await pilot.pause()
        assert plain(dock)[0] == "● lobster-1 claude · writing the fix | now stop"

        # a settled dispatch leaves the dock
        done = ds[1].model_copy(
            update={"status": DispatchStatus.COMPLETED, "worker_state": WorkerState.SUCCEEDED}
        )
        ds[1] = done
        await host.emit("orchestration.dispatch", {"dispatch": dump(done)})
        await pilot.pause()
        assert [r.split(" claude")[0] for r in plain(dock)] == ["● lobster-1"]

        # stop all calls worker-stop for the running ones and hides the dock
        await pilot.click("#dock-stop-all")
        await pilot.pause()
        await pilot.pause()
        assert client.stopped == ["dsp-1"]
        assert not dock.has_class("-has-workers")


async def test_dock_hidden_without_workers_and_on_old_daemons():
    client = FakeClient(now_ms=DEMO_NOW)  # no orchestration.worker-list handler
    dock = WorkerDock(ext.ViewContext(Host(client)), "chat-1")
    async with DockApp(dock).run_test(size=(60, 8)) as pilot:
        await pilot.pause()
        assert not dock.has_class("-has-workers")
        assert dock.query_one(DockRows).lines == []


def test_plugin_registers_chat_addon():
    ext.reset_for_tests()
    try:
        from pepo.tui.plugins import orchestration as plugin

        plugin.register()
        assert len(ext.REGISTRY.chat_addons) == 1
        client = FakeClient(now_ms=DEMO_NOW)
        w = ext.REGISTRY.chat_addons[0](ext.ViewContext(Host(client)), "chat-9")
        assert isinstance(w, WorkerDock) and w.chat_id == "chat-9"
    finally:
        ext.reset_for_tests()


def test_sidebar_nests_workers_under_their_coordinator():
    """Workers nest under their coordinator (parent_session_id), as in orca: one started with
    --worktree current, and one in its own new worktree (worker-start's default), which keeps
    its worktree card (with its status) but shows its row under the coordinator."""
    coord = AgentSession(
        id="ag-coord",
        agent="claude",
        mode="terminal",
        worktree_id="wt-a",
        terminal_id="term-c",
        state="done",
        list_status="done",
        created_at=DEMO_NOW - 20 * M,
    )
    same = AgentSession(
        id="ag-same",
        agent="claude",
        mode="terminal",
        worktree_id="wt-a",
        terminal_id="term-s",
        parent_session_id="ag-coord",
        state="working",
        list_status="working",
        last_text="checking",
        created_at=DEMO_NOW - 5 * M,
    )
    _, other, wt_w = worker(1)
    wt_a = Worktree(
        id="wt-a",
        project_id="p",
        name="alpha",
        path="/w/a",
        branch="alpha",
        created_at=DEMO_NOW - 30 * M,
    )
    st = TuiState()
    for w in (wt_a, wt_w):
        st.worktrees[w.id] = w
    for a in (coord, same, other):
        st.agents[a.id] = a
    assert [(d, a.id) for d, a in st.agents_of("wt-a")] == [
        (0, "ag-coord"),
        (1, "ag-w1"),  # created first
        (1, "ag-same"),
    ]
    assert st.agents_of("wt-w1") == []
    # status and Needs you counts stay with the worktree the agent runs in
    assert st.worktree_status("wt-w1") == "working"
    assert [a.id for a in st.agents_in("wt-w1")] == ["ag-w1"]

    from pepo.contracts.models import Project

    st.projects["p"] = Project(id="p", name="acme", path="/src/acme", created_at=0)
    rows = Sidebar().build(st, DEMO_NOW)
    agent_rows = {r.ref: r for r in rows if r.kind == "agent"}
    text = {k: r.lines[0][0].plain for k, r in agent_rows.items()}
    assert text["ag-same"].startswith("    ↳ ●")  # indented under the coordinator
    assert text["ag-coord"].startswith("  ✓")
    assert text["ag-w1"].startswith("    ↳ ● claude · lobster-1 · running tests 1")
    assert agent_rows["ag-w1"].wt_id == "wt-w1"  # selecting it selects its own worktree
    keys = [r.key for r in rows]
    assert "wt:wt-w1" in keys and keys.count("ag:ag-w1") == 1
    # the worker row follows the coordinator's row, not its own card
    assert keys.index("ag:ag-coord") < keys.index("ag:ag-w1") < keys.index("ag:ag-same")
