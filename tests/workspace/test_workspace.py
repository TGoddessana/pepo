import shutil
from pathlib import Path

import pytest

from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.testing import FakeDaemon
from pepo.git import real
from pepo.workspace.hooks import parse_hooks
from tests.git.helpers import make_clone, make_repo, run


@pytest.fixture
async def daemon(tmp_path):
    d = FakeDaemon.open(tmp_path)
    await d.setup_modules("workspace")
    yield d
    await d.service("workspace").shutdown()


def svc(d):
    return d.service("workspace")


async def add_project(d, repo: Path, name: str | None = None):
    params = {"path": str(repo)}
    if name:
        params["name"] = name
    return await d.invoke("project.add", params)


async def create(d, project_id: str, name: str, **kw):
    return await d.invoke("worktree.create", {"project_id": project_id, "name": name, **kw})


SETUP_ENV_SCRIPT = (
    'printf "%s\\n%s\\n%s\\n%s\\n" "$ORCA_ROOT_PATH" "$ORCA_WORKTREE_PATH" '
    '"$ORCA_WORKSPACE_NAME" "$PEPO_WORKTREE_ID" > setup-env.txt\necho setup-ran'
)


def orca_yaml(setup: str | None = None, archive: str | None = None) -> str:
    lines = ["scripts:"]
    for key, script in (("setup", setup), ("archive", archive)):
        if script:
            lines.append(f"  {key}: |")
            lines += [f"    {ln}" for ln in script.splitlines()]
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ projects


async def test_project_add_records_main_checkout(daemon, tmp_path):
    repo = make_repo(tmp_path / "myrepo")
    p = await add_project(daemon, repo)
    assert p.name == "myrepo" and p.path == real(repo) and p.default_base == "main"
    wts = (await daemon.invoke("worktree.list", {})).worktrees
    assert len(wts) == 1
    main = wts[0]
    assert main.is_main and main.path == real(repo) and main.branch == "main"
    assert daemon.events_of("project.changed")[0]["project"]["id"] == p.id
    assert daemon.events_of("worktree.changed")[0]["worktree"]["is_main"] is True
    # adding again (also from a subdirectory) is a no-op
    (repo / "sub").mkdir()
    again = await add_project(daemon, repo / "sub", name="other")
    assert again.id == p.id
    assert len((await daemon.invoke("project.list", {})).projects) == 1


async def test_project_add_refuses_non_repo(daemon, tmp_path):
    (tmp_path / "plain").mkdir()
    with pytest.raises(RpcError) as e:
        await add_project(daemon, tmp_path / "plain")
    assert e.value.code == ErrorCode.INVALID_PARAMS


async def test_project_add_from_linked_worktree_uses_main(daemon, tmp_path):
    repo = make_repo(tmp_path / "r")
    run(repo, "worktree", "add", "-q", "-b", "side", str(tmp_path / "side"))
    p = await add_project(daemon, tmp_path / "side", name="acme/web")
    assert p.path == real(repo) and p.name == "acme/web"


async def test_project_default_base_from_origin_head(daemon, tmp_path):
    src = make_repo(tmp_path / "src", branch="develop")
    clone = make_clone(src, tmp_path / "clone")
    p = await add_project(daemon, clone)
    assert p.default_base == "origin/develop"
    wt = await create(daemon, p.id, "feat")
    assert wt["base"] == "origin/develop"


async def test_project_remove(daemon, tmp_path):
    repo = make_repo(tmp_path / "r")
    p = await add_project(daemon, repo)
    wt = await create(daemon, p.id, "a")
    await daemon.invoke("project.remove", {"project_id": p.id})
    assert (await daemon.invoke("project.list", {})).projects == []
    assert svc(daemon).get_worktree(wt["id"]) is None
    assert Path(wt["path"]).exists()  # forgetting a project leaves disk alone
    assert daemon.events_of("project.changed")[-1]["removed"] is True
    with pytest.raises(RpcError):
        await daemon.invoke("project.remove", {"project_id": p.id}, caller="terminal:x")


# ------------------------------------------------------------------ create / list


