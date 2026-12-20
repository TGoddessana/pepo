"""Lane F: which workers the dock lists, in what order and state, and the line a closed prompt
leaves (pepo/tui/worker_rows.py). No widgets."""

from __future__ import annotations

from typing import Any

import pytest

from pepo.contracts.models import AgentSession, AgentWait, WorkerApproval
from pepo.contracts.status import AgentListStatus, DispatchStatus, TaskStatus, WorkerState
from pepo.tui.fake_client import DEMO_NOW
from pepo.tui.fake_workers import Crew, demo_crew
from pepo.tui.widgets.worker_approvals import record_text
from pepo.tui.worker_book import countdown
from pepo.tui.worker_rows import (
    approval_record,
    dock_rows,
    plain_line,
    plain_lines,
    settlement,
    view_after,
)

M = 60_000
H = 60 * M
FAILED: dict[str, Any] = {
    "worker_state": WorkerState.FAILED,
    "status": DispatchStatus.FAILED,
    "error": "boom",
}


def rows(crew: Crew, cleared: Any = (), now: int = DEMO_NOW, views: bool = True, agents: Any = ()):
    newest = {a.dispatch_id: a for a in crew.approvals.values() if a.state == "open"}
    return dock_rows(
        [v.dispatch for v in crew.views.values()],
        crew.views if views else {},
        {a.id: a for a in agents},
        newest,
        {},
        cleared,
        now,
    )


def states(rs: Any) -> dict[str, str]:
    return {r.name: r.state for r in rs}


def test_the_drawing_of_docs_07_in_orcas_order():
    rs = rows(demo_crew(DEMO_NOW, "c"))
    assert [(r.name, r.state, r.action) for r in rs] == [
        ("wk-payment", "needs_you", "open"),
        ("wk-search", "failed", "clear"),
        ("wk-login", "running", "stop"),
        ("wk-docs", "unavailable", "stop"),  # Codex has no hooks
    ]
    assert rs[0].detail == "Stripe or Toss?" and rs[1].detail == "no access to the repo"


def test_reported_stopped_and_abandoned_workers_leave():
    crew = Crew(DEMO_NOW, "c")
    crew.add("a", worker_state=WorkerState.SUCCEEDED, status=DispatchStatus.COMPLETED)
    crew.add("b", worker_state=WorkerState.STOPPED, status=DispatchStatus.FAILED)
    crew.add("d", worker_state=WorkerState.ABANDONED, status=DispatchStatus.FAILED)
    crew.add("e", supervised=False)  # `orchestration dispatch` to an open terminal
    assert rows(crew) == []


def test_a_failure_leaves_when_cleared_retried_done_old_or_past_the_fourth():
    crew = Crew(DEMO_NOW, "c")
    d = crew.add("a", minutes=9, **FAILED)
    assert states(rows(crew)) == {"wk-a": "failed"}
    assert rows(crew, cleared={settlement(d)}) == []
    assert rows(crew, now=DEMO_NOW + 4 * H) == []
    crew.add("retry", minutes=1, task_id=d.task_id)
    assert states(rows(crew)) == {"wk-retry": "running"}
    crew = Crew(DEMO_NOW, "c")
    crew.add("a", **FAILED)
    v = crew.views["dsp_a"]
    crew.views["dsp_a"] = v.model_copy(update={"task_status": TaskStatus.COMPLETED})
    assert rows(crew) == []
    crew = Crew(DEMO_NOW, "c")
    for i in range(6):
        crew.add(f"f{i}", minutes=i + 1, **FAILED)
    assert [r.name for r in rows(crew)] == ["wk-f0", "wk-f1", "wk-f2", "wk-f3"]


def test_states_the_view_tells_apart():
    crew = Crew(DEMO_NOW, "c")
    crew.add("ask", phase="waiting")  # asked its coordinator: nothing for you to do
    crew.add("exited", phase="exited")
    crew.add("idle", phase="idle")
    crew.add("new", worker_state=WorkerState.STARTING)
    crew.add("lost", worker_state=WorkerState.STOP_UNKNOWN, status=DispatchStatus.DISPATCHED)
    crew.add("login")
    crew.prompt("dsp_login", "Bash", "ls")
    got = {r.name: (r.state, r.action) for r in rows(crew)}
    assert got == {
        "wk-ask": ("coordinator", "stop"),
        "wk-exited": ("unexpected", "stop"),
        "wk-idle": ("idle", "stop"),
        "wk-new": ("starting", None),
        "wk-lost": ("unavailable", None),
        "wk-login": ("needs_you", "open"),
    }
    # a worker whose start or stop was never confirmed ages out after an hour, the rest stay
    later = states(rows(crew, now=DEMO_NOW + H))
    assert "wk-lost" not in later and "wk-idle" in later


