"""`pepo orchestration` v2.8: all 31 commands against a fake daemon whose params and results are
checked with the contract models, so a field the CLI sends or reads really exists."""

from __future__ import annotations

import json
import re
import shlex
from typing import Any

import pytest

from pepo.cli.main import build_parser, main
from pepo.cli.orchestration import transport
from pepo.contracts.rpc import METHODS, ErrorCode, MutationParams, RpcError

T0 = 1_765_600_000_000  # a fixed past day: prints with its date

COMMANDS = """run-create run-use run-current run-list run-show task-create task-list task-update
worker-start worker-list worker-show worker-read worker-stop worker-keep-open worker-release
worker-abandon approve deny send reply ask check inbox gate-create gate-resolve gate-list dispatch
dispatch-show brief request-show reset""".split()

READ_ONLY = {
    "run-current",
    "run-list",
    "run-show",
    "task-list",
    "worker-list",
    "worker-show",
    "worker-read",
    "inbox",
    "gate-list",
    "dispatch-show",
    "brief",
    "request-show",
}


def run(**kw: Any) -> dict[str, Any]:
    base = {"id": "run_1", "objective": "Login page", "created_at": T0, "updated_at": T0}
    return base | kw


def task(**kw: Any) -> dict[str, Any]:
    base = {"id": "task_1", "run_id": "run_1", "spec": "fix\n  the login", "created_at": T0}
    return base | {"status": "ready"} | kw


def dispatch(**kw: Any) -> dict[str, Any]:
    return {
        "id": "dsp_1",
        "run_id": "run_1",
        "task_id": "task_1",
        "status": "dispatched",
        "worker_state": "ready",
        "assignee_handle": "terminal:term_w",
        "terminal_id": "term_w",
        "worktree_id": "wt_w",
        "worktree_name": "wk-login",
        "agent": "claude",
        "mode": "terminal",
        "created_at": T0,
        "updated_at": T0,
    } | kw


def view(d: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
    return {"dispatch": d or dispatch(), "liveness": "live"} | kw


def message(**kw: Any) -> dict[str, Any]:
    return {
        "id": "msg_77",
        "seq": 1,
        "from_handle": "terminal:term_w",
        "to_handle": "chat:c",
        "subject": "hi",
        "created_at": T0,
    } | kw


def gate(**kw: Any) -> dict[str, Any]:
    base = {"id": "gate_1", "task_id": "task_1", "asker": "chat:c", "question": "Stripe or Toss?"}
    return base | {"created_at": T0, "options": ["Stripe", "Toss"]} | kw


def approval(**kw: Any) -> dict[str, Any]:
    base = {"id": "apr_1", "dispatch_id": "dsp_1", "title": "rm -rf build", "created_at": T0}
    return base | {"tool": "Bash"} | kw


class FakeDaemon:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], float]] = []
        self.replies: dict[str, Any] = {}
        self.errors: dict[str, list[Exception]] = {}

    def rpc(self, method: str, params: dict[str, Any], timeout: float) -> Any:
        wants, gives = METHODS[method]
        wants.model_validate(params)  # extra="forbid": an invented field fails here
        self.calls.append((method, dict(params), timeout))
        if self.errors.get(method):
            raise self.errors[method].pop(0)
        reply = self.replies[method]
        reply = reply(params) if callable(reply) else reply
        return gives.model_validate(reply).model_dump(mode="json")

    def last(self) -> tuple[str, dict[str, Any]]:
        """The last call, without its request id."""
        method, params, _ = self.calls[-1]
        return method.removeprefix("orchestration."), {
            k: v for k, v in params.items() if k != "request_id"
        }


@pytest.fixture
def daemon(monkeypatch):
    d = FakeDaemon()
    monkeypatch.setattr(transport, "rpc", d.rpc)
    monkeypatch.setattr(transport, "sleep", lambda s: None)
    monkeypatch.setenv("PEPO_WORKTREE_ID", "wt_here")  # a pepo terminal's own worktree
    return d


@pytest.fixture
def cli(daemon, capsys):
    """cli("worker-list", "--active") -> (exit code, stdout, stderr)"""

    def call(*words: str) -> tuple[int, str, str]:
        try:
            code = main(["orchestration", *words])
        except SystemExit as e:
            code = int(e.code or 0)
        got = capsys.readouterr()
        return code, got.out.rstrip("\n"), got.err.rstrip("\n")

    return call


@pytest.fixture
def ok(daemon, cli):
    """Answer `reply` to the command and return its stdout; it must succeed."""

    def call(reply: Any, *words: str) -> str:
        method = f"orchestration.{words[0]}"
        daemon.replies[method] = reply
        code, out, err = cli(*words)
        assert (code, err) == (0, "")
        assert daemon.calls[-1][0] == method
        return out

    return call


# ------------------------------------------------------------------ the list


def _commands() -> dict[str, Any]:
    root = build_parser()
    orch = next(a for a in root._actions if a.choices and "orchestration" in a.choices)
    sub = orch.choices["orchestration"]
    return next(a for a in sub._actions if a.choices).choices


def test_the_31_commands_and_their_shared_flags():
    got = _commands()
    assert sorted(got) == sorted(COMMANDS) and len(COMMANDS) == 31
    for name, p in got.items():
        flags = {o for a in p._actions for o in a.option_strings}
        assert {"--json", "--full", "--from", "--environment", "--dispatch-capability"} <= flags
        assert ("--retry-request" in flags) == (name not in READ_ONLY), name
        # the daemon records a receipt for exactly the same ones
        params = METHODS[f"orchestration.{name}"][0]
        assert issubclass(params, MutationParams) == (name not in READ_ONLY), name