async def test_create_and_list(daemon, tmp_path):
    repo = make_repo(tmp_path / "r")
    p = await add_project(daemon, repo, name="acme/web")
    wt = await create(daemon, p.id, "Fix login", comment="memo")
    expected = real(daemon.paths.workspaces / "acme-web" / "Fix-login")
    assert wt["path"] == expected and wt["branch"] == "Fix-login"
    assert wt["name"] == "Fix login" and wt["comment"] == "memo" and wt["base"] == "main"
    assert wt["is_main"] is False
    assert wt["setup"]["status"] == "none"
    assert run(Path(expected), "rev-parse", "--abbrev-ref", "HEAD") == "Fix-login"
    ev = daemon.events_of("worktree.changed")[-1]
    assert ev["worktree"]["id"] == wt["id"] and ev["removed"] is False
    wts = (await daemon.invoke("worktree.list", {"project_id": p.id})).worktrees
    assert [w.is_main for w in wts] == [True, False]


async def test_create_with_branch_and_base(daemon, tmp_path):
    repo = make_repo(tmp_path / "r")
    run(repo, "branch", "release")
    p = await add_project(daemon, repo)
    wt = await create(daemon, p.id, "hotfix", branch="fix/urgent", base="release")
    assert wt["branch"] == "fix/urgent" and wt["base"] == "release"
    with pytest.raises(RpcError) as e:
        await create(daemon, p.id, "x", base="no-such-ref")
    assert e.value.code == ErrorCode.NOT_FOUND


async def test_name_and_branch_collisions_get_suffix(daemon, tmp_path):
    repo = make_repo(tmp_path / "r")
    run(repo, "branch", "taken")
    p = await add_project(daemon, repo)
    a = await create(daemon, p.id, "feat")
    b = await create(daemon, p.id, "feat")
    assert (a["branch"], b["branch"]) == ("feat", "feat-2")
    assert b["path"].endswith("/feat-2") and b["name"] == "feat-2"
    c = await create(daemon, p.id, "taken")  # branch exists locally, path is free
    assert c["branch"] == "taken-2"


async def test_list_archives_worktree_deleted_outside(daemon, tmp_path):
    repo = make_repo(tmp_path / "r")
    p = await add_project(daemon, repo)
    wt = await create(daemon, p.id, "gone")
    shutil.rmtree(wt["path"])
    run(repo, "worktree", "prune")
    wts = (await daemon.invoke("worktree.list", {})).worktrees
    assert [w.id for w in wts if not w.is_main] == []
    row = svc(daemon).get_worktree(wt["id"])
    assert row.archived_at is not None
    ev = daemon.events_of("worktree.changed")[-1]
    assert ev["worktree"]["id"] == wt["id"] and ev["worktree"]["archived_at"]
    # the archived row can still be removed (DB cleanup only)
    await daemon.invoke("worktree.remove", {"worktree_id": wt["id"]})
    assert svc(daemon).get_worktree(wt["id"]) is None


# ------------------------------------------------------------------ hooks


async def test_setup_hook_success(daemon, tmp_path):
    repo = make_repo(tmp_path / "r", files={"orca.yaml": orca_yaml(setup=SETUP_ENV_SCRIPT)})
    p = await add_project(daemon, repo)
    wt = await create(daemon, p.id, "s1")
    assert wt["setup"]["status"] == "running"
    state = await svc(daemon).wait_setup(wt["id"])
    assert state["status"] == "ok" and state["exit_code"] == 0 and state["file"] == "orca.yaml"
    lines = (Path(wt["path"]) / "setup-env.txt").read_text().splitlines()
    assert lines == [p.path, wt["path"], "s1", wt["id"]]
    log = Path(state["log_path"])
    assert log.is_relative_to(daemon.paths.logs) and "setup-ran" in log.read_text()
    ev = daemon.events_of("worktree.changed")[-1]
    assert ev["worktree"]["id"] == wt["id"] and ev["setup"]["status"] == "ok"


