"""v2.9 lane 1: the daemon honours what the settings page saves (docs/08 section 4, scene 14).

Workspace directory / Folder per project, a project's worktree location, local setup and archive
scripts with their command source, and the terminal settings the pty service reads."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from pepo.contracts.paths import PepoPaths
from pepo.contracts.testing import FakeDaemon
from pepo.git import real
from pepo.pty.rpc import default_shell_argv
from pepo.pty.service import PtyManager
from pepo.pty.vt import HISTORY_LINES
from pepo.settings import read_settings, update_settings
from pepo.workspace.hooks import RepoHooks, effective_script
from pepo.workspace.service import under_workspaces
from tests.git.helpers import make_repo
from tests.workspace.test_workspace import add_project, create, orca_yaml, svc


@pytest.fixture
async def daemon(tmp_path, monkeypatch):
    """A daemon whose workspaces folder is the default one (under a temp HOME), so the
    workspace_dir setting applies: only PEPO_WORKSPACES or other paths pin it."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("PEPO_WORKSPACES", raising=False)
    d = FakeDaemon.open(tmp_path)
    object.__setattr__(
        d,
        "paths",
        PepoPaths(
            home=d.paths.home,
            workspaces=Path.home() / "pepo" / "workspaces",
            skills_home=d.paths.skills_home,
            agent_home=d.paths.agent_home,
        ),
    )
    await d.setup_modules("workspace")
    yield d
    await d.service("workspace").shutdown()


async def update_project(d, project_id, **params):
    """project.update is for a person: the TUI."""
    return await d.invoke("project.update", {"project_id": project_id, **params}, client="tui")


def set_settings(d, **changes) -> None:
    update_settings(d.paths, changes)


async def test_workspace_directory_and_folder_per_project(daemon, tmp_path):
    p = await add_project(daemon, make_repo(tmp_path / "myrepo"))
    first = await create(daemon, p.id, "one")
    assert first["path"] == real(Path.home() / "pepo" / "workspaces" / "myrepo" / "one")

    custom = tmp_path / "custom"
    set_settings(daemon, workspace_dir=str(custom))
    second = await create(daemon, p.id, "two")
    assert second["path"] == real(custom / "myrepo" / "two")

    set_settings(daemon, nest_workspaces=False)
    third = await create(daemon, p.id, "three")
    assert third["path"] == real(custom / "three")
    # a worktree under the chosen folder counts as one pepo made (Claude's folder trust)
    assert under_workspaces(daemon, svc(daemon).get_worktree(third["id"]))
    main = [w for w in svc(daemon)._rows("SELECT * FROM worktrees") if w.is_main][0]
    assert not under_workspaces(daemon, main)


async def test_pepo_workspaces_wins_over_the_setting(daemon, tmp_path, monkeypatch):
    env_dir = tmp_path / "from-env"
    monkeypatch.setenv("PEPO_WORKSPACES", str(env_dir))
    object.__setattr__(
        daemon,
        "paths",
        PepoPaths(
            home=daemon.paths.home,
            workspaces=env_dir,
            skills_home=daemon.paths.skills_home,
            agent_home=daemon.paths.agent_home,
        ),
    )
    set_settings(daemon, workspace_dir=str(tmp_path / "ignored"))
    assert read_settings(daemon.paths).from_env["workspace_dir"] == "PEPO_WORKSPACES"
    p = await add_project(daemon, make_repo(tmp_path / "r"))
    wt = await create(daemon, p.id, "e")
    assert wt["path"] == real(env_dir / "r" / "e")


async def test_a_projects_worktree_location_wins(daemon, tmp_path):
    set_settings(daemon, workspace_dir=str(tmp_path / "global"))
    repo = make_repo(tmp_path / "r")
    p = await add_project(daemon, repo)
    await update_project(daemon, p.id, worktree_dir=str(tmp_path / "own"))
    wt = await create(daemon, p.id, "a")
    assert wt["path"] == real(tmp_path / "own" / "r" / "a")
    # a relative folder is relative to the project's checkout (orca: "Relative paths resolve from
    # this project root")
    await update_project(daemon, p.id, worktree_dir=".trees")
    rel = await create(daemon, p.id, "b")
    assert rel["path"] == real(repo / ".trees" / "r" / "b")
    # "" puts the setting back
    await update_project(daemon, p.id, worktree_dir="")
    back = await create(daemon, p.id, "c")
    assert back["path"] == real(tmp_path / "global" / "r" / "c")