def test_orca_flags_that_do_not_apply_here(cli, daemon, ok):
    daemon.replies["orchestration.worker-list"] = {"dispatches": []}
    assert cli("worker-list", "--environment", "local", "--from", "x")[0] == 0
    for words in (
        ["worker-start", "--spec", "x", "--on", "mac"],
        ["worker-list", "--include-remote"],
        ["worker-list", "--on", "mac"],
        ["send", "--to", "bot:b", "--subject", "s", "--on-client", "mac"],
        ["reply", "--id", "m", "--body", "b", "--on", "mac"],
        ["request-show", "--request", "req_1", "--on", "mac"],
    ):
        before = len(daemon.calls)
        code, out, err = cli(*words)
        assert code == 2 and len(daemon.calls) == before
        assert err.startswith("error: unsupported: --") and "no remote workers yet" in err


# ------------------------------------------------------------------ output


def test_worker_list_reads_like_the_example_in_docs_07(ok, daemon, monkeypatch):
    from datetime import datetime

    at = datetime.now().replace(hour=14, minute=32, second=10, microsecond=0)
    failed = dispatch(
        id="dsp_b2",
        task_id="task_search",
        worker_state="failed",
        auto_close_at=int(at.timestamp() * 1000),
        worktree_name="wk-search",
    )
    nxt = "pepo orchestration worker-read --dispatch dsp_b2"
    reply = {
        "dispatches": [dispatch(id="dsp_a1", task_id="task_login"), failed],
        "workers": [
            view(dispatch(id="dsp_a1", task_id="task_login"), terminal_state="active"),
            view(failed, terminal_state="reclaimable", next=nxt),
        ],
        "next": nxt,
        "scope": "bound",
    }
    out = ok(reply, "worker-list")
    assert out.splitlines() == [
        "dispatch=dsp_a1 task=task_login state=ready liveness=live agent=claude worktree=wk-login",
        "dispatch=dsp_b2 task=task_search state=failed liveness=live agent=claude"
        " terminalState=reclaimable autoCloseAt=14:32:10 worktree=wk-search",
        f"Next: {nxt}",
    ]
    assert daemon.last() == ("worker-list", {"limit": 100})
    got = json.loads(ok(reply, "worker-list", "--json"))
    assert got["ok"] is True and list(got["result"])[-1] == "next"
    row = got["result"]["workers"][1]
    assert row["dispatch"] == "dsp_b2" and datetime.fromisoformat(row["autoCloseAt"]) == (
        at.astimezone()
    )
    # --full is the record itself
    full = json.loads(ok(reply, "worker-list", "--json", "--full"))["result"]
    assert full["dispatches"][0]["assignee_handle"] == "terminal:term_w"
    assert "dispatch.assignee_handle=terminal:term_w" in ok(reply, "worker-list", "--full")


def test_worker_list_flags_and_rows(ok, cli, daemon):
    waiting = {"kind": "permission", "text": "Bash: rm -rf build", "approval_id": "apr_1"}
    reply = {
        "dispatches": [],
        "workers": [view(waiting=waiting, next="do this"), view(dispatch(supervised=False))],
        "next_cursor": "c2",
        "scope": "all",
    }
    out = ok(
        reply,
        *shlex.split("worker-list --run run:run_9 --terminal-state retained --limit 5 --cursor c1"),
    )
    assert daemon.last()[1] == {
        "run_id": "run_9",
        "terminal_state": "retained",
        "limit": 5,
        "cursor": "c1",
    }
    lines = out.splitlines()
    assert lines[0] == "scope=all nextCursor=c2"
    assert 'waitingFor="permission: Bash: rm -rf build" prompt=apr_1' in lines[1]
    assert 'next="do this"' in lines[1] and "supervised=false" in lines[2]
    assert ok({"dispatches": []}, "worker-list", "--active") == "workers=none"
    assert daemon.last()[1] == {"active_only": True, "limit": 100}
    assert cli("worker-list", "--limit", "101")[0] == 2
    assert cli("worker-list", "--terminal-state", "gone")[0] == 2


def test_text_from_agents_cannot_write_to_the_terminal(ok):
    evil = "ok\x1b]0;pwn\x07\x9b2J"
    out = ok({"messages": [message(subject=evil, body=evil)]}, "check")
    assert "\x1b" not in out and "\x9b" not in out and "\\x1b]0;pwn\\x07\\x9b2J" in out
    out = ok(view(last_text=evil), "worker-show", "--dispatch", "dsp_1")
    assert not re.search(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]", out)
    read = {"dispatch_id": "dsp_1", "source": "terminal", "lines": [evil]}
    assert "\x1b" not in ok(read, "worker-read", "--dispatch", "dsp_1")
    out = ok({"messages": [message(subject=evil)]}, "inbox")
    assert "\x1b" not in out


def test_values_that_would_split_a_pair_are_quoted(ok):
    out = ok({"tasks": [task(title='a "b" c=d', deps=["task_0", "task_x"])]}, "task-list")
    assert out == r'task=task_1 status=ready title="a \"b\" c=d" deps=task_0,task_x'


# ------------------------------------------------------------------ runs, tasks, gates