async def test_setup_hook_failure_keeps_worktree(daemon, tmp_path):
    repo = make_repo(tmp_path / "r", files={"orca.yaml": orca_yaml(setup="echo boom\nexit 3")})
    p = await add_project(daemon, repo)
    wt = await create(daemon, p.id, "bad")
    state = await svc(daemon).wait_setup(wt["id"])
    assert state["status"] == "failed" and state["exit_code"] == 3
    assert "boom" in state["output_tail"]
    assert Path(wt["path"]).is_dir() and svc(daemon).get_worktree(wt["id"]) is not None
    assert daemon.events_of("worktree.changed")[-1]["setup"]["status"] == "failed"


async def test_setup_hook_timeout(daemon, tmp_path):
    repo = make_repo(tmp_path / "r", files={"orca.yaml": orca_yaml(setup="sleep 30")})
    p = await add_project(daemon, repo)
    svc(daemon).hook_timeout = 0.5
    wt = await create(daemon, p.id, "slow")
    state = await svc(daemon).wait_setup(wt["id"])
    assert state["status"] == "timeout" and state["duration_ms"] < 10_000
    assert Path(wt["path"]).is_dir()


async def test_setup_skipped_when_not_requested(daemon, tmp_path):
    repo = make_repo(tmp_path / "r", files={"orca.yaml": orca_yaml(setup="touch ran")})
    p = await add_project(daemon, repo)
    wt = await create(daemon, p.id, "nos", run_setup=False)
    assert wt["setup"]["status"] == "skipped"
    assert not (Path(wt["path"]) / "ran").exists()


async def test_pepo_yaml_wins_over_orca_yaml(daemon, tmp_path):
    files = {
        "orca.yaml": orca_yaml(setup="touch from-orca"),
        "pepo.yaml": orca_yaml(setup="touch from-pepo"),
    }
    p = await add_project(daemon, make_repo(tmp_path / "r", files=files))
    wt = await create(daemon, p.id, "y")
    state = await svc(daemon).wait_setup(wt["id"])
    assert state["file"] == "pepo.yaml"
    assert (Path(wt["path"]) / "from-pepo").exists()
    assert not (Path(wt["path"]) / "from-orca").exists()


def test_parse_hooks_rules():
    h = parse_hooks("scripts:\n  setup: '  pnpm i  '\n  archive: ''\nsetupAgentStartupPolicy: x\n")
    assert h.setup == "pnpm i" and h.archive is None and h.setup_agent_startup_policy is None
    assert parse_hooks("- a list") is None
    assert parse_hooks("scripts: [unclosed") is None


async def test_archive_hook_runs_before_remove(daemon, tmp_path):
    marker = tmp_path / "archived.txt"
    script = f'pwd > "{marker}"\ntest -f orca.yaml && echo present >> "{marker}"'
    repo = make_repo(tmp_path / "r", files={"orca.yaml": orca_yaml(archive=script)})
    p = await add_project(daemon, repo)
    wt = await create(daemon, p.id, "arch")
    res = await daemon.invoke("worktree.remove", {"worktree_id": wt["id"]})
    assert res["ok"] and res["archive"]["status"] == "ok"
    # ran inside the checkout while it still existed
    assert marker.read_text().splitlines() == [wt["path"], "present"]
    assert not Path(wt["path"]).exists()
    ev = daemon.events_of("worktree.changed")[-1]
    assert ev["removed"] is True and ev["archive"]["status"] == "ok"


async def test_failed_archive_hook_blocks_removal_unless_forced(daemon, tmp_path):
    repo = make_repo(tmp_path / "r", files={"orca.yaml": orca_yaml(archive="exit 1")})
    p = await add_project(daemon, repo)
    wt = await create(daemon, p.id, "arch")
    with pytest.raises(RpcError) as e:
        await daemon.invoke("worktree.remove", {"worktree_id": wt["id"]})
    assert e.value.code == ErrorCode.BAD_STATE and e.value.data["archive"]["exit_code"] == 1
    assert Path(wt["path"]).is_dir()
    res = await daemon.invoke("worktree.remove", {"worktree_id": wt["id"], "force": True})
    assert res["archive"]["status"] == "failed" and not Path(wt["path"]).exists()


# ------------------------------------------------------------------ remove


