"""`git worktree` add / list / remove."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .repo import real
from .runner import GitError, git


@dataclass
class WorktreeInfo:
    path: str  # realpath
    head: str | None = None
    branch: str | None = None  # short name, None when detached
    bare: bool = False
    detached: bool = False
    locked: bool = False
    prunable: bool = False  # git knows it but the directory is gone
    is_main: bool = False  # first entry of the list


def parse_porcelain(text: str) -> list[WorktreeInfo]:
    """Parse `git worktree list --porcelain` (records separated by blank lines)."""
    out: list[WorktreeInfo] = []
    cur: WorktreeInfo | None = None
    for line in text.splitlines():
        if not line.strip():
            if cur is not None:
                out.append(cur)
                cur = None
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            if cur is not None:
                out.append(cur)
            cur = WorktreeInfo(path=real(value))
        elif cur is None:
            continue
        elif key == "HEAD":
            cur.head = value
        elif key == "branch":
            cur.branch = value.removeprefix("refs/heads/")
        elif key == "bare":
            cur.bare = True
        elif key == "detached":
            cur.detached = True
        elif key == "locked":
            cur.locked = True
        elif key == "prunable":
            cur.prunable = True
    if cur is not None:
        out.append(cur)
    if out:
        out[0].is_main = True
    return out


async def list_worktrees(repo: str | Path) -> list[WorktreeInfo]:
    res = await git("worktree", "list", "--porcelain", cwd=repo)
    return parse_porcelain(res.stdout)


async def add_worktree(repo: str | Path, path: str | Path, branch: str, base: str) -> None:
    """`git worktree add --no-track -b <branch> <path> <base>`.

    --no-track: the new branch must not inherit the base's upstream, or `git push` would target
    the base branch. orca: tmp/orca/src/main/git/worktrees/creation/worktree-add.ts:249-251
    """
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    await git("worktree", "add", "--no-track", "-b", branch, str(path), base, cwd=repo, timeout=300)
    await _ensure_push_auto_setup_remote(path)


async def _ensure_push_auto_setup_remote(path: str | Path) -> None:
    """So the first `git push` in the worktree creates the same-name remote branch.

    orca: tmp/orca/src/main/git/worktrees/creation/worktree-add.ts:121-150 (sets it only when no
    scope has a value; a failure is ignored).
    """
    res = await git("config", "--get", "push.autoSetupRemote", cwd=path, check=False)
    if res.code == 1:
        await git("config", "--local", "push.autoSetupRemote", "true", cwd=path, check=False)


def is_not_a_worktree_error(err: GitError) -> bool:
    # orca: tmp/orca/src/main/ipc/worktrees/paths/worktree-logic.ts:268-275
    return "is not a working tree" in err.stderr or "not a git repository" in err.stderr.lower()


async def remove_worktree(repo: str | Path, path: str | Path, *, force: bool = False) -> None:
    """`git worktree remove [--force] <path>`; a directory already gone is pruned instead.

    Without force git itself refuses a worktree with modified or untracked files.
    """
    if not Path(path).exists():
        await git("worktree", "prune", cwd=repo, check=False)
        return
    args = ["worktree", "remove"]
    if force:
        args += ["--force", "--force"]  # twice: also removes a locked worktree
    try:
        await git(*args, str(path), cwd=repo, timeout=300)
    except GitError as e:
        if not is_not_a_worktree_error(e):
            raise
        await git("worktree", "prune", cwd=repo, check=False)


async def delete_branch(repo: str | Path, branch: str) -> tuple[bool, str]:
    """Safe delete (`git branch -d`): git refuses a branch not merged into HEAD or its upstream.

    orca only deletes a branch it can prove merged (worktree rm --delete-branch,
    tmp/orca/src/cli/specs/core.ts:105); `-d` is the cheap version of that rule.
    """
    res = await git("branch", "-d", branch, cwd=repo, check=False)
    return res.ok, (res.stderr or res.stdout).strip()