def test_runs(ok, cli, daemon):
    assert ok(run(next="go"), "run-create", "--objective", "Login page") == (
        'run=run_1 objective="Login page"\nNext: go'
    )
    ok(run(), "run-use", "--id", "run:run_1")
    assert daemon.last() == ("run-use", {"run_id": "run_1"})
    assert ok({"run": None}, "run-current") == "run=none"
    assert ok({"run": run()}, "run-current").startswith("run=run_1 ")
    long = run(objective="x " * 200)
    out = ok({"runs": [long], "next_cursor": "n"}, "run-list", "--cursor", "c")
    assert daemon.last()[1] == {"limit": 10, "cursor": "c"}
    assert out.startswith("nextCursor=n\nrun=run_1 objective=") and out.endswith('…"')
    ok({"runs": []}, "run-list", "--full")
    assert daemon.last()[1] == {"limit": 100}
    detail = {
        "run": run(),
        "tasks": [
            task(status="completed", result="All green."),
            task(id="task_2", deps=["task_1"]),
        ],
        "workers": [view()],
        "gates": [gate()],
        "next": "Report to the user.",
    }
    assert ok(detail, "run-show", "--id", "run_1").splitlines() == [
        'run=run_1 objective="Login page"',
        'task=task_1 status=completed title="fix the login" result="All green."',
        'task=task_2 status=ready title="fix the login" deps=task_1',
        "dispatch=dsp_1 task=task_1 state=ready liveness=live agent=claude worktree=wk-login",
        'gate=gate_1 task=task_1 status=pending question="Stripe or Toss?" options=Stripe,Toss',
        "Next: Report to the user.",
    ]
    assert cli("run-create", "--objective", " ")[0] == 2


def test_tasks(ok, cli, daemon, tmp_path, monkeypatch):
    daemon.replies["orchestration.run-current"] = {"run": run(id="run_7")}
    spec = tmp_path / "s.md"
    spec.write_text("do it\nwell")
    out = ok(
        task(next="Start it."),
        "task-create",
        "--spec-file",
        str(spec),
        "--display-name",
        "Do",
        "--parent",
        "task_0",
    )
    assert out == "task=task_1 status=ready\nNext: Start it."
    assert daemon.last()[1] == {
        "run_id": "run_7",
        "spec": "do it\nwell",
        "title": "Do",
        "parent_id": "task_0",
    }
    for words, why in (
        (["--spec", "a", "--spec-file", str(spec)], "Use either --spec or --spec-file"),
        ([], "Missing --spec or --spec-file"),
        (["--spec", "a", "--deps", "task_1"], "Invalid --deps: must be a JSON array"),
        (["--spec", "a", "--deps", "[1]"], "Invalid --deps"),
        (["--spec-file", str(tmp_path / "no")], "Could not read"),
    ):
        code, _, err = cli("task-create", *words)
        assert code == 2 and err.startswith("error: invalid_argument: ") and why in err
    daemon.replies["orchestration.run-current"] = {"run": None}
    assert "run-create --objective" in cli("task-create", "--spec", "a")[2]

    out = ok({"tasks": [task(result="r1\nr2")], "run_id": "run_1"}, "task-list", "--full")
    assert out == "task_1 [ready] fix the login\n  Spec: fix\n      the login\n  Result: r1\n    r2"
    assert "Spec: fix the login" in ok({"tasks": [task()]}, "task-list", "--full", "--brief")
    assert ok({"tasks": []}, "task-list", "--ready", "--status", "failed") == "tasks=none"
    assert daemon.last()[1] == {"status": ["failed", "ready"]}

    ok(task(), "task-update", "--id", "task_1", "--status", "ready")
    for words in (
        ["--id", "t"],
        ["--id", "t", "--status", "failed", "--note", "x"],
        ["--note", "x", "--result", "y"],
        ["--status", "failed"],
    ):
        assert cli("task-update", *words)[0] == 2, words
    err = cli("task-update", "--id", "t", "--result", "y")[2]
    assert err == "error: invalid_argument: --result requires --status."
    out = ok(task(id="task_w", status="dispatched"), "task-update", "--note", "half way")
    assert out == 'task=task_w status=dispatched note="half way"'


def test_gates(ok, cli, daemon):
    ok(
        gate(task_status="blocked"),
        *shlex.split("""gate-create --task task_1 --question Which? --options '["a, b", "c"]'"""),
    )
    assert daemon.last()[1] == {
        "task_id": "task_1",
        "question": "Which?",
        "options": ["a, b", "c"],
    }
    out = ok(
        gate(status="resolved", resolution="Toss", task_status="ready", next="Start it."),
        *shlex.split("gate-resolve --id gate_1 --resolution Toss"),
    )
    assert out == "gate=gate_1 task=task_1 status=resolved taskStatus=ready\nNext: Start it."
    ok({"gates": [gate()]}, "gate-list", "--status", "pending", "--run", "r", "--task", "t")
    assert daemon.last()[1] == {"status": "pending", "run_id": "r", "task_id": "t"}
    assert cli("gate-create", "--task", "t", "--question", "q", "--options", "a,b")[0] == 2


# ------------------------------------------------------------------ worker-start


def started(**kw: Any) -> dict[str, Any]:
    d = kw.pop("dispatch", None) or dispatch()
    return {"dispatch": d, "worktree_id": "wt_w", "agent_session_id": "ag_w"} | kw