def agent(status: AgentListStatus, **kw: Any) -> AgentSession:
    return AgentSession.model_validate(
        {
            "id": "ag-login",
            "agent": "claude",
            "mode": "terminal",
            "state": "working",
            "list_status": status,
            "last_text": "now",
            "state_at": DEMO_NOW,
            "created_at": DEMO_NOW - M,
            **kw,
        }
    )


def test_without_views_the_agent_says_the_state():
    crew = Crew(DEMO_NOW, "c")
    crew.add("login")
    for status, want in (
        (AgentListStatus.WORKING, "running"),
        (AgentListStatus.PERMISSION, "needs_you"),
        (AgentListStatus.BLOCKED, "needs_you"),
        (AgentListStatus.DONE, "idle"),
    ):
        assert states(rows(crew, views=False, agents=[agent(status)])) == {"wk-login": want}
    gone = agent(AgentListStatus.DONE, ended_at=DEMO_NOW)
    assert states(rows(crew, views=False, agents=[gone])) == {"wk-login": "unexpected"}
    # a terminal agent with no status hooks never reports a state (v2.12: Codex does, docs/10)
    silent = agent(AgentListStatus.IDLE, agent="aider", state=None)
    assert states(rows(crew, views=False, agents=[silent])) == {"wk-login": "unavailable"}
    codex = agent(AgentListStatus.DONE, agent="codex", state="done")
    assert states(rows(crew, views=False, agents=[codex])) == {"wk-login": "idle"}
    chat = agent(AgentListStatus.DONE, agent="gemini", mode="chat", state="done")
    assert states(rows(crew, views=False, agents=[chat])) == {"wk-login": "idle"}


def test_a_newer_agent_push_wins_over_the_view():
    crew = Crew(DEMO_NOW, "c")
    crew.add("pay", phase="waiting", waiting=AgentWait(kind="question", text="Stripe?"))
    v = view_after(crew.views["dsp_pay"], agent(AgentListStatus.WORKING))
    assert (v.phase, v.waiting, v.last_text) == ("working", None, "now")
    v = view_after(v, agent(AgentListStatus.PERMISSION))
    assert v.phase == "waiting" and v.waiting is not None and v.waiting.kind == "permission"


def closed(by: str | None, decision: str | None, **kw: Any) -> WorkerApproval:
    crew = Crew(DEMO_NOW, "c")
    crew.add("login")
    a = crew.prompt("dsp_login", "Bash", "ls")
    return crew.close(a.id, by, decision, **kw)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("by", "decision", "line"),
    [
        ("person", "allow", "✓ You allowed Bash for wk-login"),
        ("person", "deny", "✗ You denied Bash for wk-login"),
        ("coordinator", "allow", "✓ Coordinator allowed Bash for wk-login"),
        ("worker-terminal", "allow", "✓ Bash for wk-login allowed in its terminal"),
        ("worker-chat", "deny", "✗ Bash for wk-login denied in its chat"),
        ("auto", "deny", "✗ Bash for wk-login denied automatically"),
        ("terminal-only", None, "? Bash for wk-login waits in its terminal"),
        ("worker-ended", None, "○ Bash for wk-login closed: the worker ended"),
        ("person", None, "○ Bash for wk-login closed without a recorded answer"),
        (None, None, "○ Bash for wk-login closed without a recorded answer"),
    ],
)
def test_the_line_a_closed_prompt_leaves(by, decision, line):
    assert record_text(closed(by, decision), "wk-login").plain == line


def test_a_coordinators_reason_says_how_it_reached_the_worker():
    a = closed("coordinator", "deny", outcome_reason="only\nbuild/", reason_delivered=False)
    assert record_text(a, "w").plain.endswith("\n  Reason, sent as a message: only build/")
    a = closed("coordinator", "deny", outcome_reason="only build/", reason_delivered=True)
    assert record_text(a, "w").plain.endswith("\n  Coordinator's reason: only build/")
    assert approval_record(closed("person", "deny", outcome_reason="x")).reason == ""


def test_text_from_an_agent_is_one_plain_line():
    assert plain_line("a\x1b[31m\tb\n‮c⁦") == "a[31m b c"
    assert plain_lines("one\n\n two \nthree", 2) == (["one", "two"], 1)


def test_countdown():
    at = DEMO_NOW
    assert countdown(at + 102_000, at) == "1:42"
    assert countdown(at + 101_001, at) == "1:42"  # rounded up, like orca
    assert countdown(at + 5_000, at) == "0:05" and countdown(at - 9_000, at) == "0:00"
