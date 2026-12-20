"""Board projection and cleanup. A scan alone never authorizes removal.

Protections, with orca's blocker each one stands for
(tmp/orca/src/shared/workspace-cleanup/workspace-cleanup.ts:54-75):
  protected     main-worktree, and pepo's own: outside the managed folder, another repository,
                a branch that changed under us, a paused git operation, generation running
  active        active-workspace (the workspace selected in the app)
  running       running-terminal, terminal-liveness-unknown, live-agent
  bot_active    bot-work-active, bot-workspace-shared (any open bot work holds it)
  pinned        pinned
  notes         unsent diff notes (orca counts them as local context; pepo keeps them)
  open_pr       open-pr
  dirty         dirty-files
  ignored       ignored-files (with "Keep workspaces with ignored files")
  unpushed      unpushed-commits
  unmerged      unpushed-commits for a branch that was never published
  unknown_base  unknown-base
  dismissed     dismissed ("Ignore" on a row)
  unavailable   git-status-error, bot-storage-unverified
Not applicable in pepo: folder-repo (no folder projects), dirty-editor-buffer and
recent-visible-context (no built-in editor or browser tabs), ssh-disconnected (remote is P6).
"""

import asyncio
import hashlib
import time
from pathlib import Path

from pepo.contracts import rpc
from pepo.contracts.ids import now_ms
from pepo.git.runner import GitError, git
from pepo.settings import read_settings
from pepo.store.rpc import read_layout, write_layout

from . import cleanup, columns, linear_sync
from .service import under_workspaces

# tmp/orca/src/shared/workspace/status/workspace-status-defaults.ts:10-20
LANES = tuple(c["id"] for c in columns.DEFAULTS)
# What a person may override by typing the workspace's name. orca forces dirty-files,
# unpushed-commits and unknown-base (WORKSPACE_CLEANUP_FORCE_REMOVE_BLOCKERS,
# workspace-cleanup.ts:193-194), asks approval for ignored files (line 216-222) and takes a
# one-shot consent for an unreadable git status (lines 168-174). The rest of this list are
# pepo's softer holds. Work that is still running must be stopped first, a pinned workspace
# unpinned, and the main checkout never goes.
OVERRIDABLE = frozenset(
    {
        "dirty",
        "ignored",
        "unpushed",
        "unmerged",
        "unknown_base",
        "notes",
        "open_pr",
        "dismissed",
        "active",
        "unavailable",
    }
)
PULL_EVERY_S = 60.0


def card(svc, wt):
    agents = svc.conn.execute(
        """SELECT agent,list_status,coalesce(state_at,created_at) AS at_time,ended_at
        FROM agent_sessions WHERE worktree_id=? ORDER BY at_time DESC""",
        (wt.id,),
    ).fetchall()
    tasks = svc.conn.execute(
        """SELECT DISTINCT t.id,t.title,t.status,w.updated_at FROM worker_dispatches w
        JOIN dispatch_contexts d ON w.dispatch_id=d.id JOIN tasks t ON t.id=d.task_id
        WHERE w.worktree_id=? ORDER BY w.updated_at DESC""",
        (wt.id,),
    ).fetchall()
    project = svc.get_project(wt.project_id)
    return dict(
        **wt.model_dump(),
        project=project.display_name or project.name,
        agents=[dict(a) for a in agents if a["ended_at"] is None],
        tasks=[dict(t) for t in tasks],
        activity=max(
            [wt.changed_at, wt.created_at]
            + [a["ended_at"] or a["at_time"] for a in agents]
            + [t["updated_at"] for t in tasks]
        ),
    )


def _selected(daemon) -> set[str]:
    try:
        value = read_layout(daemon.store, "main").value
    except Exception:  # noqa: BLE001  no layout row yet
        return set()
    return {x for x in (value.selected_worktree, value.active_group) if x}