def test_worker_start_passes_every_option(ok, daemon, monkeypatch):
    import pepo.cli.project as project

    monkeypatch.setattr(project, "resolve_project", lambda ref: {"id": f"prj-{ref}"})
    out = ok(
        started(
            run_created=True,
            permission_mode="full-access",
            dispatch=dispatch(keep_open=True),
            warnings=["Codex cannot be interrupted."],
            next="pepo wakes you when workers report; end your turn when you're done.",
        ),
        *shlex.split(
            """worker-start --spec 'fix it' --task-title Fix --deps '["task_0"]' --parent task_p
            --run run_1 --agent codex --model gpt --effort high --surface chat --worktree new-child
            --name lobster --repo id:web --base-branch main --display-name Lob --comment memo
            --setup skip --keep-open --item 4 --for msg_q --timeout-ms 90000"""
        ),
    )
    assert daemon.last()[1] == {
        "spec": "fix it",
        "title": "Fix",
        "deps": ["task_0"],
        "parent_id": "task_p",
        "run_id": "run_1",
        "agent": "codex",
        "model": "gpt",
        "effort": "high",
        "mode": "chat",
        "worktree_name": "lobster",
        "project_id": "prj-web",
        "base_branch": "main",
        "display_name": "Lob",
        "comment": "memo",
        "setup": "skip",
        "keep_open": True,
        "item": 4,
        "for_message": "msg_q",
        "timeout_ms": 90000,
    }
    assert daemon.calls[-1][2] > 90 + 50  # the client outwaits the daemon
    assert out.splitlines() == [
        "dispatch=dsp_1 task=task_1 run=run_1 runCreated=true state=ready agent=claude"
        " mode=terminal permission=full-access terminal=term_w worktree=wk-login keptOpen=true",
        "Warning: Codex cannot be interrupted.",
        "Next: pepo wakes you when workers report; end your turn when you're done.",
    ]


def test_worker_start_leaves_the_choice_to_the_daemon(ok, daemon, monkeypatch):
    """No --surface, --agent or --worktree: the daemon knows who asks (a bot gets a chat), and
    which agent and worktree a retry or a borrowed terminal means. Else no --worktree is
    `current`, the caller's own (orca worker-start-method.ts:180)."""
    monkeypatch.delenv("PEPO_DEFAULT_AGENT", raising=False)
    ok(started(), "worker-start", "--spec", "x")
    assert daemon.last()[1] == {"spec": "x", "worktree_id": "wt_here"}
    ok(started(), "worker-start", "--spec", "x", "--worktree", "new-child")
    assert daemon.last()[1] == {"spec": "x"}
    ok(started(), "worker-start", "--task", "task_1", "--retry-of", "dispatch:dsp_0")
    assert daemon.last()[1] == {"task_id": "task_1", "retry_of": "dsp_0"}
    ok(started(), "worker-start", "--task", "task_1", "--terminal", "terminal:term_x")
    assert daemon.last()[1] == {"task_id": "task_1", "terminal_id": "term_x"}
    ok(started(), "worker-start", "--task", "t", "--retry-of", "d", "--worktree", "wt_5")
    assert daemon.last()[1]["worktree_id"] == "wt_5"
    ok(started(), *shlex.split("worker-start --task t --retry-of d --worktree new-child --name n"))
    want = {"task_id": "t", "retry_of": "d", "worktree_name": "n", "new_worktree": True}
    assert daemon.last()[1] == want
    monkeypatch.setenv("PEPO_DEFAULT_AGENT", "fake")
    ok(started(), "worker-start", "--spec", "x")
    assert daemon.last()[1] == {"spec": "x", "agent": "fake", "worktree_id": "wt_here"}


def test_worker_start_in_the_callers_own_worktree(ok, cli, daemon, monkeypatch, tmp_path):
    import pepo.cli._common as common

    root = tmp_path.resolve()
    trees = [{"id": "wt_main", "path": str(root)}, {"id": "wt_in", "path": str(root / "in")}]
    monkeypatch.setattr(common, "call", lambda method, params=None: {"worktrees": trees})
    (root / "in" / "src").mkdir(parents=True)
    monkeypatch.chdir(root / "in" / "src")
    monkeypatch.delenv("PEPO_WORKTREE_ID", raising=False)
    words = ["worker-start", "--spec", "x", "--worktree", "current"]
    ok(started(), *words)  # a chat has no such variable: the folder it works in
    assert daemon.last()[1]["worktree_id"] == "wt_in"
    monkeypatch.setenv("PEPO_WORKTREE_ID", "wt_env")
    ok(started(), *words)
    assert daemon.last()[1]["worktree_id"] == "wt_env"
    monkeypatch.delenv("PEPO_WORKTREE_ID")
    trees.clear()
    assert "you are not in a pepo worktree" in cli(*words)[2]


