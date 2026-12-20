"""Async git helpers (lane B). Every call is `git` run through asyncio.create_subprocess_exec."""

from .naming import (
    MAX_SUFFIX_ATTEMPTS,
    candidate,
    ensure_within,
    project_slug,
    sanitize_branch_name,
    sanitize_worktree_name,
)
from .repo import (
    StatusSummary,
    branch_exists,
    current_branch,
    default_base,
    is_dirty,
    main_checkout,
    real,
    repo_root,
    resolve_commit,
    status_summary,
    valid_branch_name,
)
from .runner import GitError, GitResult, git
from .worktree import (
    WorktreeInfo,
    add_worktree,
    delete_branch,
    list_worktrees,
    parse_porcelain,
    remove_worktree,
)

__all__ = [
    "MAX_SUFFIX_ATTEMPTS",
    "GitError",
    "GitResult",
    "StatusSummary",
    "WorktreeInfo",
    "add_worktree",
    "branch_exists",
    "candidate",
    "current_branch",
    "default_base",
    "delete_branch",
    "ensure_within",
    "git",
    "is_dirty",
    "list_worktrees",
    "main_checkout",
    "parse_porcelain",
    "project_slug",
    "real",
    "remove_worktree",
    "repo_root",
    "resolve_commit",
    "sanitize_branch_name",
    "sanitize_worktree_name",
    "status_summary",
    "valid_branch_name",
]