async def scan(svc, wt, row, policy="inherit"):
    """Only accept a known checkout, branch, base and clean working tree."""
    settings = read_settings(svc.daemon.paths)
    project = svc.get_project(wt.project_id)
    source, rules = cleanup.resolve(settings, project, policy)
    row.update(
        reasons=[],
        suggested=False,
        merged=False,
        landed="",
        unpushed=None,
        dirty=False,
        ignored=False,
        rule="",
        rule_action="",
        policy=source,
    )
    reasons = row["reasons"]
    if wt.is_main or not under_workspaces(svc.daemon, wt):
        reasons.append("protected")
        return
    if wt.id in _selected(svc.daemon):
        reasons.append("active")
    if svc.conn.execute(
        "SELECT 1 FROM bot_work WHERE worktree_id=? AND state='open'", (wt.id,)
    ).fetchone():
        reasons.append("bot_active")
    if svc.conn.execute(
        "SELECT 1 FROM automation_runs WHERE worktree_id=? AND status IN ('pending','dispatching','dispatched')",
        (wt.id,),
    ).fetchone():
        reasons.append("running")
    if wt.pinned:
        reasons.append("pinned")
    if (
        svc.running_in(wt)
        or wt.id in svc._setup_tasks
        or any(t["status"] == "dispatched" for t in row["tasks"])
    ):
        reasons.append("running")
    if svc.conn.execute("SELECT 1 FROM diff_notes WHERE worktree_id=?", (wt.id,)).fetchone():
        reasons.append("notes")

    async def read(*args):
        return (await git(*args, cwd=wt.path)).stdout.strip()

    head = status = ""
    try:
        gitdir = Path(await read("rev-parse", "--absolute-git-dir"))
        # before any command that may refresh the index: its age is evidence of inactivity
        index_at = int((gitdir / "index").stat().st_mtime * 1000)
        root = Path(await read("rev-parse", "--show-toplevel"))
        branch = await read("symbolic-ref", "--short", "HEAD")
        common = Path(await read("rev-parse", "--path-format=absolute", "--git-common-dir"))
        base = wt.base or project.default_base
        if (
            root.resolve() != Path(wt.path)
            or common.resolve() != (Path(project.path) / ".git").resolve()
            or any(key[1] == wt.id for key in svc.daemon.service("workspace_actions").jobs)
            or branch != wt.branch
        ):
            reasons.append("protected")
            return
        head = await read("rev-parse", "HEAD")
        known_base = (
            bool(base) and not base.startswith("-") and branch != base.removeprefix("origin/")
        )
        base_sha = ""
        if known_base:
            found = await git(
                "rev-parse", "--verify", "--quiet", base + "^{commit}", cwd=wt.path, check=False
            )
            base_sha = found.stdout.strip() if found.ok else ""
        if not base_sha:
            reasons.append("unknown_base")
        status = await read(
            "--no-optional-locks",
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            "--ignored=matching",
        )
        row["dirty"] = any(not s.startswith("!! ") for s in status.splitlines())
        ignored = any(s.startswith("!! ") for s in status.splitlines())
        if row["dirty"]:
            reasons.append("dirty")
        if ignored and rules["keep_ignored"]:
            reasons.append("ignored")
        row["ignored"] = ignored
        if any(
            (gitdir / f).exists()
            for f in (
                "locked",
                "MERGE_HEAD",
                "rebase-merge",
                "rebase-apply",
                "CHERRY_PICK_HEAD",
                "REVERT_HEAD",
                "BISECT_LOG",
                "index.lock",
            )
        ):
            reasons.append("protected")
        upstream = await read("for-each-ref", "--format=%(upstream)", f"refs/heads/{branch}")
        remotes = (await read("remote")).splitlines()
        pr = {}
        if remotes:
            from .review import summary

            # Never interpret an authentication failure as evidence that a PR is closed.
            remote = "origin" if "origin" in remotes else remotes[0]
            url = (await read("remote", "get-url", "--", remote)).lower()
            github = "github.com/" in url or "github.com:" in url
            pr = await summary(wt, strict=github)
            if pr.get("state") == "OPEN":
                reasons.append("open_pr")
        if base_sha:
            row["landed"] = await cleanup.landed(wt, head, base_sha, pr)
            row["merged"] = bool(row["landed"])
        row["unpushed"] = int(
            await read("rev-list", "--count", f"{upstream or base_sha or head}..HEAD")
        )
        proven = row["landed"] in ("squash", "pr")  # the commits are in the base as other ids
        if row["unpushed"] and not proven and (upstream or not row["merged"]):
            reasons.append("unpushed")
        if not row["merged"] and not upstream and "unknown_base" not in reasons:
            reasons.append("unmerged")
        # tmp/orca/src/shared/workspace-cleanup/workspace-cleanup-policy.ts:11-20,78-89
        activity = max(row["activity"], index_at)
        inactive = now_ms() - activity
        row["fingerprint"] = cleanup.fingerprint(branch, head, not row["dirty"], activity)
        dismissed = cleanup.dismissals(svc.conn).get(wt.id)
        if dismissed == row["fingerprint"]:
            reasons.append("dismissed")
        elif dismissed:
            # the workspace changed since "Ignore": it is a candidate again
            svc.conn.execute("DELETE FROM cleanup_dismissals WHERE worktree_id=?", (wt.id,))
        finished_bot = svc.conn.execute(
            "SELECT 1 FROM bot_work WHERE worktree_id=? AND state='closed'", (wt.id,)
        ).fetchone()
        finished_run = svc.conn.execute(
            "SELECT 1 FROM automation_runs WHERE worktree_id=? AND status='completed'", (wt.id,)
        ).fetchone()
        # getWorkspaceCleanupMergeReasons (workspace-cleanup.ts:290-301): "merged" needs commits
        # of its own that landed (squash, rebase, a merged pull request). An ancestor of the base
        # holds nothing beyond it (aheadOfDefault === 0): a workspace someone just created, or one
        # whose base moved on. That is "unchanged" (waits its idle days), unless a merged pull
        # request names the branch. `merged` on the row still means "the branch can go too".
        merged_rule = row["landed"] in ("squash", "pr") or (
            row["landed"] == "ancestor" and pr.get("state") == "MERGED"
        )
        matched = [
            (rules["bots"] and finished_bot is not None, "bots"),
            (rules["automations"] and finished_run is not None, "automations"),
            (
                rules["workers"]
                and bool(row["tasks"])
                and all(t["status"] == "completed" for t in row["tasks"]),
                "workers",
            ),
            (rules["merged"] and merged_rule, "merged"),
            (
                rules["unchanged"]
                and row["landed"] == "ancestor"
                and inactive >= rules["unchanged_days"] * cleanup.DAY_MS,
                "unchanged",
            ),
            (rules["inactive"] and inactive >= rules["inactive_days"] * cleanup.DAY_MS, "inactive"),
        ]
        row["rule"] = next((name for hit, name in matched if hit), "")
        row["rule_action"] = (
            rules["inactive_action"]
            if row["rule"] == "inactive"
            else "delete"
            if row["rule"]
            else ""
        )
        row["suggested"] = not reasons and bool(row["rule"])
        if not reasons:
            row["token"] = hashlib.sha256(
                repr(
                    (wt.id, wt.path, branch, head, base_sha, status, upstream, row["merged"])
                ).encode()
            ).hexdigest()
    except (GitError, OSError, ValueError, rpc.RpcError, TimeoutError):
        reasons.append("unavailable")
    if reasons and set(reasons) <= OVERRIDABLE:
        row["force_token"] = cleanup.force_token(wt, row, head, status)