@pytest.mark.parametrize(
    "words, why",
    [
        ("", "Missing --task or --spec"),
        ("--spec ' '", "Missing --task or --spec"),
        ("--task t --spec s", "mutually exclusive"),
        ("--spec s --retry-of d", "--retry-of needs --task"),
        ("--task t --terminal x --agent claude", "--terminal continues the agent"),
        ("--task t --terminal x --model m", "cannot be applied when reusing"),
        ("--task t --terminal x --surface chat", "cannot be applied when reusing"),
        ("--task t --terminal x --worktree new-child", "cannot combine with new-worktree"),
        ("--task t --terminal x --name n", "cannot combine with new-worktree"),
        ("--spec s --worktree wt_1 --name n", "apply only to new-child or new-top-level"),
        ("--spec s --repo web", "apply only to new-child or new-top-level"),  # current by default
        ("--spec s --worktree current --setup run", "apply only to new-child or new-top-level"),
        ("--spec s --effort high", "--effort requires --model"),
        ("--spec s --for ' '", "--for needs a message id"),
        ("--spec s --deps nope", "Invalid --deps"),
        ("--spec s --timeout-ms 999999999999", "--timeout-ms must be at most"),
    ],
)
def test_worker_start_refusals_send_nothing(cli, daemon, monkeypatch, words, why):
    monkeypatch.delenv("PEPO_WORKTREE_ID", raising=False)
    code, out, err = cli("worker-start", *shlex.split(words))
    assert code == 2 and why in err and not daemon.calls


def test_worker_start_exit_codes(cli, daemon):
    key = "orchestration.worker-start"
    dead = dispatch(worker_state="failed", last_error="claude: command not found")
    daemon.replies[key] = started(dispatch=dead, state="failed", agent_session_id=None)
    code, out, err = cli("worker-start", "--spec", "x")
    assert (code, err) == (1, "error: start_failed: claude: command not found")
    assert "state=failed" in out and 'lastError="claude: command not found"' in out
    code, out, _ = cli("worker-start", "--spec", "x", "--json")
    assert code == 1 and json.loads(out)["ok"] is False

    # its agent runs, only the first turn was not seen: never a reason to start it again
    daemon.replies[key] = started(state="start_unknown")
    code, out, err = cli("worker-start", "--spec", "x")
    assert code == 0 and err.startswith("warning: turn_start_unobserved:")
    assert "don't resend or abandon it" in out and "worker-show --dispatch dsp_1`" in out
    assert cli("worker-start", "--spec", "x", "--full")[0] == 1
    daemon.replies[key] = started(state="start_unknown", agent_session_id=None)
    code, _, err = cli("worker-start", "--spec", "x")
    assert code == 1 and err.startswith("error: start_outcome_unknown:")

    # --keep-open that did not hold is said, with the command that does it
    daemon.replies[key] = started()
    code, out, err = cli("worker-start", "--spec", "x", "--keep-open")
    assert code == 1 and "state=ready" in out
    assert err.endswith("Run `pepo orchestration worker-keep-open --dispatch dsp_1`.")

    daemon.errors[key] = [RpcError(ErrorCode.REFUSED, "Task task_1 failed 3 times.")]
    assert cli("worker-start", "--task", "task_1") == (
        2,
        "",
        "error: refused: Task task_1 failed 3 times.",
    )


def test_a_refusal_prints_the_daemons_next_step(cli, daemon):
    key = "orchestration.worker-start"
    step = "pepo orchestration worker-show --dispatch dsp_7"
    error = RpcError(
        ErrorCode.BAD_STATE, "Task task_1 is failed.", {"code": "task_not_startable", "next": step}
    )
    daemon.errors[key] = [error, error]
    code, out, err = cli("worker-start", "--task", "task_1")
    assert (code, out) == (2, f"Next: {step}")
    assert err == "error: task_not_startable: Task task_1 is failed."
    got = json.loads(cli("worker-start", "--task", "task_1", "--json")[1])
    assert got["error"]["data"]["next"] == step
    # cut off by a restart: not a refusal, nobody knows how far it got
    daemon.errors[key] = [RpcError(ErrorCode.BAD_STATE, "m", {"code": "operation_unknown"})]
    assert cli("worker-start", "--task", "task_1", "--retry-request", "req_1")[0] == 1


# ------------------------------------------------------------------ one worker


def test_worker_show(ok, daemon):
    d = dispatch(
        worker_state="failed", assignee_handle=None, terminal_id=None, last_error="no such agent"
    )
    reply = view(
        d,
        liveness="exited",
        phase="exited",
        helpers=["dsp_2"],
        approvals=[approval()],
        warnings=["w"],
        next="pepo orchestration worker-release --dispatch dsp_1",
    )
    lines = ok(reply, "worker-show", "--dispatch", "dispatch:dsp_1").splitlines()
    assert daemon.last() == ("worker-show", {"dispatch_id": "dsp_1"})
    assert lines[0].startswith("dispatch=dsp_1 task=task_1 run=run_1 state=failed phase=exited")
    assert 'lastError="never started: no such agent"' in lines[0] and "helpers=dsp_2" in lines[0]
    assert lines[1].startswith('prompt=apr_1 tool=Bash title="rm -rf build" since=2025-12-13T')
    assert lines[2:] == ["Warning: w", "Next: pepo orchestration worker-release --dispatch dsp_1"]