def hook_settings(**kw):
    return {
        "setup_script": "",
        "archive_script": "",
        "setup_run_policy": "run-by-default",
        "command_source": "committed-only",
        **kw,
    }


async def test_local_setup_script_and_command_source(daemon, tmp_path):
    files = {"pepo.yaml": orca_yaml(setup="echo committed >> order.txt")}
    p = await add_project(daemon, make_repo(tmp_path / "r", files=files))
    local = "echo local >> order.txt"

    async def made(name, **hs):
        await update_project(daemon, p.id, hook_settings=hook_settings(**hs))
        wt = await create(daemon, p.id, name)
        state = await svc(daemon).wait_setup(wt["id"])
        out = Path(wt["path"]) / "order.txt"
        return state, out.read_text().split() if out.exists() else []

    state, ran = await made("a", setup_script=local)  # committed-only ignores the local one
    assert ran == ["committed"] and state["file"] == "pepo.yaml"
    state, ran = await made("b", setup_script=local, command_source="local-only")
    assert ran == ["local"] and state["file"] == "local settings"
    state, ran = await made("c", setup_script=local, command_source="run-both")
    assert ran == ["committed", "local"] and state["file"] == "pepo.yaml + local settings"
    state, ran = await made("d", command_source="local-only")  # nothing local: nothing runs
    assert state["status"] == "none" and ran == []


async def test_local_archive_script_runs_before_removal(daemon, tmp_path):
    marker = tmp_path / "archived.txt"
    p = await add_project(daemon, make_repo(tmp_path / "r"))
    await update_project(
        daemon,
        p.id,
        hook_settings=hook_settings(
            archive_script=f"echo $PEPO_WORKSPACE_NAME > {marker}", command_source="local-only"
        ),
    )
    wt = await create(daemon, p.id, "gone")
    res = await daemon.invoke("worktree.remove", {"worktree_id": wt["id"]})
    assert res["archive"]["status"] == "ok" and res["archive"]["file"] == "local settings"
    assert marker.read_text().strip() == "gone"


def test_effective_script_table():
    yaml = RepoHooks(file="pepo.yaml", setup="Y")
    cases = [
        (yaml, {"setup_script": "L"}, ("Y", "pepo.yaml")),
        (yaml, {"setup_script": "L", "command_source": "local-only"}, ("L", "local settings")),
        (
            yaml,
            {"setup_script": "L", "command_source": "run-both"},
            ("Y\n\nL", "pepo.yaml + local settings"),
        ),
        (None, {"setup_script": "L", "command_source": "run-both"}, ("L", "local settings")),
        (None, {"setup_script": "L"}, (None, None)),
        (yaml, None, ("Y", "pepo.yaml")),
        (yaml, {"command_source": "local-only"}, (None, None)),
    ]
    for committed, local, want in cases:
        assert effective_script("setup", committed, local) == want


def test_terminal_settings_reach_new_terminals(tmp_path, monkeypatch):
    d = FakeDaemon.open(tmp_path)
    monkeypatch.setenv("SHELL", "/bin/zsh")
    cc = SimpleNamespace(daemon=d)
    assert default_shell_argv(cc.daemon) == ["/bin/zsh", "-l"]
    set_settings(d, terminal_default_shell="/bin/bash", terminal_default_shell_args=["-i", "-l"])
    assert default_shell_argv(d) == ["/bin/bash", "-i", "-l"]
    set_settings(d, terminal_default_shell_args=[])
    assert default_shell_argv(d) == ["/bin/bash"]
    # scrollback: the daemon's history for the next terminal
    mgr = SimpleNamespace(daemon=d)
    assert PtyManager.history_lines(mgr) == HISTORY_LINES
    set_settings(d, terminal_scrollback_rows=25_000)
    assert PtyManager.history_lines(mgr) == 25_000
