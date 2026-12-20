"""Criterion 4: install the orchestration skill, then a terminal coordinator (fake agent in worktree
A) runs `pepo orchestration worker-start`; a worker starts in a new worktree nested under it,
reports worker_done, and the mail line shows on the coordinator's screen.
"""

from __future__ import annotations

import os
import shlex

import pytest

from .harness import PepoE2E, wait_for

WORKER_SPEC = (
    "!bash pepo orchestration send --type worker_done --subject 'tests pass'"
    " --body 'Ran the suite. All green.' --outcome succeeded"
)


@pytest.fixture
def run_world(make_world) -> PepoE2E:
    return make_world(FAKE_AGENT_SCENARIO="run")


def test_skill_install_writes_only_temp_dirs(run_world):
    w = run_world
    res = w.cli_json("skills", "install", "pepo-orchestration", "--json")
    canonical = w.root / "skills" / "pepo-orchestration"
    link = w.root / "agent-home" / ".claude" / "skills" / "pepo-orchestration"
    assert str(canonical / "SKILL.md") in res["installed"]
    assert str(link) in res["installed"]
    assert (canonical / "SKILL.md").read_text().startswith("---\nname: pepo-orchestration")
    assert link.is_symlink() and os.path.realpath(link) == os.path.realpath(canonical)
    assert (link / "SKILL.md").is_file()
    # listed as installed for claude
    listed = w.cli_json("skills", "list", "--json")
    rows = listed["skills"] if isinstance(listed, dict) else listed
    orch = next(s for s in rows if s["name"] == "pepo-orchestration")
    assert orch["installed"].get("claude") is True
    # nothing outside the temp root
    for res_path in res["installed"]:
        assert res_path.startswith(str(w.root)), res_path


def test_terminal_coordinator_starts_worker_and_reads_its_mail(run_world):
    w = run_world
    w.cli("skills", "install", "pepo-orchestration")
    repo = w.make_repo()
    prj = w.cli_json("project", "add", str(repo))
    wt_a = w.cli_json("worktree", "create", "--project", prj["id"], "--name", "alpha", "--json")
    prompt = (
        "!bash pepo orchestration worker-start --worktree new-child --agent fake --name lobster --spec "
        + (shlex.quote(WORKER_SPEC))
    )
    coord = w.cli_json(
        "agent", "launch", "--worktree", wt_a["id"], "--agent", "fake", "--json", prompt
    )

    def worker():
        return [
            a for a in w.call("agent.list", {})["agents"] if a["parent_session_id"] == coord["id"]
        ]

    try:
        wk = wait_for(worker, what="a worker nested under the coordinator")[0]
    except AssertionError as e:
        screen = w.screen(coord["terminal_id"])
        raise AssertionError(f"{e}\n--- coordinator screen ---\n{screen}") from None
    lobster = next(
        x for x in w.call("worktree.list", {})["worktrees"] if x["id"] == wk["worktree_id"]
    )
    assert lobster["name"] == "lobster" and lobster["project_id"] == prj["id"]
    assert lobster["id"] != wt_a["id"]
    assert (w.root / "workspaces" / "repo" / "lobster").is_dir()

    disp = w.rows("SELECT * FROM dispatch_contexts")[0]
    assert disp["creator_handle"] == f"terminal:{coord['terminal_id']}"
    wait_for(
        lambda: (
            w.rows("SELECT status FROM dispatch_contexts WHERE id=?", disp["id"])[0]["status"]
            == "completed"
        ),
        what="worker_done to complete the dispatch",
    )
    done = w.rows("SELECT * FROM messages WHERE type='worker_done'")[0]
    assert done["to_handle"] == f"terminal:{coord['terminal_id']}"

    def mail_on_screen():
        s = w.screen(coord["terminal_id"])
        return s if "Subject: tests pass" in s else None

    try:
        text = wait_for(mail_on_screen, what="the mail on the coordinator's screen")
    except AssertionError as e:
        raise AssertionError(f"{e}\n--- screen ---\n{w.screen(coord['terminal_id'])}") from None
    assert f"mail: You have 1 orchestration message ({done['id']})" in text
    assert "Ran the suite. All green." in text

    listed = w.cli_json("orchestration", "worker-list", "--json", "--full")
    assert listed["ok"] is True
    rows = listed["result"]["dispatches"]
    assert [(d["id"], d["status"]) for d in rows] == [(disp["id"], "completed")]