def detach(daemon, wid):
    layout = read_layout(daemon.store, "main")
    v = layout.value
    v.groups = [g for g in v.groups if g.id != wid]
    if v.selected_worktree == wid:
        v.selected_worktree = None
    if v.active_group == wid:
        v.active_group = v.selected_worktree
    saved = write_layout(daemon.store, "main", v, layout.rev)
    daemon.publish("layout.changed", rpc.LayoutChangedEvent(layout=saved))


async def _forget(svc, wt, project) -> dict:
    """Drop an archived workspace's record; its branch goes only when git calls it merged."""
    from pepo.git import delete_branch

    deleted, _ = await delete_branch(project.path, wt.branch) if wt.branch else (False, "")
    await git("worktree", "prune", cwd=project.path, check=False)
    with svc.daemon.store.tx() as c:
        c.execute("DELETE FROM worktrees WHERE id=?", (wt.id,))
    svc._publish_worktree(wt, removed=True)
    return dict(id=wt.id, ok=True, deleted=deleted)


async def remove(cc, svc, confirmed, force=None, *, archive=False):
    """Remove (or archive) exactly what the person confirmed, each re-scanned under its lock.
    `force` names the protected workspaces whose name was typed back."""
    force = force or {}
    if not cc.is_person or not confirmed:
        raise rpc.RpcError(rpc.ErrorCode.REFUSED, "Confirm cleanup in pepo")
    results = []
    for wid, token in confirmed.items():
        lock = cc.daemon.service("workspace_actions").locks.setdefault(wid, asyncio.Lock())
        async with lock:
            wt = svc.get_worktree(wid)
            if wt and wt.archived_at and token == "archived" and not archive:
                results.append(await _forget(svc, wt, svc.get_project(wt.project_id)))
                continue
            if wt and not wt.archived_at:
                row = card(svc, wt)
                await scan(svc, wt, row)
                forced = wid in force
                valid = token and (
                    row.get("force_token") == token and force[wid] == wt.name
                    if forced
                    else row.get("token") == token
                )
                if valid:
                    try:
                        if archive:
                            result = await cleanup.archive_worktree(svc, wt)
                        else:
                            result = await svc.remove_worktree(
                                wid,
                                force=forced,
                                # a forced removal never takes the branch: the commits stay
                                delete_branch_too=row["merged"] and not forced,
                                force_branch=row["landed"] in ("squash", "pr"),
                            )
                    except (rpc.RpcError, OSError, GitError):
                        results.append(dict(id=wid, ok=False, reason="failed"))
                    else:
                        detach(cc.daemon, wid)
                        results.append(
                            dict(
                                id=wid,
                                ok=True,
                                deleted=result.get("branch_deleted", False),
                                archived=archive,
                                forced=forced,
                            )
                        )
                    continue
            results.append(dict(id=wid, ok=False, reason="changed"))
    return {"results": results}


