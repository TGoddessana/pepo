"""Cleanup rules: global and per project, what they match, and the automatic run.

The rules are orca's (tmp/orca/src/shared/workspace-cleanup/workspace-cleanup-policy.ts:11-20,
75-90): finished bot workspaces (on by default), merged, unchanged after N days, inactive after
N days (delete or archive), finished automation runs, released orchestration workers, and
"keep workspaces with ignored files". A project can turn cleanup off or carry its own rules
(lines 32-36). The rules run by themselves at daemon start and every hour, and on demand
(workspace-cleanup-run.ts:17 triggers: startup, hourly, settings, run-now, cli); each run
leaves a report. A run only ever removes a workspace the scan found free of every protection
(workspace/board.py scan), re-checked under the workspace lock right before it goes.

One thing pepo does that orca 19f0a42 cannot yet (WORKSPACE_ARCHIVE_SUPPORTED = false,
workspace-cleanup-policy.ts:72): archive. Archiving removes the folder and keeps the branch
and the workspace's record, so it can be opened again later.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
from pathlib import Path
from typing import Any

from pepo.contracts import rpc
from pepo.contracts.ids import now_ms
from pepo.git.runner import GitError, git
from pepo.settings import read_settings

from .masking import mask

log = logging.getLogger("pepo.workspace.cleanup")

MIN_DAYS, MAX_DAYS = 1, 3650  # workspace-cleanup-policy.ts:1-2
RULE_KEYS = ("bots", "merged", "unchanged", "inactive", "automations", "workers")
DAY_MS = 86_400_000
STARTUP_DELAY_S = 120.0
HOURLY_S = 3600.0
REPORT_RUNS = 20  # workspace-cleanup-run.ts:15-16
REPORT_ROWS = 200
CLASSIFIER = 2


def default_rules() -> dict[str, Any]:
    """workspace-cleanup-policy.ts:75-85"""
    return dict(
        bots=True,
        merged=False,
        unchanged=False,
        unchanged_days=1,
        inactive=False,
        inactive_days=30,
        inactive_action="archive",
        automations=False,
        workers=False,
        keep_ignored=True,
    )


def _days(value: Any, fallback: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float) or value != value:
        return fallback
    return min(MAX_DAYS, max(MIN_DAYS, round(value)))


def normalize_rules(value: Any, base: dict[str, Any] | None = None) -> dict[str, Any]:
    """Each field is repaired on its own: a missing or wrong one takes its default
    (normalizeWorkspaceCleanupRules, workspace-cleanup-policy.ts:112-140)."""
    rules = dict(base or default_rules())
    source = value if isinstance(value, dict) else {}
    for key in (*RULE_KEYS, "keep_ignored"):
        if isinstance(source.get(key), bool):
            rules[key] = source[key]
    for key in ("unchanged_days", "inactive_days"):
        rules[key] = _days(source.get(key), rules[key])
    if source.get("inactive_action") in ("delete", "archive"):
        rules["inactive_action"] = source["inactive_action"]
    return rules


def global_rules(settings: Any) -> dict[str, Any]:
    return normalize_rules(
        dict(
            bots=settings.cleanup_bots,
            merged=settings.cleanup_merged,
            unchanged=settings.cleanup_unchanged,
            unchanged_days=settings.cleanup_days,
            inactive=settings.cleanup_inactive,
            inactive_days=settings.cleanup_inactive_days,
            inactive_action=getattr(settings, "cleanup_inactive_action", "archive"),
            automations=settings.cleanup_automations,
            workers=settings.cleanup_workers,
            keep_ignored=settings.cleanup_keep_ignored,
        )
    )


def normalize_project_policy(value: Any) -> dict[str, Any] | None:
    """None inherits the global rules; {"mode":"off"}; {"mode":"custom","rules":{...}}."""
    if not isinstance(value, dict) or value.get("mode") not in ("off", "custom"):
        return None
    if value["mode"] == "off":
        return {"mode": "off"}
    return {"mode": "custom", "rules": normalize_rules(value.get("rules"))}


def resolve(settings: Any, project: Any, override: Any = "inherit") -> tuple[str, dict[str, Any]]:
    """("global" | "project-off" | "project-custom", rules) for one project
    (resolveWorkspaceCleanupPolicy). `override` previews a policy that is not saved yet."""
    policy = getattr(project, "cleanup_policy", None) if override == "inherit" else override
    policy = normalize_project_policy(policy)
    if policy is None:
        return "global", global_rules(settings)
    if policy["mode"] == "off":
        return "project-off", {**global_rules(settings), **dict.fromkeys(RULE_KEYS, False)}
    return "project-custom", policy["rules"]


def any_rule_on(rules: dict[str, Any]) -> bool:
    return any(rules[key] for key in RULE_KEYS)


def fingerprint(branch: str, head: str, clean: bool | None, activity: int) -> str:
    """createWorkspaceCleanupFingerprint (workspace-cleanup.ts:229-244): a dismissal holds
    until the branch, its head, its cleanliness or the day of last activity changes."""
    state = "unknown" if clean is None else "clean" if clean else "dirty"
    return "|".join(map(str, (CLASSIFIER, branch, head, state, (activity or 0) // DAY_MS)))


# ---------------------------------------------------------------- merge evidence


async def landed(wt, head: str, base_sha: str, pr: dict | None = None) -> str:
    """How HEAD's work reached the base: "ancestor", "squash" (git proves the whole branch
    diff is in the base as one or several commits), "pr" (a merged pull request whose head is
    this HEAD), or "". orca: WorkspaceCleanupMergeEvidence.headInDefaultBranch /
    mergedReview.containsHead (workspace-cleanup.ts:27-47,266-275)."""
    merged = await git("merge-base", "--is-ancestor", head, base_sha, cwd=wt.path, check=False)
    if merged.code not in (0, 1):
        raise GitError(merged)
    if merged.ok:
        return "ancestor"
    if pr and pr.get("state") == "MERGED" and pr.get("headRefOid") == head:
        return "pr"
    fork = await git("merge-base", head, base_sha, cwd=wt.path, check=False)
    if not fork.ok or not fork.stdout.strip():
        return ""
    # rebase merge: every commit has a patch-equivalent in the base
    cherry = await git("cherry", base_sha, head, cwd=wt.path, check=False)
    lines = cherry.stdout.split("\n") if cherry.ok else ["+"]
    if any(lines) and all(line.startswith("-") for line in lines if line):
        return "squash"
    # squash merge: the branch as one commit on its fork point has a patch-equivalent
    tree = (await git("rev-parse", head + "^{tree}", cwd=wt.path)).stdout.strip()
    probe = await git(
        "-c",
        "user.name=pepo",
        "-c",
        "user.email=pepo@localhost",
        "commit-tree",
        tree,
        "-p",
        fork.stdout.strip(),
        "-m",
        "cleanup probe",
        cwd=wt.path,
        check=False,
    )
    if probe.ok and probe.stdout.strip():
        cherry = await git("cherry", base_sha, probe.stdout.strip(), cwd=wt.path, check=False)
        if cherry.ok and cherry.stdout.startswith("-"):
            return "squash"
    return ""


# ---------------------------------------------------------------- dismissals


def dismissals(conn) -> dict[str, str]:
    return {
        row["worktree_id"]: row["fingerprint"]
        for row in conn.execute("SELECT worktree_id, fingerprint FROM cleanup_dismissals")
    }


def dismiss(conn, rows: list[dict], ids: list[str]) -> int:
    count = 0
    for row in rows:
        if row["id"] in ids and row.get("fingerprint"):
            conn.execute(
                "INSERT OR REPLACE INTO cleanup_dismissals(worktree_id,fingerprint,dismissed_at)"
                " VALUES(?,?,?)",
                (row["id"], row["fingerprint"], now_ms()),
            )
            count += 1
    return count


def undismiss(conn, ids: list[str]) -> int:
    return sum(
        conn.execute("DELETE FROM cleanup_dismissals WHERE worktree_id=?", (wid,)).rowcount
        for wid in ids
    )


# ---------------------------------------------------------------- archive


async def archive_worktree(svc, wt) -> dict:
    """Remove the folder, keep the branch and the record (archived_at). The project's archive
    hook runs first, as it does before a removal."""
    return await svc.remove_worktree(wt.id, keep_record=True)


async def unarchive_worktree(svc, wt) -> dict:
    project = svc.get_project(wt.project_id)
    if Path(wt.path).exists():
        raise rpc.RpcError(rpc.ErrorCode.CONFLICT, "Something else is at that folder now.")
    exists = await git(
        "show-ref", "--verify", "--quiet", f"refs/heads/{wt.branch}", cwd=project.path, check=False
    )
    if not exists.ok:
        raise rpc.RpcError(rpc.ErrorCode.NOT_FOUND, f"Branch {wt.branch} no longer exists.")
    Path(wt.path).parent.mkdir(parents=True, exist_ok=True)
    await git("worktree", "add", "--", wt.path, wt.branch, cwd=project.path)
    with svc.daemon.store.tx() as c:
        c.execute(
            "UPDATE worktrees SET archived_at=NULL, changed_at=? WHERE id=?", (now_ms(), wt.id)
        )
    restored = svc.get_worktree(wt.id)
    svc._publish_worktree(restored)
    return dict(ok=True, path=wt.path)


def archived_rows(svc) -> list[dict]:
    rows = []
    for wt in svc._rows(
        "SELECT * FROM worktrees WHERE archived_at IS NOT NULL ORDER BY archived_at DESC"
    ):
        project = svc.get_project(wt.project_id)
        rows.append(
            dict(
                id=wt.id,
                name=wt.name,
                branch=wt.branch,
                path=wt.path,
                archived_at=wt.archived_at,
                project=(project.display_name or project.name) if project else "",
                project_id=wt.project_id,
            )
        )
    return rows


# ---------------------------------------------------------------- the automatic run


class CleanupRunner:
    """Applies the enabled rules. One run at a time; the next is scheduled with a plain timer,
    so a daemon that is torn down leaves no pending task behind."""

    def __init__(self, daemon):
        self.daemon = daemon
        self.running: asyncio.Task | None = None
        self.next_run_at: int | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._closed = False
        daemon.add_listener(["settings.changed", "project.changed"], self._on_settings)

    # scheduling ---------------------------------------------------------

    def start(self, delay: float = STARTUP_DELAY_S) -> None:
        self._schedule(delay, "startup")

    def _schedule(self, delay: float, trigger: str) -> None:
        if self._closed:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._timer:
            self._timer.cancel()
        self.next_run_at = now_ms() + int(delay * 1000)
        self._timer = loop.call_later(delay, self._fire, trigger)

    def _fire(self, trigger: str) -> None:
        self._timer = None
        if self._closed:
            return
        if self.running is None or self.running.done():
            self.running = asyncio.get_running_loop().create_task(self._scheduled(trigger))

    async def _scheduled(self, trigger: str) -> None:
        try:
            if self.rules_on():
                await self.run(trigger)
        except Exception as e:  # noqa: BLE001  a failed pass must not stop the next one
            log.warning("cleanup run failed: %s", mask(str(e))[:300])
        finally:
            self._schedule(HOURLY_S, "hourly")

    def _on_settings(self, topic: str, payload: Any) -> None:
        """A rule that was just switched on acts soon ("After a rule change"), not in an hour."""
        payload = payload if isinstance(payload, dict) else {}
        if topic == "project.changed":
            if not (payload.get("project") or {}).get("cleanup_policy"):
                return
        elif not any(str(key).startswith("cleanup_") for key in payload.get("changed") or []):
            return
        if self._timer is not None and (self.running is None or self.running.done()):
            self._schedule(min(30.0, STARTUP_DELAY_S), "settings")

    def rules_on(self) -> bool:
        svc = self.daemon.service("workspace")
        settings = read_settings(self.daemon.paths)
        return any(any_rule_on(resolve(settings, p)[1]) for p in svc.list_projects())

    async def shutdown(self) -> None:
        self._closed = True
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if self.running and not self.running.done():
            self.running.cancel()
            try:
                await self.running
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    # running -------------------------------------------------------------

    async def evaluate(self, overrides: dict[str, Any] | None = None) -> list[dict]:
        """Every live workspace with what the rules would do to it. Read only."""
        from .board import card, scan

        svc = self.daemon.service("workspace")
        limit = asyncio.Semaphore(4)

        async def one(wt):
            async with limit:
                row = card(svc, wt)
                await scan(svc, wt, row, policy=(overrides or {}).get(wt.project_id, "inherit"))
                return wt, row

        trees = svc._rows("SELECT * FROM worktrees WHERE archived_at IS NULL")
        return list(await asyncio.gather(*(one(wt) for wt in trees)))

    @staticmethod
    def planned(row: dict) -> str:
        if not row.get("token") or not row.get("suggested"):
            return "kept"
        return "archived" if row.get("rule_action") == "archive" else "removed"

    async def preview(self, project_id: str | None, policy: Any) -> dict:
        overrides = {project_id: policy} if project_id else None
        rows = []
        for _, row in await self.evaluate(overrides):
            if project_id and row["project_id"] != project_id:
                continue
            rows.append(self._line(row, self.planned(row)))
        return dict(evaluated_at=now_ms(), rows=rows)

    @staticmethod
    def _line(row: dict, outcome: str, **more: Any) -> dict:
        return dict(
            id=row["id"],
            name=row["name"],
            project=row["project"],
            branch=row["branch"],
            path=row["path"],
            outcome=outcome,
            reason=row.get("rule") or "",
            keep=(row.get("reasons") or [""])[0] if outcome == "kept" else "",
            policy=row.get("policy", "global"),
            **more,
        )

    async def run(self, trigger: str) -> dict:
        """Apply the rules once and store the report."""
        from .board import card, detach, scan

        svc = self.daemon.service("workspace")
        actions = self.daemon.service("workspace_actions")
        started = now_ms()
        lines: list[dict] = []
        for wt, row in await self.evaluate():
            outcome = self.planned(row)
            if outcome == "kept":
                lines.append(self._line(row, "kept"))
                continue
            async with actions.locks.setdefault(wt.id, asyncio.Lock()):
                current = svc.get_worktree(wt.id)
                if current is None or current.archived_at:
                    continue
                # the re-check right before it goes (keptOnRecheck, workspace-cleanup-run.ts:52)
                again = card(svc, current)
                await scan(svc, current, again)
                if again.get("token") != row["token"] or self.planned(again) != outcome:
                    lines.append(self._line(again, "kept", kept_on_recheck=True))
                    continue
                try:
                    if outcome == "archived":
                        await archive_worktree(svc, current)
                        lines.append(self._line(again, "archived"))
                    else:
                        result = await svc.remove_worktree(
                            current.id,
                            delete_branch_too=bool(again["merged"]),
                            force_branch=again.get("landed") in ("squash", "pr"),
                        )
                        kept = "" if result.get("branch_deleted") else current.branch
                        lines.append(self._line(again, "removed", branch_kept=kept))
                    detach(self.daemon, current.id)
                except (rpc.RpcError, GitError, OSError) as e:
                    lines.append(self._line(again, "failed", error=mask(str(e))[:300]))
        order = {"removed": 0, "archived": 0, "failed": 0, "kept": 1}
        lines.sort(key=lambda line: order[line["outcome"]])
        counts = {k: sum(line["outcome"] == k for line in lines) for k in order}
        report = dict(
            id="clean_" + secrets.token_hex(6),
            trigger=trigger,
            started_at=started,
            finished_at=now_ms(),
            counts=counts,
            rows=lines[:REPORT_ROWS],
        )
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT INTO cleanup_runs(id,trigger,started_at,finished_at,report) VALUES(?,?,?,?,?)",
                (report["id"], trigger, started, report["finished_at"], json.dumps(report)),
            )
            c.execute(
                "DELETE FROM cleanup_runs WHERE id NOT IN"
                " (SELECT id FROM cleanup_runs ORDER BY started_at DESC, rowid DESC LIMIT ?)",
                (REPORT_RUNS,),
            )
        if counts["removed"] or counts["archived"] or counts["failed"]:
            self.daemon.publish(
                "workspace.updated",
                rpc.WorkspaceEvent(worktree_id="", domain="cleanup", action="run"),
            )
        return report

    def report(self) -> dict:
        rows = self.daemon.store.conn.execute(
            "SELECT report FROM cleanup_runs ORDER BY started_at DESC, rowid DESC LIMIT ?",
            (REPORT_RUNS,),
        ).fetchall()
        return dict(
            runs=[json.loads(r["report"]) for r in rows],
            running=bool(self.running and not self.running.done()),
            next_run_at=self.next_run_at if self.rules_on() else None,
        )


def force_token(wt, row: dict, head: str, status: str) -> str:
    """Binds a forced removal to the exact state the person read the warning about."""
    return hashlib.sha256(
        repr(("force", wt.id, wt.path, row.get("branch"), head, status, row["reasons"])).encode()
    ).hexdigest()
