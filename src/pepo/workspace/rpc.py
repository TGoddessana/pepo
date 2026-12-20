"""project.* and worktree.* RPC methods; registers service('workspace')."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from pepo.contracts import rpc
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method
from pepo.git.runner import GitError, git

from .masking import mask, mask_data
from .service import WorkspaceService

SERVICE = "workspace"


async def setup(daemon: DaemonContext) -> None:
    from .autorename import AutoRename
    from .cleanup import CleanupRunner

    service = WorkspaceService(daemon)
    daemon.register_service(SERVICE, service)
    actions = WorkspaceActions()
    # v2.14: the undo list of Explorer deletes survives a daemon restart
    from .local_extra import UndoStack

    actions.trash = UndoStack(daemon.paths.home / "trash-undo.json")
    daemon.register_service("workspace_actions", actions)
    # v2.11 (docs/09): the automatic cleanup run and the first-work branch rename
    actions.cleanup = CleanupRunner(daemon)
    actions.autorename = AutoRename(daemon)
    actions.cleanup.start()


async def shutdown(daemon: DaemonContext) -> None:
    if daemon.has_service(SERVICE):
        await daemon.service(SERVICE).shutdown()


def _svc(cc: CallContext) -> WorkspaceService:
    return cc.daemon.service(SERVICE)


def _owner_only(cc: CallContext) -> None:
    # Agents may create and list worktrees (orca's worker skills do), but only the owner forgets
    # a whole project.
    if not cc.is_owner:
        raise rpc.RpcError(rpc.ErrorCode.REFUSED, "only the owner can do this")


@rpc_method("project.add")
async def project_add(cc: CallContext, p: rpc.ProjectAddParams) -> Any:
    return await _svc(cc).add_project(p.path, p.name)


@rpc_method("project.list")
async def project_list(cc: CallContext, p: rpc.Empty) -> Any:
    return rpc.ProjectList(projects=_svc(cc).list_projects())


@rpc_method("project.update")
async def project_update(cc: CallContext, p: rpc.ProjectUpdateParams) -> Any:
    """v2.9 (docs/08 project page). Setup scripts run on every new worktree: a person only."""
    if not cc.is_person:
        raise rpc.RpcError(rpc.ErrorCode.REFUSED, "only a person in pepo's app can change this")
    return _svc(cc).update_project(p)


@rpc_method("project.remove")
async def project_remove(cc: CallContext, p: rpc.ProjectRef) -> Any:
    _owner_only(cc)
    await _svc(cc).remove_project(p.project_id)
    return rpc.Ok()


@rpc_method("worktree.create")
async def worktree_create(cc: CallContext, p: rpc.WorktreeCreateParams) -> Any:
    svc = _svc(cc)
    wt = await svc.create_worktree(
        project_id=p.project_id,
        name=p.name,
        branch=p.branch,
        base=p.base,
        comment=p.comment,
        run_setup=p.run_setup,
    )
    out = wt.model_dump(mode="json")
    # rpc.WorktreeCreated.setup (contracts 1.3)
    out["setup"] = svc.setup_state(wt.id)
    refreshed = svc.base_refreshes.pop(wt.id, None)
    if refreshed:
        out["base_refresh"] = refreshed  # v2.11: what happened to the local base branch
    return out


@rpc_method("worktree.list")
async def worktree_list(cc: CallContext, p: rpc.WorktreeListParams) -> Any:
    return rpc.WorktreeList(
        worktrees=await _svc(cc).list_worktrees(p.project_id, include_archived=p.include_archived)
    )


@rpc_method("worktree.remove")
async def worktree_remove(cc: CallContext, p: rpc.WorktreeRemoveParams) -> Any:
    # rpc.WorktreeRemoved (contracts 1.3)
    return await _svc(cc).remove_worktree(
        p.worktree_id, force=p.force, delete_branch_too=p.delete_branch
    )


class WorkspaceActions:
    """Generation belongs to the requesting connection. A second UI cannot cancel it."""

    def __init__(self):
        self.jobs = {}
        self.locks = {}
        self.cleanup: Any = None
        self.autorename: Any = None
        self.pulled_at = 0.0  # last background Linear pull (workspace/board.py)
        self.tasks: set[asyncio.Task] = set()
        self.trash: list[dict] = []  # undo stack of Explorer deletes (workspace/local_extra.py)

    def spawn(self, coro) -> None:
        """A background pass whose failure is only logged, never raised into a request."""

        async def guarded():
            try:
                await coro
            except Exception as e:  # noqa: BLE001
                import logging

                logging.getLogger("pepo.workspace").info("background pass: %s", mask(str(e))[:300])

        task = asyncio.get_running_loop().create_task(guarded())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def shutdown(self) -> None:
        for part in (self.cleanup, self.autorename):
            if part is not None:
                await part.shutdown()
        for task in list(self.tasks):
            task.cancel()
        for task in list(self.tasks):
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    async def call(self, cc, p, domain, execute):
        _owner_only(cc)
        wt = _svc(cc).get_worktree(p.worktree_id)
        if not wt or wt.archived_at is not None:
            raise rpc.RpcError(rpc.ErrorCode.NOT_FOUND, "Workspace unavailable")
        key = (cc.conn_id, wt.id, domain)
        if p.action == "cancel":
            job = self.jobs.get(key)
            if job:
                job.cancel()
            return {"cancelled": bool(job)}
        try:
            if domain != "local" or p.action not in LOCAL_UNBOUND:
                project = _svc(cc).get_project(wt.project_id)
                if not project or Path(wt.path).resolve() != Path(wt.path):
                    raise rpc.RpcError(rpc.ErrorCode.BAD_STATE, "Workspace path changed")
                root = await git(
                    "rev-parse",
                    "--path-format=absolute",
                    "--show-toplevel",
                    "--git-common-dir",
                    cwd=wt.path,
                )
                paths = root.stdout.splitlines()
                if (
                    len(paths) != 2
                    or Path(paths[0]).resolve() != Path(wt.path)
                    or Path(paths[1]).resolve() != (Path(project.path) / ".git").resolve()
                ):
                    raise rpc.RpcError(
                        rpc.ErrorCode.BAD_STATE, "Workspace no longer belongs to this repository"
                    )
            if p.action == "generate":
                if self.locks.setdefault(wt.id, asyncio.Lock()).locked():
                    raise rpc.RpcError(rpc.ErrorCode.CONFLICT, "Workspace is busy")
                if key in self.jobs:
                    raise rpc.RpcError(rpc.ErrorCode.CONFLICT, "Already generating")
                self.jobs[key] = job = asyncio.create_task(execute(cc, wt, p.action, p.data))
                try:
                    return await job
                except asyncio.CancelledError:
                    raise rpc.RpcError(
                        rpc.ErrorCode.GENERATION_CANCELLED, "Generation cancelled"
                    ) from None
                finally:
                    self.jobs.pop(key, None)
            if p.action in READ_ONLY and not (p.action == "push_target" and p.data.get("apply")):
                return await execute(cc, wt, p.action, p.data)
            if p.action in PERSON_ONLY and not cc.is_person:
                raise rpc.RpcError(rpc.ErrorCode.REFUSED, "Confirm this action in pepo")
            async with self.locks.setdefault(wt.id, asyncio.Lock()):
                if not _svc(cc).get_worktree(wt.id):
                    raise rpc.RpcError(rpc.ErrorCode.NOT_FOUND, "Workspace removed")
                result = await execute(cc, wt, p.action, p.data)
            cc.daemon.publish(
                "workspace.updated",
                rpc.WorkspaceEvent(worktree_id=wt.id, domain=domain, action=p.action),
            )
            return result
        except rpc.RpcError as e:
            raise rpc.RpcError(e.code, safe_message(e.message), mask_data(e.data)) from None
        except GitError as e:
            raise rpc.RpcError(
                rpc.ErrorCode.WORKSPACE_FAILED,
                safe_message(e.stderr[:1500]) or "Git operation failed",
            ) from None
        except TimeoutError:
            raise rpc.RpcError(rpc.ErrorCode.UNAVAILABLE, "Request timed out") from None
        except (OSError, UnicodeError) as e:
            raise rpc.RpcError(
                rpc.ErrorCode.UNAVAILABLE,
                safe_message(getattr(e, "strerror", None) or "Unavailable"),
            ) from None
        except (KeyError, TypeError, ValueError) as e:
            raise rpc.RpcError(rpc.ErrorCode.INVALID_PARAMS, safe_message(str(e))) from None


@rpc_method("workspace.source")
async def source_call(cc: CallContext, p: rpc.SourceRequest):
    from .source import execute

    return await cc.daemon.service("workspace_actions").call(cc, p, "source", execute)


@rpc_method("workspace.review")
async def review_call(cc: CallContext, p: rpc.ReviewRequest):
    from .review import execute

    return await cc.daemon.service("workspace_actions").call(cc, p, "review", execute)


@rpc_method("workspace.local")
async def local_call(cc: CallContext, p: rpc.LocalRequest):
    from .local import execute

    return await cc.daemon.service("workspace_actions").call(cc, p, "local", execute)


@rpc_method("workspace.board")
async def board_call(cc: CallContext, p: rpc.BoardRequest):
    from .board import board

    _owner_only(cc)
    try:
        return await board(cc, p)
    except rpc.RpcError as e:
        raise rpc.RpcError(e.code, safe_message(e.message), mask_data(e.data)) from None
    except GitError as e:
        raise rpc.RpcError(
            rpc.ErrorCode.WORKSPACE_FAILED, safe_message(e.stderr[:1500]) or "Git operation failed"
        ) from None
    except (OSError, ValueError) as e:
        raise rpc.RpcError(rpc.ErrorCode.UNAVAILABLE, safe_message(str(e))[:500]) from None


@rpc_method("workspace.assist")
async def assist_call(cc: CallContext, p: rpc.AssistRequest):
    """v2.11: the generators and their models, for Settings > Git and the CLI."""
    from pepo.settings import read_settings

    from . import generators

    _owner_only(cc)
    settings = read_settings(cc.daemon.paths)
    if p.action == "agents":
        return {"agents": generators.catalog(settings)}
    from .assist import account_env_of

    agent = p.agent or ""
    return await generators.discover(
        agent, settings, refresh=p.refresh, env=account_env_of(cc.daemon, agent)
    )


# Reads: no workspace lock, no workspace.updated event.
READ_ONLY = frozenset(
    {
        "status",
        "threads",
        "remotes",
        "notes",
        "discard_preview",
        "diff",
        "tree",
        "ports",
        "summary",
        "view",
        "logs",
        "list",
        "checks",
        "open",
        # v2.11
        "files",
        "labels",
        "assignees",
        "mentions",
        "issue",
        "push_target",
        "search",
        "trashed",
    }
)
# Destructive, outward or agent-directed: a person in pepo's app has to start these.
PERSON_ONLY = frozenset(
    {
        "discard",
        "remove",
        "send",
        "fix",
        "merge",
        "rebase",
        "squash",
        "close",
        "disable",
        # v2.11
        "force_push",
        "op_abort",
        "rebase_base",
        "push_target",
    }
)
# Local actions that do not need the checkout to still be this repository's worktree.
LOCAL_UNBOUND = frozenset({"ports", "terminate", "tree", "open", "search", "trashed", "restore"})


def safe_message(text):
    """Every error and tool message of the P4 code passes here (workspace/masking.py)."""
    return mask(text)