def _matches(row, filters) -> bool:
    """orca's board shows what its sidebar shows: the search text, "active only", "hide the
    default branch workspace" and a project filter, all combined
    (tmp/orca/src/shared/sidebar-list/sidebar-row-plan.ts:86-90,120-160)."""
    if filters.get("active_only") and not (
        row["agents"] or any(t["status"] == "dispatched" for t in row["tasks"])
    ):
        return False
    if filters.get("hide_main") and row["is_main"]:
        return False
    projects = filters.get("projects") or []
    if projects and row["project_id"] not in projects:
        return False
    lanes = filters.get("lanes") or []
    if lanes and row["lane"] not in lanes:
        return False
    words = str(filters.get("query") or "").casefold().split()
    if words:
        pr = row.get("pr") or {}
        hay = " ".join(
            str(x or "")
            for x in (
                row["name"],
                row["project"],
                row["branch"],
                row.get("comment"),
                row.get("linked_linear"),
                f"#{row['linked_issue']}" if row.get("linked_issue") else "",
                f"#{pr['number']} {pr.get('title', '')}" if pr.get("number") else "",
                *(a["agent"] for a in row["agents"]),
                *(t["title"] for t in row["tasks"]),
            )
        ).casefold()
        if not all(word in hay for word in words):
            return False
    return True


def _targets(svc, p) -> list:
    ids = list(dict.fromkeys(p.ids or ([p.worktree_id] if p.worktree_id else [])))
    trees = [svc.get_worktree(wid) for wid in ids]
    if not trees or any(wt is None or wt.archived_at for wt in trees):
        raise rpc.RpcError(rpc.ErrorCode.NOT_FOUND, "Workspace unavailable")
    return trees


def _person(cc) -> None:
    if not cc.is_person:
        raise rpc.RpcError(rpc.ErrorCode.REFUSED, "Confirm this action in pepo")


async def _apply_pull(daemon, svc, cols) -> dict:
    trees = svc._rows("SELECT * FROM worktrees WHERE archived_at IS NULL")
    result = await linear_sync.pull(daemon, trees, cols)
    for wid, lane in result.pop("moved"):
        svc.conn.execute(
            "UPDATE worktrees SET lane=?, changed_at=? WHERE id=?", (lane, now_ms(), wid)
        )
        svc._publish_worktree(svc.get_worktree(wid))
    return result


