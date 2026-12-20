"""`pepo orchestration ...` flags map onto the RPC params (orca flag names)."""

from __future__ import annotations

from typing import Any

import pytest

from pepo.cli.main import main
from pepo.cli.orchestration import transport


class Log(list):
    replies: dict[str, Any]


@pytest.fixture
def calls(monkeypatch):
    log = Log()
    replies: dict[str, Any] = {}

    def fake_rpc(method: str, params: dict[str, Any], timeout: float) -> Any:
        params = dict(params)
        params.pop("request_id", None)  # every change has one: test_v28_e_cli.py
        log.append((method, params, timeout))
        r = replies.get(method)
        return r(params) if callable(r) else (r if r is not None else {})

    monkeypatch.setattr(transport, "rpc", fake_rpc)
    log.replies = replies
    return log


def dispatch(**kw: Any) -> dict[str, Any]:
    return {
        "id": "dsp_1",
        "run_id": "run_1",
        "task_id": "task_1",
        "status": "dispatched",
        "assignee_handle": "terminal:term_w",
        "worker_state": "ready",
        "worktree_id": "wt_w",
        "agent_session_id": "ag_w",
        "failure_count": 0,
        "created_at": 1,
        "updated_at": 1,
        **kw,
    }


def test_worker_start_flags(calls, monkeypatch, capsys):
    calls.replies["orchestration.worker-start"] = {
        "dispatch": dispatch(),
        "worktree_id": "wt_w",
        "agent_session_id": "ag_w",
    }
    assert (
        main(
            [
                "orchestration",
                "worker-start",
                "--worktree",
                "new-child",
                "--spec",
                "fix it",
                "--agent",
                "codex",
                "--name",
                "lobster",
                "--environment",
                "local",
                "--task-title",
                "Fix",
                "--model",
                "sonnet",
            ]
        )
        == 0
    )
    m, p, timeout = calls[-1]
    assert m == "orchestration.worker-start" and timeout >= 60
    assert p == {
        "agent": "codex",
        "spec": "fix it",
        "title": "Fix",  # WorkerStartParams.title (orca --task-title)
        "model": "sonnet",
        "worktree_name": "lobster",
    }
    out = capsys.readouterr().out
    assert out.startswith("dispatch=dsp_1 task=task_1 run=run_1 state=ready")

    monkeypatch.setenv("PEPO_WORKTREE_ID", "wt_cur")
    assert (
        main(
            [
                "orchestration",
                "worker-start",
                "--worktree",
                "new-child",
                "--task",
                "task_9",
                "--worktree",
                "current",
                "--surface",
                "chat",
                "--item",
                "4",
            ]
        )
        == 0
    )
    assert calls[-1][1] == {
        "mode": "chat",
        "task_id": "task_9",
        "worktree_id": "wt_cur",
        "item": 4,
    }
    monkeypatch.delenv("PEPO_WORKTREE_ID")
    with pytest.raises(SystemExit):
        main(["orchestration", "worker-start"])


def test_send_maps_report_flags(calls, tmp_path):
    calls.replies["orchestration.send"] = {"message": {"id": "msg_1", "to_handle": "terminal:c"}}
    body = tmp_path / "body.txt"
    body.write_text("line one\nline two")
    assert (
        main(
            [
                "orchestration",
                "send",
                "--type",
                "worker_done",
                "--subject",
                "done",
                "--body-file",
                str(body),
                "--task-id",
                "task_1",
                "--dispatch-id",
                "dsp_1",
                "--outcome",
                "succeeded",
                "--files-modified",
                "a.py, b.py",
                "--from",
                "x",
            ]
        )
        == 0
    )
    m, p, _ = calls[-1]
    assert m == "orchestration.send"
    assert p == {
        "to": "coordinator",
        "subject": "done",
        "body": "line one\nline two",
        "type": "worker_done",
        "priority": "normal",
        "payload": {
            "task_id": "task_1",
            "dispatch_id": "dsp_1",
            "outcome": "succeeded",
            "files_modified": ["a.py", "b.py"],
        },
    }
    done = ["orchestration", "send", "--type", "worker_done", "--subject", "x"]
    with pytest.raises(SystemExit):  # worker_done requires --outcome
        main([*done, "--body", "b"])
    with pytest.raises(SystemExit):  # ... and a body
        main([*done, "--outcome", "succeeded"])
    assert (
        main(
            [
                "orchestration",
                "send",
                "--to",
                "dispatch:dsp_1",
                "--subject",
                "s",
                "--body",
                "b",
                "--thread-id",
                "msg_0",
                "--priority",
                "high",
            ]
        )
        == 0
    )
    assert calls[-1][1] == {
        "to": "dispatch:dsp_1",
        "subject": "s",
        "body": "b",
        "type": "status",
        "priority": "high",
        "thread_id": "msg_0",
    }