def test_worker_read(ok, daemon):
    entries = [
        {"role": "assistant", "text": "Looking."},
        {"role": "tool", "tool": "Bash", "text": '{"command": "ls"}'},
        {"role": "tool_result", "text": "a.py"},
    ]
    reply = {
        "dispatch_id": "dsp_1",
        "source": "transcript",
        "entries": entries,
        "cursor": "t:3",
        "archived": True,
        "liveness": "exited",
        "worker_state": "succeeded",
    }
    out = ok(
        reply,
        *shlex.split("worker-read --dispatch dsp_1 --source transcript --cursor t:0 --limit 9"),
    )
    assert daemon.last()[1] == {
        "dispatch_id": "dsp_1",
        "source": "transcript",
        "cursor": "t:0",
        "limit": 9,
    }
    assert out == (
        "dispatch=dsp_1 source=transcript state=succeeded liveness=exited archived=true"
        " cursor=t:3\n\n[assistant] Looking.\n\n"
        '[tool Bash] {"command": "ls"}\n\n[tool result] a.py'
    )
    got = json.loads(ok(reply, "worker-read", "--dispatch", "dsp_1", "--json"))["result"]
    assert got["entries"][1] == {"role": "tool", "text": '{"command": "ls"}', "tool": "Bash"}
    terminal = {
        "dispatch_id": "dsp_1",
        "source": "terminal",
        "lines": ["$ ls", "a.py"],
        "fallback_reason": "no transcript",
    }
    out = ok(terminal, "worker-read", "--dispatch", "dsp_1")
    assert daemon.last()[1] == {"dispatch_id": "dsp_1"}
    assert 'fallbackReason="no transcript"' in out and out.endswith("\n\n$ ls\na.py")
    assert ok({**terminal, "lines": []}, "worker-read", "--dispatch", "d").endswith(
        "No terminal output returned."
    )


def test_stop_release_keep_open_abandon(ok, cli, daemon):
    out = ok(
        {
            "dispatch_id": "dsp_1",
            "state": "stopped",
            "process_action": "closed_agent_terminal",
            "helpers": ["dsp_2"],
            "kept_helpers": ["dsp_3"],
        },
        "worker-stop",
        "--dispatch",
        "dsp_1",
    )
    assert out == (
        "dispatch=dsp_1 state=stopped processAction=closed_agent_terminal helpers=dsp_2"
        " keptOpenHelpers=dsp_3"
    )
    daemon.replies["orchestration.worker-stop"] = {"dispatch_id": "dsp_1", "state": "stop_unknown"}
    code, out, err = cli("worker-stop", "--dispatch", "dsp_1")
    assert code == 1 and "state=stop_unknown" in out
    assert err == "error: stop_unknown: Stop of dsp_1 is unconfirmed."
    retained = {"dispatch_id": "dsp_1", "state": "retained", "reason": "user_requested"}
    for name in ("worker-keep-open", "worker-release"):
        out = ok(retained, name, "--dispatch", "dsp_1")
        assert out == "dispatch=dsp_1 state=retained reason=user_requested processAction=none"
    daemon.replies["orchestration.worker-release"] = retained | {"state": "release_unknown"}
    assert cli("worker-release", "--dispatch", "dsp_1")[0] == 1
    out = ok(
        {"dispatch_id": "dsp_1", "state": "abandoned", "warnings": ["It may still run."]},
        "worker-abandon",
        "--dispatch",
        "dsp_1",
    )
    assert out == "dispatch=dsp_1 state=abandoned\nWarning: It may still run."


@pytest.mark.parametrize("name, decision", [("deny", "deny"), ("approve", "allow")])
def test_answers_to_a_permission_prompt(ok, cli, daemon, name, decision):
    words = [name, "--dispatch", "dsp_1", "--prompt", "apr_1", "--reason", "only build/"]
    out = ok({"approval": approval(decision=decision, reason_delivered=True)}, *words)
    assert daemon.last() == (
        name,
        {"dispatch_id": "dsp_1", "approval_id": "apr_1", "reason": "only build/"},
    )
    assert out == (
        f'dispatch=dsp_1 prompt=apr_1 decision={decision} title="rm -rf build"'
        ' reason="given with the answer"'
    )
    out = ok({"approval": approval(), "reason_message_id": "msg_2"}, *words)
    assert 'reason="sent to the worker as message msg_2"' in out
    assert cli(*words[:-1], " ")[0] == 2
    assert cli(*words[:-2])[0] == 2
    # the first answer won: the daemon's own code is the one shown
    daemon.errors[f"orchestration.{name}"] = [
        RpcError(ErrorCode.CONFLICT, "The user already answered it.", {"code": "approval_closed"})
    ]
    assert cli(*words)[2] == "error: approval_closed: The user already answered it."


# ------------------------------------------------------------------ mail


def test_send_interrupt_like_the_example_in_docs_07(ok, daemon, tmp_path):
    note = tmp_path / "note.md"
    note.write_text("Use the email form.")
    words = shlex.split("send --to dispatch:dsp_a1 --interrupt --subject 'Use email login'")
    out = ok(
        {"message": message(), "interrupt": "stop requested"}, *words, "--body-file", str(note)
    )
    assert out == "message=msg_77 to=dispatch:dsp_a1\ninterrupt: stop requested"
    assert daemon.last()[1] == {
        "to": "dispatch:dsp_a1",
        "subject": "Use email login",
        "body": "Use the email form.",
        "type": "status",
        "priority": "normal",
        "interrupt": True,
    }
    assert ok({"message": message()}, *words).endswith(
        "interrupt: unavailable; sent as normal mail"
    )
    got = json.loads(ok({"message": message(), "interrupt": "stop requested"}, *words, "--json"))
    assert got["result"] == {
        "message": "msg_77",
        "to": "dispatch:dsp_a1",
        "interrupt": "stop requested",
    }


