"""Projects, worktrees and orca.yaml hooks (lane B). Other lanes use service('workspace')."""

from .hooks import HookResult, RepoHooks, load_hooks, parse_hooks
from .service import WorkspaceService

__all__ = ["HookResult", "RepoHooks", "WorkspaceService", "load_hooks", "parse_hooks"]