def test_check_prints_banners(calls, capsys):
    msg = {
        "id": "msg_1",
        "seq": 1,
        "from_handle": "terminal:term_w",
        "to_handle": "terminal:c",
        "subject": "tests pass",
        "body": "All green.",
        "type": "worker_done",
        "priority": "normal",
        "read": True,
        "created_at": 1,
    }
    calls.replies["orchestration.check"] = {"messages": [msg]}
    assert main(["orchestration", "check", "--terminal", "terminal:c"]) == 0
    out = capsys.readouterr().out
    assert "--- Orchestration Messages (1) ---" in out
    assert "From: TERMINAL:TERM_W (terminal:term_w) (worker_done)" in out
    calls.replies["orchestration.check"] = {"messages": [{**msg, "from_worktree_name": "lobster"}]}
    assert main(["orchestration", "check"]) == 0
    out = capsys.readouterr().out
    assert "From: TERMINAL:TERM_W (terminal:term_w) in worktree lobster (worker_done)" in out
    assert "Subject: tests pass" in out and "pepo orchestration reply --id msg_1" in out
    calls.replies["orchestration.check"] = {"messages": []}
    assert main(["orchestration", "check", "--peek"]) == 0
    assert calls[-1][1] == {"peek": True}
    assert "No messages." in capsys.readouterr().out


def test_ask_reply_inbox_tasks(calls, capsys, monkeypatch):
    calls.replies["orchestration.ask"] = {"answer": None, "timed_out": False}
    assert main(["orchestration", "ask", "--question", "Which?", "--options", "a, b"]) == 0
    assert calls[-1][1] == {"question": "Which?", "options": ["a", "b"], "timeout_s": 0}
    assert "Question sent." in capsys.readouterr().out
    calls.replies["orchestration.ask"] = {"answer": "a", "timed_out": False}
    assert main(["orchestration", "ask", "--question", "Q", "--wait", "--timeout-ms", "5000"]) == 0
    assert calls[-1][1]["timeout_s"] == 5 and calls[-1][2] == 35
    assert capsys.readouterr().out.strip().endswith("a")

    calls.replies["orchestration.reply"] = {"message": {"id": "msg_2", "to_handle": "x"}}
    assert main(["orchestration", "reply", "--id", "msg_1", "--body", "yes"]) == 0
    assert calls[-1][1] == {"message_id": "msg_1", "body": "yes"}

    calls.replies["orchestration.inbox"] = {"messages": []}
    assert main(["orchestration", "inbox", "--run", "run_1", "--unread"]) == 0
    assert calls[-1][1] == {"unread_only": True, "run_id": "run_1", "limit": 50}

    calls.replies["orchestration.run-current"] = {"run": {"id": "run_7"}}
    calls.replies["orchestration.task-create"] = {
        "id": "task_1",
        "status": "pending",
        "spec": "s",
        "title": None,
    }
    assert main(["orchestration", "task-create", "--spec", "s", "--deps", '["task_0"]']) == 0
    assert calls[-1][1] == {"run_id": "run_7", "spec": "s", "deps": ["task_0"]}
    calls.replies["orchestration.task-list"] = {"tasks": []}
    assert main(["orchestration", "task-list", "--ready", "--brief"]) == 0
    assert calls[-1][1] == {"status": ["ready"]}
    calls.replies["orchestration.task-update"] = {"id": "task_1", "status": "failed"}
    assert (
        main(
            [
                "orchestration",
                "task-update",
                "--id",
                "task_1",
                "--status",
                "failed",
                "--result",
                "cancelled",
            ]
        )
        == 0
    )
    assert calls[-1][1] == {"task_id": "task_1", "status": "failed", "result": "cancelled"}
    with pytest.raises(SystemExit):
        main(["orchestration", "task-update", "--id", "t", "--note", "x", "--status", "failed"])
    calls.replies["orchestration.task-update"] = {"id": "task_w", "status": "dispatched"}
    assert main(["orchestration", "task-update", "--note", "halfway"]) == 0
    assert calls[-1][1] == {"note": "halfway"}  # the daemon knows the worker's active Task
    calls.replies["orchestration.worker-list"] = {"dispatches": [dispatch()]}
    assert main(["orchestration", "worker-list", "--active"]) == 0
    out = capsys.readouterr().out
    assert "dispatch=dsp_1 task=task_1 state=ready worktree=wt_w" in out
    calls.replies["orchestration.worker-list"] = {"dispatches": [dispatch(worktree_name="lobster")]}
    assert main(["orchestration", "worker-list"]) == 0
    assert "worktree=lobster" in capsys.readouterr().out
