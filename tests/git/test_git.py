import shutil
import subprocess

import pytest

from pepo.git import (
    GitError,
    add_worktree,
    branch_exists,
    candidate,
    default_base,
    delete_branch,
    list_worktrees,
    main_checkout,
    parse_porcelain,
    project_slug,
    real,
    remove_worktree,
    repo_root,
    sanitize_branch_name,
    sanitize_worktree_name,
    status_summary,
)
from tests.git.helpers import make_clone, make_repo, run


def test_sanitize_names():
    assert sanitize_worktree_name("Fix login bug!") == "Fix-login-bug"
    assert sanitize_worktree_name("  ..hidden.. ") == "hidden"
    assert sanitize_worktree_name("한글 이름") == "한글-이름"
    assert sanitize_worktree_name("a/b") == "a-b"
    assert sanitize_worktree_name("🎉") == "workspace"
    with pytest.raises(ValueError):
        sanitize_worktree_name("///")
    assert sanitize_branch_name("feature/Fix login") == "feature/Fix-login"
    assert sanitize_branch_name("a//b/") == "a/b"
    assert sanitize_branch_name("x.lock") == "x-lock"
    assert sanitize_branch_name("foo..bar") == "foo.bar"
    assert candidate("x", 1) == "x" and candidate("x", 3) == "x-3"
    assert project_slug("acme/web") == "acme-web"
    assert project_slug("repo.git") == "repo"


def test_parse_porcelain():
    text = (
        "worktree /tmp/a\nHEAD abc\nbranch refs/heads/main\n\n"
        "worktree /tmp/b\nHEAD def\ndetached\nlocked reason\n\n"
        "worktree /tmp/c\nHEAD 123\nbranch refs/heads/feat/x\nprunable gitdir file missing\n"
    )
    infos = parse_porcelain(text)
    assert [i.is_main for i in infos] == [True, False, False]
    assert infos[0].branch == "main"
    assert infos[1].detached and infos[1].locked and infos[1].branch is None
    assert infos[2].branch == "feat/x" and infos[2].prunable


async def test_repo_root_and_main_checkout(tmp_path):
    repo = make_repo(tmp_path / "r")
    (repo / "sub").mkdir()
    assert await repo_root(repo / "sub") == real(repo)
    assert await repo_root(tmp_path) is None
    wt = tmp_path / "wt"
    run(repo, "worktree", "add", "-q", "-b", "x", str(wt))
    assert await repo_root(wt) == real(wt)
    assert await main_checkout(wt) == real(repo)


async def test_default_base(tmp_path):
    local = make_repo(tmp_path / "local", branch="trunk")
    assert await default_base(local) == "trunk"  # no remote: current branch
    run(local, "branch", "master")
    assert await default_base(local) == "master"
    src = make_repo(tmp_path / "src", branch="develop")
    clone = make_clone(src, tmp_path / "clone")
    assert await default_base(clone) == "origin/develop"  # origin/HEAD wins


async def test_add_list_remove_worktree(tmp_path):
    repo = make_repo(tmp_path / "r")
    path = tmp_path / "ws" / "r" / "feat"
    await add_worktree(repo, path, "feat", "main")
    infos = await list_worktrees(repo)
    assert [i.path for i in infos] == [real(repo), real(path)]
    assert infos[1].branch == "feat"
    assert run(path, "config", "--get", "push.autoSetupRemote") == "true"
    assert await branch_exists(repo, "feat") == "local"
    assert await branch_exists(repo, "nope") is None

    (path / "new.txt").write_text("x")
    st = await status_summary(path)
    assert st.dirty == 1 and st.untracked == 1 and st.branch == "feat"
    with pytest.raises(GitError):
        await remove_worktree(repo, path)  # git refuses untracked files without force
    await remove_worktree(repo, path, force=True)
    assert not path.exists()
    assert len(await list_worktrees(repo)) == 1
    ok, _ = await delete_branch(repo, "feat")
    assert ok
    assert await branch_exists(repo, "feat") is None


async def test_no_track_from_remote_base(tmp_path):
    src = make_repo(tmp_path / "src")
    clone = make_clone(src, tmp_path / "clone")
    path = tmp_path / "wt"
    await add_worktree(clone, path, "topic", "origin/main")
    # --no-track: the new branch has no upstream, so `git push` cannot hit main
    res = subprocess.run(
        ["git", "config", "--get", "branch.topic.merge"], cwd=path, capture_output=True
    )
    assert res.returncode == 1


async def test_remote_branch_conflict(tmp_path):
    src = make_repo(tmp_path / "src")
    run(src, "branch", "taken")
    clone = make_clone(src, tmp_path / "clone")
    assert await branch_exists(clone, "taken") == "remote"


async def test_remove_missing_dir_prunes(tmp_path):
    repo = make_repo(tmp_path / "r")
    path = tmp_path / "gone"
    await add_worktree(repo, path, "gone", "main")
    shutil.rmtree(path)
    await remove_worktree(repo, path)
    assert len(await list_worktrees(repo)) == 1
