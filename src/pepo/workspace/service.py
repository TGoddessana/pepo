"""WorkspaceService: projects, git worktrees and their orca.yaml hooks (service 'workspace').

Rules ported from orca are cited inline. pepo-specific choices:
- A worktree lives at PepoPaths.workspaces/<project-slug>/<name> (orca nests the same way under
  ~/orca/workspaces/<repo>/<name>: tmp/orca/src/main/ipc/worktrees/paths/worktree-logic.ts:51-62).
- A name or branch already taken gets `-2`, `-3` ... on both name and branch, up to 100 tries
  (orca: tmp/orca/src/main/runtime/workspaces/creation/runtime-local-worktree-create-candidate.ts:134).
- Setup runs in the background after create and never deletes the worktree on failure. Its
  outcome is kept in memory, written to a log under PepoPaths.logs/hooks, and pushed as an extra
  `setup` key on worktree.changed.
- worktree.list syncs with `git worktree list`: a row whose directory git no longer knows gets
  archived_at set (and cleared again if it comes back). Archived rows are hidden from the list.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from pepo.contracts import rpc
from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.models import Project, Worktree
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import DaemonContext
from pepo.git import (
    MAX_SUFFIX_ATTEMPTS,
    GitError,
    add_worktree,
    branch_exists,
    candidate,
    current_branch,
    default_base,
    delete_branch,
    ensure_within,
    list_worktrees,
    main_checkout,
    project_slug,
    real,
    remove_worktree,
    resolve_commit,
    sanitize_branch_name,
    sanitize_worktree_name,
    status_summary,
    valid_branch_name,
)
from pepo.git.runner import git
from pepo.settings import nest_workspaces, read_settings, workspaces_root

from .hooks import HOOK_TIMEOUT, HookResult, effective_script, hook_env, load_hooks, run_hook

_BIDI = re.compile("[‪-‮⁦-⁩]")


def display_name(text: str) -> str:
    """orca: tmp/orca/src/main/ipc/worktrees/creation/worktree-display-name.ts:7-20"""
    s = "".join(" " if ord(c) <= 0x1F or 0x7F <= ord(c) <= 0x9F else c for c in text)
    s = re.sub(r"\s+", " ", _BIDI.sub("", s)).strip()
    return s[:120].strip()


def _project(row: sqlite3.Row) -> Project:
    d = dict(row)
    hooks = d.get("hook_settings")  # v2.9: JSON text in the row
    d["hook_settings"] = json.loads(hooks) if hooks else None
    policy = d.get("cleanup_policy")  # v2.11: JSON text in the row
    d["cleanup_policy"] = json.loads(policy) if policy else None
    return Project(**d)


def _worktree(row: sqlite3.Row) -> Worktree:
    d = dict(row)
    d["is_main"] = bool(d["is_main"])
    return Worktree(**d)


def _git_failed(e: GitError) -> RpcError:
    return RpcError(ErrorCode.UNAVAILABLE, str(e), {"stderr": e.stderr.strip()})


class WorkspaceService:
    def __init__(self, daemon: DaemonContext, *, hook_timeout: float = HOOK_TIMEOUT):
        self.daemon = daemon
        self.base_refreshes: dict[str, dict[str, Any]] = {}  # v2.11, read once by rpc
        self.hook_timeout = hook_timeout
        self._locks: dict[str, asyncio.Lock] = {}
        self._setup: dict[str, dict[str, Any]] = {}  # worktree id -> setup state
        self._setup_tasks: dict[str, asyncio.Task[HookResult]] = {}

    @property
    def conn(self) -> sqlite3.Connection:
        return self.daemon.store.conn

    def _lock(self, project_id: str) -> asyncio.Lock:
        return self._locks.setdefault(project_id, asyncio.Lock())

    # ------------------------------------------------------------------ publish

    def _publish_project(self, project: Project, removed: bool = False) -> None:
        ev = rpc.ProjectChangedEvent(project=project, removed=removed)
        self.daemon.publish("project.changed", ev)

    def _publish_worktree(self, wt: Worktree, removed: bool = False, **extra: Any) -> None:
        payload = rpc.WorktreeChangedEvent(worktree=wt, removed=removed).model_dump(mode="json")
        # WorktreeChangedEvent.setup / .archive (contracts 1.3)
        payload.update({k: v for k, v in extra.items() if v is not None})
        self.daemon.publish("worktree.changed", payload)

    # ------------------------------------------------------------------ projects

    def get_project(self, project_id: str) -> Project | None:
        row = self.conn.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        return _project(row) if row else None

    def find_project(self, ref: str) -> Project | None:
        """By id, then name, then path."""
        p = self.get_project(ref)
        if p:
            return p
        row = self.conn.execute("SELECT * FROM projects WHERE name=?", (ref,)).fetchone()
        if row is None:
            row = self.conn.execute("SELECT * FROM projects WHERE path=?", (real(ref),)).fetchone()
        return _project(row) if row else None

    def update_project(self, p: rpc.ProjectUpdateParams) -> Project:
        """v2.9. Only the given fields change; "" clears display_name and worktree_dir."""
        if self.get_project(p.project_id) is None:
            raise rpc.RpcError(rpc.ErrorCode.NOT_FOUND, f"project not found: {p.project_id}")
        sets: dict[str, Any] = {}
        if p.display_name is not None:
            sets["display_name"] = display_name(p.display_name) or None
        if p.default_base is not None:
            sets["default_base"] = p.default_base.strip() or None
        if p.worktree_dir is not None:
            sets["worktree_dir"] = p.worktree_dir.strip() or None
        if p.hook_settings is not None:
            sets["hook_settings"] = p.hook_settings.model_dump_json()
        if p.cleanup_policy is not None:
            from .cleanup import normalize_project_policy

            policy = normalize_project_policy(p.cleanup_policy)
            sets["cleanup_policy"] = json.dumps(policy) if policy else None
        if sets:
            cols = ", ".join(f"{k}=?" for k in sets)
            with self.daemon.store.tx() as c:
                c.execute(f"UPDATE projects SET {cols} WHERE id=?", (*sets.values(), p.project_id))
        project = self.get_project(p.project_id)
        assert project is not None
        self._publish_project(project)
        return project

    def list_projects(self) -> list[Project]:
        rows = self.conn.execute("SELECT * FROM projects ORDER BY created_at, name").fetchall()
        return [_project(r) for r in rows]

    async def add_project(self, path: str, name: str | None = None) -> Project:
        root = await main_checkout(path)
        if root is None:
            raise RpcError(ErrorCode.INVALID_PARAMS, f"not a git repository: {path}")
        row = self.conn.execute("SELECT * FROM projects WHERE path=?", (root,)).fetchone()
        if row is not None:
            return _project(row)  # adding twice is a no-op
        project_name = display_name(name) if name else Path(root).name
        if not project_name:
            raise RpcError(ErrorCode.INVALID_PARAMS, "empty project name")
        base = await default_base(root)
        branch = await current_branch(root)
        now = now_ms()
        project = Project(
            id=new_id("project"), name=project_name, path=root, default_base=base, created_at=now
        )
        main = Worktree(
            id=new_id("worktree"),
            project_id=project.id,
            name=branch or Path(root).name,
            path=root,
            branch=branch or "HEAD",
            base=None,
            is_main=True,
            created_at=now,
        )
        try:
            with self.daemon.store.tx() as c:
                c.execute(
                    "INSERT INTO projects(id,name,path,default_base,created_at) VALUES(?,?,?,?,?)",
                    (project.id, project.name, project.path, project.default_base, now),
                )
                self._insert_worktree(c, main)
        except sqlite3.IntegrityError as e:
            raise RpcError(ErrorCode.CONFLICT, f"cannot add project: {e}") from None
        self._publish_project(project)
        self._publish_worktree(main)
        return project

    async def remove_project(self, project_id: str) -> None:
        """Forget a project and its worktree rows. Nothing on disk is touched."""
        project = self._require_project(project_id)
        wts = self._rows("SELECT * FROM worktrees WHERE project_id=?", (project_id,))
        busy = {wt.id: b for wt in wts if (b := self.running_in(wt))}
        if busy:
            raise RpcError(
                ErrorCode.REFUSED,
                f"project {project.name} still has running terminals or agents",
                {"running": busy},
            )
        with self.daemon.store.tx() as c:
            c.execute("DELETE FROM projects WHERE id=?", (project_id,))  # worktrees cascade
        for wt in wts:
            self._publish_worktree(wt, removed=True)
        self._publish_project(project, removed=True)

    def _require_project(self, project_id: str) -> Project:
        p = self.get_project(project_id)
        if p is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"no project {project_id}")
        return p

    # ------------------------------------------------------------------ worktree rows

    def _rows(self, sql: str, args: tuple[Any, ...] = ()) -> list[Worktree]:
        return [_worktree(r) for r in self.conn.execute(sql, args).fetchall()]

    @staticmethod
    def _insert_worktree(c: sqlite3.Connection, wt: Worktree) -> None:
        c.execute(
            "INSERT INTO worktrees(id,project_id,name,path,branch,base,comment,is_main,created_at,"
            "archived_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                wt.id,
                wt.project_id,
                wt.name,
                wt.path,
                wt.branch,
                wt.base,
                wt.comment,
                int(wt.is_main),
                wt.created_at,
                wt.archived_at,
            ),
        )

    def get_worktree(self, worktree_id: str) -> Worktree | None:
        row = self.conn.execute("SELECT * FROM worktrees WHERE id=?", (worktree_id,)).fetchone()
        return _worktree(row) if row else None

    def find_worktree(self, ref: str, project_id: str | None = None) -> Worktree | None:
        """By id, then name (unarchived first), then path."""
        wt = self.get_worktree(ref)
        if wt:
            return wt
        sql = "SELECT * FROM worktrees WHERE (name=? OR path=?)"
        args: list[Any] = [ref, real(ref)]
        if project_id:
            sql += " AND project_id=?"
            args.append(project_id)
        rows = self._rows(sql + " ORDER BY archived_at IS NOT NULL, created_at DESC", tuple(args))
        return rows[0] if rows else None

    def setup_state(self, worktree_id: str) -> dict[str, Any] | None:
        return self._setup.get(worktree_id)

    async def wait_setup(self, worktree_id: str) -> dict[str, Any] | None:
        """Wait for a running setup hook (lane C: orca's 'wait-for-setup' agent policy)."""
        task = self._setup_tasks.get(worktree_id)
        if task is not None:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise
        return self._setup.get(worktree_id)

    # ------------------------------------------------------------------ create

    async def create_worktree(
        self,
        *,
        project_id: str,
        name: str,
        branch: str | None = None,
        base: str | None = None,
        comment: str | None = None,
        run_setup: bool | None = None,
        wait_setup: bool = False,
    ) -> Worktree:
        project = self._require_project(project_id)
        paths = self.daemon.paths
        try:
            safe_name = sanitize_worktree_name(name)
            safe_branch = sanitize_branch_name(branch or name)
        except ValueError as e:
            raise RpcError(ErrorCode.INVALID_PARAMS, str(e)) from None
        label = display_name(name) or safe_name
        repo = project.path
        if not Path(repo).is_dir():
            raise RpcError(ErrorCode.UNAVAILABLE, f"project checkout is missing: {repo}")
        # tmp/orca/src/shared/git/branches/branch-prefix.ts:10-30. Explicit branch wins.
        if not branch:
            settings = read_settings(paths)
            prefix = ""
            if settings.branch_prefix == "custom":
                prefix = settings.branch_prefix_custom or ""
            elif settings.branch_prefix == "git-username":
                username = await git("config", "--get", "user.name", cwd=repo, check=False)
                if username.ok and username.stdout.strip():
                    prefix = sanitize_branch_name(username.stdout.strip())
            prefix = re.sub("/+", "/", prefix.strip().strip("/"))
            if prefix and not safe_branch.startswith(prefix + "/"):
                safe_branch = prefix + "/" + safe_branch
        if not await valid_branch_name(repo, safe_branch):
            raise RpcError(ErrorCode.INVALID_PARAMS, f"invalid branch name: {safe_branch}")

        base_ref = base or project.default_base or await default_base(repo) or "HEAD"
        base_refresh: dict[str, Any] | None = None
        if read_settings(paths).refresh_local_base and base_ref != "HEAD":
            # orca "Keep local main up to date" (refreshLocalBaseRefOnWorktreeCreate): best
            # effort, a failed fetch never blocks the new workspace
            from .sync import refresh_local_base

            try:
                async with asyncio.timeout(45):
                    base_refresh = await refresh_local_base(repo, base_ref)
            except (TimeoutError, GitError, OSError):
                base_refresh = {"status": "skipped_error"}
        if await resolve_commit(repo, base_ref) is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"base ref not found: {base_ref}")

        root = self.workspace_root(project)
        project_dir = root / project_slug(project.name) if nest_workspaces(paths) else root
        async with self._lock(project_id):
            chosen: tuple[str, str, Path] | None = None
            conflict: str | None = None
            for suffix in range(1, MAX_SUFFIX_ATTEMPTS + 1):
                cand_branch = candidate(safe_branch, suffix)
                try:
                    cand_path = ensure_within(project_dir / candidate(safe_name, suffix), root)
                except ValueError as e:
                    raise RpcError(ErrorCode.INVALID_PARAMS, str(e)) from None
                kind = await branch_exists(repo, cand_branch)
                if kind:
                    conflict = f'branch "{cand_branch}" already exists ' + (
                        "locally" if kind == "local" else "on a remote"
                    )
                    continue
                taken = self.conn.execute(
                    "SELECT 1 FROM worktrees WHERE path=?", (str(cand_path),)
                ).fetchone()
                if taken or cand_path.exists():
                    continue
                chosen = (candidate(label, suffix), cand_branch, cand_path)
                break
            if chosen is None:
                raise RpcError(
                    ErrorCode.CONFLICT,
                    conflict or f'no free worktree path for "{safe_name}"; pick another name',
                )
            wt_name, wt_branch, wt_path = chosen
            try:
                await add_worktree(repo, wt_path, wt_branch, base_ref)
            except GitError as e:
                raise _git_failed(e) from None
            wt = Worktree(
                id=new_id("worktree"),
                project_id=project_id,
                name=wt_name,
                path=real(wt_path),
                branch=wt_branch,
                base=base_ref,
                comment=comment,
                is_main=False,
                created_at=now_ms(),
            )
            with self.daemon.store.tx() as c:
                self._insert_worktree(c, wt)

        if base_refresh:
            self.base_refreshes[wt.id] = base_refresh
        state = self._start_setup(project, wt, run_setup)
        self._publish_worktree(wt, setup=state)
        if wait_setup:
            await self.wait_setup(wt.id)
        return wt

    def workspace_root(self, project: Project) -> Path:
        """Where this project's new worktrees go: its own worktree_dir (orca repo.worktreeBasePath,
        a relative one is relative to the checkout), else the workspace directory setting, else
        PEPO_WORKSPACES / ~/pepo/workspaces (tmp/orca/src/main/ipc/worktrees/paths/
        worktree-logic.ts:178-200, :219-229)."""
        if project.worktree_dir:
            own = Path(project.worktree_dir).expanduser()
            return own if own.is_absolute() else Path(project.path) / own
        return workspaces_root(self.daemon.paths)

    def _start_setup(
        self, project: Project, wt: Worktree, run_setup: bool | None
    ) -> dict[str, Any]:
        if run_setup is None:  # nobody chose: the project's "When to run" (docs/08 s4)
            policy = (project.hook_settings or {}).get("setup_run_policy", "run-by-default")
            run_setup = policy == "run-by-default"
        committed = load_hooks(wt.path)
        script, file = effective_script("setup", committed, project.hook_settings)
        if not script:
            state = HookResult(hook="setup", status="none").to_dict()
        elif not run_setup:
            state = HookResult(hook="setup", status="skipped", file=file).to_dict()
        else:
            log_path = self.daemon.paths.logs / "hooks" / f"{wt.id}-setup.log"
            state = HookResult(
                hook="setup",
                status="running",
                file=file,
                log_path=str(log_path),
                started_at=now_ms(),
            ).to_dict()
            env = hook_env(
                root_path=project.path, worktree_path=wt.path, worktree_id=wt.id, name=wt.name
            )

            async def _run() -> HookResult:
                try:
                    res = await run_hook(
                        "setup",
                        script,
                        cwd=wt.path,
                        env=env,
                        log_path=log_path,
                        timeout=self.hook_timeout,
                        file=file,
                    )
                finally:
                    self._setup_tasks.pop(wt.id, None)
                self._setup[wt.id] = res.to_dict()
                current = self.get_worktree(wt.id)
                if current is not None:
                    self._publish_worktree(current, setup=res.to_dict())
                if not res.ok:
                    self._report_failure(wt, res)
                return res

            self._setup_tasks[wt.id] = asyncio.get_running_loop().create_task(_run())
        self._setup[wt.id] = state
        return state

    def _report_failure(self, wt: Worktree, res: HookResult) -> None:
        if not self.daemon.has_service("attention"):
            return
        try:
            self.daemon.service("attention").record(
                kind="failed",
                subject=f"worktree:{wt.id}",
                title=f"{res.hook} hook failed in {wt.name}",
                body=f"{res.error}\nlog: {res.log_path}",
            )
        except Exception:  # noqa: BLE001  attention is best effort
            pass

    # ------------------------------------------------------------------ list / sync

    async def sync_project(self, project: Project) -> None:
        """Archive rows whose checkout git no longer lists; unarchive ones that came back."""
        if not Path(project.path).is_dir():
            return
        try:
            infos = await list_worktrees(project.path)
        except GitError:
            return
        live = {i.path for i in infos if not i.prunable}
        changed: list[Worktree] = []
        now = now_ms()
        with self.daemon.store.tx() as c:
            for wt in self._rows("SELECT * FROM worktrees WHERE project_id=?", (project.id,)):
                present = wt.path in live
                if not present and wt.archived_at is None:
                    c.execute("UPDATE worktrees SET archived_at=? WHERE id=?", (now, wt.id))
                    changed.append(wt.model_copy(update={"archived_at": now}))
                elif present and wt.archived_at is not None:
                    c.execute("UPDATE worktrees SET archived_at=NULL WHERE id=?", (wt.id,))
                    changed.append(wt.model_copy(update={"archived_at": None}))
        for wt in changed:
            self._publish_worktree(wt)

    async def list_worktrees(
        self, project_id: str | None = None, *, include_archived: bool = False
    ) -> list[Worktree]:
        projects = [self._require_project(project_id)] if project_id else self.list_projects()
        for p in projects:
            await self.sync_project(p)
        sql = "SELECT * FROM worktrees"
        cond: list[str] = []
        args: list[Any] = []
        if project_id:
            cond.append("project_id=?")
            args.append(project_id)
        if not include_archived:
            cond.append("archived_at IS NULL")
        if cond:
            sql += " WHERE " + " AND ".join(cond)
        return self._rows(sql + " ORDER BY project_id, is_main DESC, created_at", tuple(args))

    # ------------------------------------------------------------------ remove

    def running_in(self, wt: Worktree) -> dict[str, list[str]]:
        """Running terminals and live agent sessions in this worktree (lane C writes those rows)."""
        terms = [
            r[0]
            for r in self.conn.execute(
                "SELECT id FROM terminals WHERE status='running' AND "
                "(worktree_id=? OR cwd=? OR cwd LIKE ? ESCAPE '\\')",
                (wt.id, wt.path, _like_prefix(wt.path)),
            ).fetchall()
        ]
        agents = [
            r[0]
            for r in self.conn.execute(
                "SELECT id FROM agent_sessions WHERE worktree_id=? AND ended_at IS NULL", (wt.id,)
            ).fetchall()
        ]
        out: dict[str, list[str]] = {}
        if terms:
            out["terminals"] = terms
        if agents:
            out["agents"] = agents
        return out

    async def _stop_running(self, busy: dict[str, list[str]]) -> None:
        if busy.get("agents") and self.daemon.has_service("agents"):
            for aid in busy["agents"]:
                try:
                    await self.daemon.service("agents").stop(aid)
                except Exception:  # noqa: BLE001  best effort before a forced removal
                    pass
        if busy.get("terminals") and self.daemon.has_service("pty"):
            for tid in busy["terminals"]:
                try:
                    await self.daemon.service("pty").close(tid)
                except Exception:  # noqa: BLE001
                    pass

    async def remove_worktree(
        self,
        worktree_id: str,
        *,
        force: bool = False,
        delete_branch_too: bool = False,
        keep_record: bool = False,
        force_branch: bool = False,
    ) -> dict[str, Any]:
        """v2.11: keep_record archives (the folder goes, the row and branch stay, archived_at is
        set); force_branch deletes a branch whose work is proven landed by a squash or a merged
        pull request, which `git branch -d` cannot see (workspace/cleanup.py landed)."""
        wt = self.get_worktree(worktree_id)
        if wt is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"no worktree {worktree_id}")
        if wt.is_main:
            raise RpcError(ErrorCode.REFUSED, "the project's main checkout cannot be removed")
        project = self._require_project(wt.project_id)

        busy = self.running_in(wt)
        if busy and not force:
            raise RpcError(
                ErrorCode.REFUSED,
                f"{wt.name} still has running terminals or agents; stop them or use --force",
                {"running": busy},
            )

        exists = Path(wt.path).is_dir()
        if exists and not force:
            try:
                st = await status_summary(wt.path)
            except GitError:
                st = None
            if st is not None and st.dirty:
                raise RpcError(
                    ErrorCode.REFUSED,
                    f"{wt.name} has {st.dirty} uncommitted change(s); commit them or use --force",
                    {"dirty": st.dirty, "untracked": st.untracked},
                )

        # Wait for (or stop) a setup still running in this checkout.
        task = self._setup_tasks.get(wt.id)
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

        archive: dict[str, Any] | None = None
        committed = load_hooks(wt.path) if exists else None
        script, file = effective_script("archive", committed, project.hook_settings)
        if exists and script:
            res = await run_hook(
                "archive",
                script,
                cwd=wt.path,
                env=hook_env(
                    root_path=project.path, worktree_path=wt.path, worktree_id=wt.id, name=wt.name
                ),
                log_path=self.daemon.paths.logs / "hooks" / f"{wt.id}-archive.log",
                timeout=self.hook_timeout,
                file=file,
            )
            archive = res.to_dict()
            if not res.ok and not force:
                # orca blocks removal on a failed archive hook unless the failure is waived
                # (tmp/orca/src/cli/specs/core.ts:103-104). pepo waives it with force.
                raise RpcError(
                    ErrorCode.BAD_STATE,
                    f"archive hook failed; nothing was removed ({res.error}). "
                    f"Log: {res.log_path}. Use --force to remove anyway.",
                    {"archive": archive},
                )

        if busy and force:
            await self._stop_running(busy)

        try:
            await remove_worktree(project.path, wt.path, force=force)
        except GitError as e:
            raise _git_failed(e) from None

        branch_deleted: bool | None = None
        branch_note: str | None = None
        if delete_branch_too and not keep_record and wt.branch and wt.branch != "HEAD":
            branch_deleted, branch_note = await delete_branch(project.path, wt.branch)
            if not branch_deleted and force_branch:
                forced = await git("branch", "-D", wt.branch, cwd=project.path, check=False)
                branch_deleted = forced.ok
                branch_note = (forced.stderr or forced.stdout).strip()

        with self.daemon.store.tx() as c:
            if keep_record:
                c.execute(
                    "UPDATE worktrees SET archived_at=?, changed_at=? WHERE id=?",
                    (now_ms(), now_ms(), wt.id),
                )
            else:
                c.execute("DELETE FROM worktrees WHERE id=?", (wt.id,))
        self._setup.pop(wt.id, None)
        self._publish_worktree(wt, removed=True, archive=archive)
        out: dict[str, Any] = {"ok": True}
        if archive is not None:
            out["archive"] = archive
        if branch_deleted is not None:
            out["branch_deleted"] = branch_deleted
            if not branch_deleted:
                out["branch_note"] = branch_note
        return out

    async def shutdown(self) -> None:
        # v2.11: the cleanup timer, branch auto-rename and background passes live beside this
        # service (workspace/rpc.py) and stop with it
        if self.daemon.has_service("workspace_actions"):
            await self.daemon.service("workspace_actions").shutdown()
        tasks = list(self._setup_tasks.values())
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass


def under_workspaces(daemon: DaemonContext, wt: Worktree) -> bool:
    """Is this worktree inside a folder pepo creates worktrees in: the workspace folder (or the
    setting's), or its project's own worktree location? Used for Claude's folder trust. Works with
    a workspace service that only has get_worktree (a test's fake)."""
    paths = daemon.paths
    roots = {workspaces_root(paths), paths.workspaces}
    svc = daemon.service("workspace")
    get_project = getattr(svc, "get_project", None)
    project = get_project(wt.project_id) if get_project else None
    if project is not None and getattr(project, "worktree_dir", None):
        roots.add(svc.workspace_root(project))
    target = real(wt.path)
    return any(Path(real(r)) in Path(target).parents for r in roots)


def _like_prefix(path: str) -> str:
    esc = path.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return esc.rstrip("/") + "/%"