async def test_remove_refuses_dirty_unless_forced(daemon, tmp_path):
    p = await add_project(daemon, make_repo(tmp_path / "r"))
    wt = await create(daemon, p.id, "dirty")
    (Path(wt["path"]) / "README.md").write_text("changed\n")
    with pytest.raises(RpcError) as e:
        await daemon.invoke("worktree.remove", {"worktree_id": wt["id"]})
    assert e.value.code == ErrorCode.REFUSED and e.value.data["dirty"] == 1
    await daemon.invoke("worktree.remove", {"worktree_id": wt["id"], "force": True})
    assert not Path(wt["path"]).exists()


async def test_remove_refuses_while_terminal_running(daemon, tmp_path):
    p = await add_project(daemon, make_repo(tmp_path / "r"))
    wt = await create(daemon, p.id, "busy")
    tid = new_id("terminal")
    with daemon.store.tx() as c:
        c.execute(
            "INSERT INTO terminals(id,worktree_id,title,cwd,argv,created_at) VALUES(?,?,?,?,?,?)",
            (tid, wt["id"], "sh", wt["path"], '["sh"]', now_ms()),
        )

    closed: list[str] = []

    class FakePty:
        async def close(self, terminal_id):
            closed.append(terminal_id)

    daemon.register_service("pty", FakePty())
    with pytest.raises(RpcError) as e:
        await daemon.invoke("worktree.remove", {"worktree_id": wt["id"]})
    assert e.value.code == ErrorCode.REFUSED
    assert e.value.data["running"] == {"terminals": [tid]}
    await daemon.invoke("worktree.remove", {"worktree_id": wt["id"], "force": True})
    assert closed == [tid] and not Path(wt["path"]).exists()


async def test_remove_refuses_while_agent_live(daemon, tmp_path):
    p = await add_project(daemon, make_repo(tmp_path / "r"))
    wt = await create(daemon, p.id, "agent")
    with daemon.store.tx() as c:
        c.execute(
            "INSERT INTO agent_sessions(id,agent,mode,worktree_id,created_at) VALUES(?,?,?,?,?)",
            (new_id("agent_session"), "claude", "terminal", wt["id"], now_ms()),
        )
    with pytest.raises(RpcError) as e:
        await daemon.invoke("worktree.remove", {"worktree_id": wt["id"]})
    assert "agents" in e.value.data["running"]


async def test_main_checkout_cannot_be_removed(daemon, tmp_path):
    p = await add_project(daemon, make_repo(tmp_path / "r"))
    main = (await daemon.invoke("worktree.list", {})).worktrees[0]
    with pytest.raises(RpcError) as e:
        await daemon.invoke("worktree.remove", {"worktree_id": main.id, "force": True})
    assert e.value.code == ErrorCode.REFUSED
    assert Path(p.path).is_dir()


async def test_remove_with_delete_branch(daemon, tmp_path):
    repo = make_repo(tmp_path / "r")
    p = await add_project(daemon, repo)
    wt = await create(daemon, p.id, "merged")
    res = await daemon.invoke("worktree.remove", {"worktree_id": wt["id"], "delete_branch": True})
    assert res["branch_deleted"] is True
    assert run(repo, "branch", "--list", "merged") == ""
    # an unmerged branch is kept
    wt2 = await create(daemon, p.id, "work")
    (Path(wt2["path"]) / "f.txt").write_text("x")
    run(Path(wt2["path"]), "add", "f.txt")
    run(Path(wt2["path"]), "commit", "-q", "-m", "work")
    res = await daemon.invoke("worktree.remove", {"worktree_id": wt2["id"], "delete_branch": True})
    assert res["branch_deleted"] is False and run(repo, "branch", "--list", "work")


async def test_service_protocol(daemon, tmp_path):
    from pepo.contracts.models import Project, Worktree

    p = await add_project(daemon, make_repo(tmp_path / "r"))
    s = svc(daemon)
    wt = await s.create_worktree(project_id=p.id, name="via-service", run_setup=False)
    assert isinstance(wt, Worktree)
    assert isinstance(s.get_project(p.id), Project)
    assert s.get_worktree(wt.id) == wt
    assert s.find_worktree("via-service").id == wt.id
