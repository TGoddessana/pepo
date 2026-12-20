"""Repository level helpers: root detection, default base, branch checks, status summary."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .runner import GitError, git

# orca: tmp/orca/src/shared/git/refs/git-default-base-ref.ts:4-9
DEFAULT_BASE_PROBES: list[tuple[str, str]] = [
    ("refs/remotes/origin/main", "origin/main"),
    ("refs/remotes/origin/master", "origin/master"),
    ("refs/heads/main", "main"),
    ("refs/heads/master", "master"),
]


def real(path: str | Path) -> str:
    return os.path.realpath(os.path.expanduser(str(path)))


async def repo_root(path: str | Path) -> str | None:
    """Top level of the checkout containing `path`, or None if it is not in a git work tree."""
    p = Path(real(path))
    if not p.is_dir():
        return None
    res = await git("rev-parse", "--show-toplevel", cwd=p, check=False)
    if not res.ok:
        return None
    return real(res.stdout.strip())


async def main_checkout(path: str | Path) -> str | None:
    """The main (non-linked) checkout of the repository containing `path`.

    For a path inside a linked worktree this is the checkout that owns the common git dir.
    """
    top = await repo_root(path)
    if top is None:
        return None
    res = await git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=top, check=False)
    if not res.ok:
        return top
    common = Path(real(res.stdout.strip()))
    if common.name == ".git" and (common.parent / ".git").exists():
        return real(common.parent)
    return top  # bare repo or unusual layout: keep what the user pointed at


async def default_base(repo: str | Path) -> str | None:
    """origin/HEAD's target, else origin/main, origin/master, main, master; with no remote at all,
    the current branch. None when nothing fits (empty repo).

    orca: tmp/orca/src/shared/git/refs/git-default-base-ref.ts:14-65
    """
    refs = ["refs/remotes/origin/HEAD"] + [r for r, _ in DEFAULT_BASE_PROBES]
    res = await git("for-each-ref", "--format=%(refname)%00%(symref)", *refs, cwd=repo, check=False)
    present: set[str] = set()
    if res.ok:
        for line in res.stdout.splitlines():
            ref, _, target = line.partition("\0")
            if ref == "refs/remotes/origin/HEAD" and target:
                return target.removeprefix("refs/remotes/")
            present.add(ref)
    for ref, name in DEFAULT_BASE_PROBES:
        if ref in present:
            return name
    remotes = await git("remote", cwd=repo, check=False)
    if remotes.ok and remotes.stdout.strip():
        return None
    return await current_branch(repo)


async def current_branch(path: str | Path) -> str | None:
    res = await git("symbolic-ref", "--quiet", "--short", "HEAD", cwd=path, check=False)
    return res.stdout.strip() or None if res.ok else None


async def resolve_commit(repo: str | Path, ref: str) -> str | None:
    res = await git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", cwd=repo, check=False)
    return res.stdout.strip() or None if res.ok else None


BranchConflict = Literal["local", "remote"]


async def branch_exists(repo: str | Path, branch: str) -> BranchConflict | None:
    """'local' if refs/heads/<branch> exists, 'remote' if some remote has <branch>, else None.

    orca refuses both kinds for a new branch:
    tmp/orca/src/main/runtime/workspaces/creation/runtime-local-worktree-create-candidate.ts:248
    """
    res = await git(
        "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", cwd=repo, check=False
    )
    if res.ok:
        return "local"
    res = await git("for-each-ref", "--format=%(refname)", "refs/remotes/", cwd=repo, check=False)
    if res.ok:
        for line in res.stdout.splitlines():
            parts = line.split("/", 3)  # refs, remotes, <remote>, <branch>
            if len(parts) == 4 and parts[3] == branch:
                return "remote"
    return None


async def valid_branch_name(repo: str | Path, branch: str) -> bool:
    res = await git("check-ref-format", "--branch", branch, cwd=repo, check=False)
    return res.ok


@dataclass
class StatusSummary:
    branch: str | None
    dirty: int  # changed + untracked entries
    untracked: int
    ahead: int | None = None  # vs upstream; None without one
    behind: int | None = None


async def status_summary(path: str | Path) -> StatusSummary:
    """One `git status --porcelain=v2 --branch` call: counts and ahead/behind vs upstream."""
    res = await git("status", "--porcelain=v2", "--branch", "--untracked-files=normal", cwd=path)
    branch: str | None = None
    dirty = untracked = 0
    ahead = behind = None
    for line in res.stdout.splitlines():
        if line.startswith("# branch.head "):
            head = line.split(" ", 2)[2]
            branch = None if head == "(detached)" else head
        elif line.startswith("# branch.ab "):
            _, _, a, b = line.split(" ")
            ahead, behind = int(a), -int(b)
        elif line.startswith("?"):
            untracked += 1
            dirty += 1
        elif line and not line.startswith("#") and not line.startswith("!"):
            dirty += 1
    return StatusSummary(
        branch=branch, dirty=dirty, untracked=untracked, ahead=ahead, behind=behind
    )


async def is_dirty(path: str | Path) -> bool:
    try:
        return (await status_summary(path)).dirty > 0
    except GitError:
        return False