def test_send_to_bots_groups_and_finished_workers(ok, cli, daemon, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ok(
        {"message": message()},
        *shlex.split(
            "send --to bot:ana --type handoff --chat new --item 3 --file a.md --file /b.md"
            " --subject s"
        ),
    )
    sent = daemon.last()[1]
    assert (sent["chat"], sent["item"]) == ("new", 3)
    assert sent["files"] == [f"{tmp_path.resolve()}/a.md", "/b.md"]
    out = ok(
        {"messages": [message(id="m1"), message(id="m2")], "warnings": ["dsp_9 was skipped."]},
        "send",
        "--to",
        "@all",
        "--subject",
        "s",
    )
    assert out == "messages=m1,m2 to=@all recipients=2\nWarning: dsp_9 was skipped."
    follow_up = started(
        dispatch=dispatch(id="dsp_2", follow_up_of="dsp_1"), delivery="reopened", next="End."
    )
    words = shlex.split("send --to dispatch:dsp_1 --item 3 --for msg_q --subject s --body more")
    out = ok({"follow_up": follow_up}, *words)
    assert daemon.last()[1]["for_message"] == "msg_q"
    assert daemon.calls[-1][2] >= 110  # it may start an agent
    assert out.startswith("delivery=reopened followUpOf=dsp_1 dispatch=dsp_2 task=task_1")
    assert out.endswith("\nNext: End.")
    ok(
        {"message": message()},
        *shlex.split("send --to dispatch:d --subject s --delivery immediate"),
    )
    assert daemon.last()[1]["delivery"] == "immediate"
    # a follow-up whose start failed is a failed start
    daemon.replies["orchestration.send"] = {"follow_up": {**follow_up, "state": "failed"}}
    assert cli(*words)[0] == 1


@pytest.mark.parametrize(
    "words, why",
    [
        ("--type worker_done --outcome succeeded", "worker_done body is empty"),
        ("--type worker_done --outcome succeeded --body ' '", "worker_done body is empty"),
        ("--type worker_done --body b", "worker_done requires --outcome"),
        ("--body b --outcome failed", "--outcome is only valid with --type worker_done"),
        ("--type worker_done --outcome failed --body b --to @all", "cannot target a group"),
        ("--to run:r --interrupt", "--interrupt requires --to dispatch:<id>"),
        ("--to dispatch:d --interrupt --delivery immediate", "cannot be combined with --interrupt"),
        ("--to dispatch:d --interrupt --type escalation", "--interrupt cannot be used with --type"),
        ("--to run:r --for msg", "--for requires --to dispatch:<id>"),
        ("--to dispatch:d --for ''", "--for needs a message id"),
        ("--to bot:b --delivery immediate", "--delivery immediate requires --to dispatch:<id>"),
        ("--to dispatch:d --delivery immediate --item 3", "cannot be combined with --item"),
        ("--payload '{}' --task-id t", "Use either --payload or structured payload flags"),
        ("--payload '[]'", "--payload takes a JSON object"),
        ("--body b --body-file f", "Use either --body or --body-file"),
    ],
)
def test_send_refusals_send_nothing(cli, daemon, words, why):
    code, _, err = cli("send", "--subject", "s", *shlex.split(words))
    assert code == 2 and why in err and not daemon.calls


def test_check(ok, cli, daemon):
    worker_done = message(type="worker_done", body="All green.", payload={"outcome": "succeeded"})
    out = ok({"messages": [worker_done], "next": "Finish the rest of your mail."}, "check")
    assert daemon.last()[1] == {}
    assert "--- Orchestration Messages (1) ---" in out and "All green." in out
    assert out.endswith("\nNext: Finish the rest of your mail.")
    got = json.loads(ok({"messages": [worker_done]}, "check", "--json"))["result"]["messages"]
    assert got == [
        {
            "id": "msg_77",
            "type": "worker_done",
            "from": "terminal:term_w",
            "subject": "hi",
            "body": "All green.",
            "payload": {"outcome": "succeeded"},
        }
    ]
    ok({"messages": []}, "check", "--all", "--types", "worker_done, question")
    assert daemon.last()[1] == {"all": True, "types": ["worker_done", "question"]}
    assert cli("check", "--types", "nope")[0] == 2
    assert cli("check", "--peek", "--all")[0] == 2
    assert cli("check", "--wait", "--timeout-ms", "1800001")[0] == 2
    # orca's caller flags
    ok({"messages": []}, *shlex.split("check --unread --terminal t --run r --ack d --format"))
    assert daemon.last()[1] == {}


def test_check_wait_keeps_saying_it_is_alive(cli, daemon, monkeypatch):
    import time

    monkeypatch.setenv("PEPO_KEEPALIVE_INTERVAL_MS", "10")

    def slow(params):
        time.sleep(0.15)
        return {"messages": [], "timed_out": True}

    daemon.replies["orchestration.check"] = slow
    code, out, err = cli("check", "--wait", "--timeout-ms", "20000", "--types", "worker_done")
    assert (code, out) == (0, "Wait timed out; no messages were consumed.")
    beats = [json.loads(line) for line in err.splitlines()]
    assert len(beats) >= 2 and beats[0]["_keepalive"] is True and beats[0]["deadlineMs"] == 20000
    assert daemon.last()[1] == {"wait": True, "timeout_ms": 20000, "types": ["worker_done"]}
    assert daemon.calls[-1][2] > 20
    monkeypatch.delenv("PEPO_KEEPALIVE_INTERVAL_MS")
    from pepo.cli.orchestration.mail import _keepalive_interval_s

    assert _keepalive_interval_s() == 15


def test_inbox(ok, daemon):
    long = message(
        body="y" * 250, read=True, payload={"task_id": "task_1", "secret": "x"}, type="escalation"
    )
    out = ok({"messages": [long, message(id="msg_78")]}, "inbox", "--terminal", "run:run_1")
    assert daemon.last()[1] == {"unread_only": False, "handle": "run:run_1", "limit": 50}
    head, body, second, _ = out.splitlines()
    assert head == "  msg_77  escalation   terminal:term_w -> chat:c task_id=task_1"
    assert body == f"    hi  · {'y' * 200}… (truncated; --full)"
    assert second.startswith("* msg_78")
    got = json.loads(ok({"messages": [long]}, "inbox", "--json"))["result"]["messages"][0]
    assert got["handled"] is True and got["payload"] == {"task_id": "task_1"}
    assert "y" * 250 in ok({"messages": [long]}, "inbox", "--full", "--run", "run_1")
    assert daemon.last()[1]["run_id"] == "run_1"
    many = [message(id=f"m{i}") for i in range(5)]
    out = ok({"messages": many}, "inbox", "--limit", "2", "--unread")
    assert "m3" in out and "m4" in out and "m2" not in out
    assert ok({"messages": []}, "inbox") == "No messages."


def test_ask(ok, cli, daemon):
    nxt = "End your turn; pepo wakes you with the answer."
    asked = {"answer": None, "message_id": "msg_5", "next": nxt}
    assert ok(asked, "ask", "--question", "Which?", "--options", "a,b") == (
        f"Question msg_5 sent.\nNext: {nxt}"
    )
    assert daemon.last()[1] == {"question": "Which?", "options": ["a", "b"], "timeout_s": 0}
    assert ok({"answer": "a"}, "ask", "--resume", "msg_5", "--timeout-ms", "1500") == "a"
    assert daemon.last()[1] == {"resume": "msg_5", "timeout_s": 2}
    daemon.replies["orchestration.ask"] = {"answer": None, "timed_out": True, "message_id": "msg_5"}
    code, out, err = cli("ask", "--question", "Q", "--wait", "--timeout-ms", "5000")
    assert code == 1 and err.startswith("error: ask_timeout: ask timeout after 5000ms")
    assert out.splitlines() == [
        "Question msg_5 is still pending.",
        "Next: Resume waiting; do not ask again:"
        " pepo orchestration ask --resume msg_5 --timeout-ms 5000",
    ]
    for words in ("", "--question q --resume m", "--resume m --options a"):
        assert cli("ask", *shlex.split(words))[0] == 2


def test_reply(ok, cli, daemon):
    out = ok({"message": message(id="m2", to_handle="chat:x")}, "reply", "--id", "m", "--body", "y")
    assert out == "message=m2 to=chat:x"
    assert cli("reply", "--id", "m")[0] == 2
    assert cli("reply", "--id", "m", "--body", "")[0] == 2


# ------------------------------------------------------------------ dispatch, brief, reset


def test_dispatch_and_brief(ok, cli, daemon):
    d = dispatch(supervised=False, worker_state=None)
    out = ok(
        {"dispatch": d, "injected": True, "preamble": "You are\na worker"},
        *shlex.split("dispatch --task task_1 --to terminal:t --inject --return-preamble"),
    )
    assert daemon.last()[1] == {
        "task_id": "task_1",
        "to": "terminal:t",
        "inject": True,
        "return_preamble": True,
    }
    assert out == (
        "dispatch=dsp_1 task=task_1 status=dispatched worker=terminal:term_w injected=true"
        "\n\n--- Preamble ---\nYou are\na worker"
    )
    dry = {"dry_run": True, "preamble": "You are\na worker"}
    assert ok(dry, "dispatch", "--task", "t", "--dry-run") == "You are\na worker"
    assert "Missing --to" in cli("dispatch", "--task", "t")[2]
    first = dispatch(id="dsp_0", status="failed", last_error="exited")
    shown = {"dispatch": d, "attempts": [first, d], "preamble": "P"}
    assert ok(shown, "dispatch-show", "--task", "t", "--preamble") == "P"
    lines = ok({**shown, "preamble": None}, "dispatch-show", "--task", "t").splitlines()
    assert [x.split()[0] for x in lines] == ["dispatch=dsp_0", "dispatch=dsp_1"]
    assert ok({}, "dispatch-show", "--task", "t") == "No dispatch context found."
    brief = {"dispatch_id": "dsp_1", "task_id": "task_1", "text": "You are\na worker"}
    assert ok(brief, "brief", "--dispatch", "dsp_1") == "You are\na worker"


def test_reset_and_request_show(ok, cli, daemon):
    out = ok({"scope": "tasks", "removed": {"tasks": 3, "gates": 1}}, "reset", "--tasks")
    assert daemon.last()[1] == {"scope": "tasks"}
    assert out == "reset=tasks removed.tasks=3 removed.gates=1"
    assert cli("reset")[0] == 2 and cli("reset", "--all", "--tasks")[0] == 2
    out = ok(
        {
            "request_id": "req_1",
            "state": "completed",
            "method": "orchestration.worker-start",
            "interpretation": "The change took effect.",
            "next": "pepo orchestration worker-show --dispatch dsp_1",
        },
        "request-show",
        "--request",
        "req_1",
    )
    assert out == (
        "request=req_1 state=completed method=orchestration.worker-start\n"
        "The change took effect.\nNext: pepo orchestration worker-show --dispatch dsp_1"
    )
