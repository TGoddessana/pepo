import json

import pytest

import pepo.cli.project as cli_project
import pepo.cli.worktree as cli_worktree
from pepo.cli.main import main

PROJECTS = [{"id": "prj_1", "name": "acme/web", "path": "/r/web", "default_base": "main"}]
WORKTREES = [
    {"id": "wt_m", "project_id": "prj_1", "name": "main", "branch": "main", "path": "/r/web",
     "is_main": True},
    {"id": "wt_a", "project_id": "prj_1", "name": "feat", "branch": "feat",
     "path": "/ws/acme-web/feat", "is_main": False},
]  # fmt: skip


@pytest.fixture
def calls(monkeypatch):
    log: list[tuple[str, dict]] = []

    def fake_call(method, params=None):
        params = params or {}
        log.append((method, params))
        if method == "project.list":
            return {"projects": PROJECTS}
        if method == "worktree.list":
            return {"worktrees": WORKTREES}
        if method == "worktree.create":
            return {**WORKTREES[1], "setup": {"status": "none"}}
        if method == "project.add":
            return PROJECTS[0]
        return {"ok": True}

    monkeypatch.setattr(cli_project, "call", fake_call)
    monkeypatch.setattr(cli_worktree, "call", fake_call)
    return log


def test_worktree_create_orca_flags(calls, capsys):
    main(["worktree", "create", "--name", "feat", "--repo", "acme/web", "--base-branch", "dev",
          "--comment", "memo", "--setup", "skip", "--json"])  # fmt: skip
    method, params = calls[-1]
    assert method == "worktree.create"
    assert params == {
        "project_id": "prj_1",
        "name": "feat",
        "run_setup": False,
        "base": "dev",
        "comment": "memo",
    }
    assert json.loads(capsys.readouterr().out)["id"] == "wt_a"


def test_worktree_create_positional(calls):
    main(["worktree", "create", "prj_1", "feat", "--branch", "x/y", "--no-setup"])
    assert calls[-1][1] == {
        "project_id": "prj_1",
        "name": "feat",
        "run_setup": False,
        "branch": "x/y",
    }


def test_worktree_create_infers_project_from_cwd(calls, monkeypatch):
    monkeypatch.setattr(cli_worktree.os.path, "realpath", lambda p: "/ws/acme-web/feat/src")
    main(["worktree", "create", "next"])
    # v2.9: no --setup: the project's "When to run" decides in the daemon
    assert calls[-1] == ("worktree.create", {"project_id": "prj_1", "name": "next"})


def test_worktree_rm_selectors(calls, capsys):
    main(["worktree", "rm", "--worktree", "branch:feat", "--force"])
    assert calls[-1] == (
        "worktree.remove",
        {"worktree_id": "wt_a", "force": True, "delete_branch": False},
    )
    main(["worktree", "remove", "wt_zzz", "--delete-branch"])
    assert calls[-1][1]["worktree_id"] == "wt_zzz" and calls[-1][1]["delete_branch"] is True
    with pytest.raises(SystemExit):
        main(["worktree", "rm", "--worktree", "current"])
    with pytest.raises(SystemExit):
        main(["worktree", "rm", "nope"])


def test_worktree_list_plain(calls, capsys):
    main(["worktree", "list", "--project", "acme/web", "--plain"])
    assert calls[-1] == ("worktree.list", {"project_id": "prj_1"})
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("wt_m  main [main]") and len(lines) == 2


def test_project_commands(calls, capsys, tmp_path):
    main(["project", "add", str(tmp_path), "--name", "acme/web"])
    assert calls[-1] == ("project.add", {"path": str(tmp_path), "name": "acme/web"})
    main(["project", "list", "--plain"])
    assert "acme/web" in capsys.readouterr().out.splitlines()[-1]
    main(["project", "remove", "/r/web/src"])
    assert calls[-1] == ("project.remove", {"project_id": "prj_1"})