async def board(cc, p):
    svc = cc.daemon.service("workspace")
    actions = cc.daemon.service("workspace_actions")
    settings = read_settings(cc.daemon.paths)
    cols = columns.statuses(settings)
    if p.action == "remove":
        return await remove(cc, svc, p.confirmed, p.force)
    if p.action == "archive":
        return await remove(cc, svc, p.confirmed, archive=True)
    if p.action == "unarchive":
        _person(cc)
        wt = svc.get_worktree(p.worktree_id or "")
        if not wt or not wt.archived_at:
            raise rpc.RpcError(rpc.ErrorCode.NOT_FOUND, "Workspace unavailable")
        return await cleanup.unarchive_worktree(svc, wt)
    if p.action == "archived":
        return {"rows": cleanup.archived_rows(svc)}
    if p.action == "columns":
        return {
            "columns": cols,
            "colors": list(columns.COLORS),
            "icons": list(columns.ICONS),
            "sync": settings.board_sync_task_status,
        }
    if p.action.startswith("column_"):
        _person(cc)
        changed = columns.change(cc.daemon, p.action, p)
        return {"columns": changed}
    if p.action == "run":
        return await actions.cleanup.run("run-now" if cc.is_person else "cli")
    if p.action == "report":
        return actions.cleanup.report()
    if p.action == "preview":
        return await actions.cleanup.preview(p.project_id, p.policy if p.policy else "inherit")
    if p.action == "undismiss":
        return {"count": cleanup.undismiss(svc.conn, p.ids or [p.worktree_id or ""])}
    if p.action == "link":
        (wt,) = _targets(svc, p)
        issue = None
        ident = (p.issue or "").strip().upper()
        if ident:
            issue = await linear_sync.check(cc.daemon, ident)
            ident = issue["identifier"]
        svc.conn.execute(
            "UPDATE worktrees SET linked_linear=?, changed_at=? WHERE id=?",
            (ident or None, now_ms(), wt.id),
        )
        svc._publish_worktree(svc.get_worktree(wt.id))
        return {"issue": issue}
    if p.action == "sync":
        return {"sync": await _apply_pull(cc.daemon, svc, cols)}
    if p.action in ("move", "pin", "raise"):
        trees = _targets(svc, p)
        if p.action == "move" and p.lane not in [c["id"] for c in cols]:
            raise rpc.RpcError(rpc.ErrorCode.INVALID_PARAMS, "Lane required")
        now = now_ms()
        pinned = p.pinned
        if p.action == "pin" and pinned is None:
            # one key for a selection: pin them all unless every one is pinned already
            pinned = not all(wt.pinned for wt in trees)
        for offset, wt in enumerate(trees):
            svc.conn.execute(
                "UPDATE worktrees SET lane=?,pinned=?,position=?,changed_at=? WHERE id=?",
                (
                    p.lane if p.action == "move" else wt.lane,
                    pinned if p.action == "pin" else wt.pinned,
                    # keep the selection's order when a group is raised together
                    now + len(trees) - offset if p.action == "raise" else wt.position,
                    now,
                    wt.id,
                ),
            )
            svc._publish_worktree(svc.get_worktree(wt.id))
        out = {"ok": True, "count": len(trees)}
        if p.action == "move" and settings.board_sync_task_status:
            column = next(c for c in cols if c["id"] == p.lane)
            moved = [(wt, column) for wt in trees if columns.lane_of(wt.lane, cols) != p.lane]
            out["sync"] = await linear_sync.push(cc.daemon, moved)
        return out
    trees = svc._rows("SELECT * FROM worktrees WHERE archived_at IS NULL")
    limit = asyncio.Semaphore(4)

    async def inspect(wt):
        async with limit:
            row = card(svc, wt)
            row["lane"] = columns.lane_of(row["lane"], cols)
            if p.action in ("scan", "dismiss"):
                await scan(svc, wt, row)
            else:
                from .review import summary

                row["pr"] = await summary(wt)
            return row

    rows = await asyncio.gather(*(inspect(w) for w in trees))
    if p.action == "dismiss":
        return {"count": cleanup.dismiss(svc.conn, rows, p.ids or [p.worktree_id or ""])}
    if (
        p.action == "list"
        and settings.board_sync_task_status
        and any(wt.linked_linear for wt in trees)
        and time.monotonic() - actions.pulled_at > PULL_EVERY_S
    ):
        # Linear to board in the background: the next refresh shows what moved
        actions.pulled_at = time.monotonic()
        actions.spawn(_apply_pull(cc.daemon, svc, cols))
    order = [c["id"] for c in cols]
    rows = [row for row in rows if _matches(row, p.filters)]
    rows.sort(
        key=lambda r: (
            order.index(r["lane"]),
            0 if p.manual else -int(r["pinned"]),
            -((r["position"] or r["created_at"]) if p.manual else r["activity"]),
            r["name"].casefold(),
        )
    )
    return {"rows": rows, "columns": cols}
