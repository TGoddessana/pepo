"""service('usage'): scans the agents' records into usage_events, answers the Stats & Usage
questions, keeps pepo's own counters and the plan usage the agents report.

Decisions (docs/11 section 2):
- Tracking is per provider and off until the person turns it on (orca scanState.enabled,
  tmp/orca/src/main/claude-usage/store.ts:43). A scan reads only what changed.
- Reading happens in a worker thread; rows are stored on the daemon's own thread in batches.
- Scope "pepo" keeps sessions whose folder is inside a pepo project or worktree (orca's scope
  'orca', tmp/orca/src/main/claude-usage/claude-usage-scope-filters.ts).
- Plan usage comes only from what the agents themselves report: Claude's status line payload and
  Codex's session records. pepo never reads a sign-in to ask a provider's usage endpoint (orca's
  "live terminal readings only" mode, claude-oauth-usage-setting.tsx:24-27).
- Counters follow orca's collector (tmp/orca/src/main/stats/collector.ts:63-88,163-190): an
  agent that starts working counts as spawned, its working time adds up when it stops, a pull
  request made from a pepo worktree counts once.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
from pathlib import Path
from typing import Any

from pepo.accounts import homes
from pepo.contracts import p5_data as c
from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import DaemonContext
from pepo.settings import read_settings

from . import polling, scanner
from .records import UsageEvent, claude_windows, codex_windows

log = logging.getLogger("pepo.usage")

RANGE_DAYS = {"7d": 7, "30d": 30, "90d": 90}
STALE_AFTER_MS = 60_000  # a summary older than this starts a scan in the background
LIMITS_PROBE_MS = 30_000
MAX_COUNTED_PRS = 2000  # collector.ts: countedPRs is capped
UNKNOWN = "Unknown"
# total tokens: Claude counts cache reads and writes apart from input; Codex and OpenCode input
# already holds the cached part
TOTAL = "(input + output + CASE provider WHEN 'claude' THEN cache_read + cache_write ELSE 0 END)"
PROMPT = "(CASE provider WHEN 'claude' THEN input + cache_read + cache_write ELSE input END)"
SUMS = (
    "COUNT(*) AS turns, COUNT(DISTINCT provider || ':' || session_id) AS sessions,"
    " COALESCE(SUM(input),0) AS input, COALESCE(SUM(output),0) AS output,"
    " COALESCE(SUM(cache_read),0) AS cache_read, COALESCE(SUM(cache_write),0) AS cache_write,"
    " COALESCE(SUM(reasoning),0) AS reasoning,"
    f" COALESCE(SUM({TOTAL}),0) AS total, COALESCE(SUM({PROMPT}),0) AS prompt,"
    " SUM(cost_usd) AS cost, COALESCE(SUM(cost_usd IS NULL),0) AS unpriced"
)


def _like(path: str) -> str:
    return path.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"


class UsageService:
    def __init__(self, daemon: DaemonContext):
        self.daemon = daemon
        self._lock = asyncio.Lock()
        self._scanning: set[str] = set()
        self._task: asyncio.Task[Any] | None = None
        self._working: dict[str, int] = {}  # agent session id -> when it started working
        self._limits_probed_at = 0
        self.conn.execute("INSERT OR IGNORE INTO usage_stats(id) VALUES (1)")
        # round 2: usage polling (pepo.usage.polling) and where each reading came from
        self.poller = polling.LimitsPoller(daemon, self._save_polled)
        self._sources: dict[tuple[str, str], str] = self._load_sources()
        self.on_limits: list[Any] = []  # callbacks(provider, account_id) after a new reading

    @property
    def conn(self) -> sqlite3.Connection:
        return self.daemon.store.conn

    # ------------------------------------------------------------------ sources

    def enabled(self, provider: str) -> bool:
        return read_settings(self.daemon.paths).usage_enabled.get(provider) is True

    def homes(self, provider: str) -> list[Path]:
        paths = self.daemon.paths
        if provider == "opencode":
            # the person's own store, then each OpenCode account's private data folder
            return [
                homes.xdg_data_home(paths) / "opencode",
                *(h / "data" / "opencode" for h in homes.account_homes(paths, "opencode")),
            ]
        if provider == "muse":
            return [homes.xdg_data_home(paths) / "muse" / "sessions"]
        return [homes.default_home(paths, provider), *homes.account_homes(paths, provider)]

    def files(self, provider: str) -> list[str]:
        dirs = self.homes(provider)
        if provider == "claude":
            return sorted(scanner.claude_files(dirs))
        if provider == "codex":
            return sorted(scanner.codex_files(dirs))
        if provider == "muse":
            return sorted(scanner.muse_files(dirs))
        return sorted(scanner.opencode_files(dirs))

    # ------------------------------------------------------------------ scanning

    def scan_states(self) -> list[c.UsageScanState]:
        rows = {r["provider"]: r for r in self.conn.execute("SELECT * FROM usage_scans")}
        out = []
        for provider in c.USAGE_PROVIDERS:
            row = rows.get(provider)
            files, events = self.conn.execute(
                "SELECT (SELECT COUNT(*) FROM usage_files WHERE provider=?),"
                " EXISTS(SELECT 1 FROM usage_events WHERE provider=?)",
                (provider, provider),
            ).fetchone()
            out.append(
                c.UsageScanState(
                    provider=provider,
                    enabled=self.enabled(provider),
                    scanning=provider in self._scanning,
                    last_scan_started_at=row["started_at"] if row else None,
                    last_scan_completed_at=row["completed_at"] if row else None,
                    last_scan_error=row["error"] if row else None,
                    has_data=bool(events),
                    files=int(files),
                )
            )
        return out

    def _known(self, provider: str) -> dict[str, scanner.Known]:
        return {
            r["path"]: scanner.Known(
                r["size"], r["mtime_ns"], r["inode"], r["parsed_bytes"], json.loads(r["state"])
            )
            for r in self.conn.execute("SELECT * FROM usage_files WHERE provider=?", (provider,))
        }

    def _store(self, results: list[scanner.FileResult]) -> None:
        at = now_ms()
        with self.daemon.store.tx() as conn:
            for res in results:
                if res.reset:
                    conn.execute("DELETE FROM usage_events WHERE file=?", (res.path,))
                conn.executemany(
                    # a later row of the same response can carry fuller usage: keep the bigger
                    # one (orca dedupeClaudeUsageTurns, transcript-record-parser.ts:70-97)
                    "INSERT INTO usage_events(provider,event_key,file,session_id,at,day,model,cwd,"
                    "input,output,cache_read,cache_write,cache_write_1h,reasoning,long_context,"
                    "cost_usd) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                    " ON CONFLICT(provider,event_key) DO UPDATE SET input=excluded.input,"
                    " output=excluded.output, cache_read=excluded.cache_read,"
                    " cache_write=excluded.cache_write, cache_write_1h=excluded.cache_write_1h,"
                    " reasoning=excluded.reasoning, long_context=excluded.long_context,"
                    " cost_usd=excluded.cost_usd, model=COALESCE(excluded.model, model)"
                    " WHERE excluded.input+excluded.output+excluded.cache_read+excluded.cache_write"
                    " > input+output+cache_read+cache_write",
                    [self._row(res.path, ev) for ev in res.events],
                )
                conn.execute(
                    "INSERT INTO usage_files(path,provider,size,mtime_ns,inode,parsed_bytes,state,"
                    "scanned_at) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET"
                    " size=excluded.size, mtime_ns=excluded.mtime_ns, inode=excluded.inode,"
                    " parsed_bytes=excluded.parsed_bytes, state=excluded.state,"
                    " scanned_at=excluded.scanned_at",
                    (
                        res.path,
                        res.provider,
                        res.size,
                        res.mtime_ns,
                        res.inode,
                        res.parsed_bytes,
                        json.dumps(res.state),
                        at,
                    ),
                )

    @staticmethod
    def _row(path: str, ev: UsageEvent) -> tuple[Any, ...]:
        return (
            ev.provider,
            ev.event_key,
            path,
            ev.session_id,
            ev.at,
            ev.day,
            ev.model,
            ev.cwd,
            ev.input,
            ev.output,
            ev.cache_read,
            ev.cache_write,
            ev.cache_write_1h,
            ev.reasoning,
            int(ev.long_context),
            ev.cost_usd,
        )

    def _forget_missing(self, provider: str, files: list[str]) -> None:
        """A transcript the person deleted: its file row goes. Its usage stays counted, as the
        tokens were spent (orca keeps rollups of deleted sources too)."""
        present = set(files)
        gone = [
            r["path"]
            for r in self.conn.execute("SELECT path FROM usage_files WHERE provider=?", (provider,))
            if r["path"] not in present
        ]
        if gone:
            with self.daemon.store.tx() as conn:
                conn.executemany("DELETE FROM usage_files WHERE path=?", [(p,) for p in gone])

    async def _scan_provider(self, provider: str, force: bool) -> None:
        started = now_ms()
        self._scanning.add(provider)
        self.conn.execute(
            "INSERT INTO usage_scans(provider, started_at) VALUES (?,?)"
            " ON CONFLICT(provider) DO UPDATE SET started_at=excluded.started_at",
            (provider, started),
        )
        error: str | None = None
        try:
            if force:
                with self.daemon.store.tx() as conn:
                    conn.execute("DELETE FROM usage_events WHERE provider=?", (provider,))
                    conn.execute("DELETE FROM usage_files WHERE provider=?", (provider,))
            files = await asyncio.to_thread(self.files, provider)
            self._forget_missing(provider, files)
            more = True
            while more:
                known = self._known(provider)
                results, more = await asyncio.to_thread(scanner.scan, provider, files, known)
                if results:
                    self._store(results)
                    if provider == "codex":
                        self._codex_limits_from(results)
                await asyncio.sleep(0)
        except Exception as e:  # one provider's failure must not stop the others
            log.exception("usage scan failed: %s", provider)
            error = f"{type(e).__name__}: {e}"[:300]
        finally:
            self._scanning.discard(provider)
            self.conn.execute(
                "UPDATE usage_scans SET completed_at=?, error=? WHERE provider=?",
                (now_ms(), error, provider),
            )
            self.daemon.publish(
                "usage.updated", c.UsageUpdatedEvent(kind="scan", provider=provider)
            )

    async def refresh(self, provider: str = "all", force: bool = False) -> list[c.UsageScanState]:
        providers = c.USAGE_PROVIDERS if provider == "all" else (provider,)
        async with self._lock:
            for name in providers:
                if self.enabled(name):
                    await self._scan_provider(name, force)
        return self.scan_states()

    def refresh_if_stale(self) -> None:
        """Start a scan in the background when the numbers are older than a minute."""
        if self._task and not self._task.done():
            return
        now = now_ms()
        stale = False
        for st in self.scan_states():
            last = st.last_scan_completed_at or 0
            if st.enabled and not st.scanning and now - last > STALE_AFTER_MS:
                stale = True
        if stale:
            self._task = asyncio.get_running_loop().create_task(self.refresh())

    async def set_enabled(self, provider: str, enabled: bool) -> list[c.UsageScanState]:
        from pepo.contracts import rpc
        from pepo.settings import update_settings

        current = dict(read_settings(self.daemon.paths).usage_enabled)
        current[provider] = enabled
        try:
            update_settings(self.daemon.paths, {"usage_enabled": current})
        except (OSError, ValueError) as e:
            raise RpcError(ErrorCode.BAD_STATE, f"settings.json was not changed: {e}") from None
        settings = read_settings(self.daemon.paths)
        self.daemon.publish(
            "settings.changed",
            rpc.SettingsChangedEvent(settings=settings, changed=["usage_enabled"]),
        )
        if enabled:
            self.refresh_if_stale()
        return self.scan_states()

    # ------------------------------------------------------------------ questions

    def _roots(self, project_id: str | None = None) -> list[str]:
        """The folders of pepo's projects and worktrees (of one project when given)."""
        sql = "SELECT path FROM projects" + (" WHERE id=?" if project_id else "")
        args: tuple[Any, ...] = (project_id,) if project_id else ()
        roots = [r[0] for r in self.conn.execute(sql, args)]
        sql = "SELECT path FROM worktrees" + (" WHERE project_id=?" if project_id else "")
        roots += [r[0] for r in self.conn.execute(sql, args)]
        return sorted(set(roots))

    def _labels(self) -> list[tuple[str, str]]:
        """(folder, project name), longest folder first, to name a session's project."""
        out: list[tuple[str, str]] = []
        for r in self.conn.execute(
            "SELECT p.path AS ppath, COALESCE(p.display_name, p.name) AS name, w.path AS wpath"
            " FROM projects p LEFT JOIN worktrees w ON w.project_id = p.id"
        ):
            out.append((r["ppath"], r["name"]))
            if r["wpath"]:
                out.append((r["wpath"], r["name"]))
        return sorted(set(out), key=lambda x: -len(x[0]))

    @staticmethod
    def project_label(cwd: str | None, labels: list[tuple[str, str]]) -> str:
        if not cwd:
            return UNKNOWN
        for folder, name in labels:
            if cwd == folder or cwd.startswith(folder.rstrip("/") + "/"):
                return name
        return os.path.basename(cwd.rstrip("/")) or cwd

    def _where(self, q: c.UsageQuery, provider: str | None = None) -> tuple[str, list[Any]]:
        parts: list[str] = []
        args: list[Any] = []
        name = provider or (q.provider if q.provider != "all" else None)
        if name:
            parts.append("provider = ?")
            args.append(name)
        if q.range in RANGE_DAYS:
            parts.append("at >= ?")
            args.append(now_ms() - RANGE_DAYS[q.range] * 86_400_000)
        if q.scope == "pepo" or q.project_id:
            roots = self._roots(q.project_id)
            if not roots:
                parts.append("0")
            else:
                ors = []
                for root in roots:
                    ors.append("cwd = ? OR cwd LIKE ? ESCAPE '\\'")
                    args += [root, _like(root.rstrip("/"))]
                parts.append("(" + " OR ".join(ors) + ")")
        return (" WHERE " + " AND ".join(parts)) if parts else "", args

    @staticmethod
    def _totals(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "sessions": row["sessions"],
            "turns": row["turns"],
            "input_tokens": row["input"],
            "output_tokens": row["output"],
            "cache_read_tokens": row["cache_read"],
            "cache_write_tokens": row["cache_write"],
            "reasoning_tokens": row["reasoning"],
            "total_tokens": row["total"],
            "estimated_cost_usd": row["cost"],
            "has_unpriced_models": bool(row["unpriced"]),
        }

    def _summary(self, q: c.UsageQuery, provider: str | None) -> c.UsageSummary:
        where, args = self._where(q, provider)
        row = self.conn.execute(
            f"SELECT {SUMS}, COUNT(DISTINCT day) AS days FROM usage_events{where}", args
        ).fetchone()
        rate = row["cache_read"] / row["prompt"] if row["prompt"] else None
        top = self.conn.execute(
            f"SELECT model, SUM({TOTAL}) AS t FROM usage_events{where}"
            " GROUP BY model ORDER BY t DESC LIMIT 1",
            args,
        ).fetchone()
        return c.UsageSummary(
            provider=provider or q.provider,
            scope=q.scope,
            range=q.range,
            cache_reuse_rate=rate,
            top_model=(top["model"] or UNKNOWN) if top else None,
            active_days=row["days"],
            **self._totals(row),
        )

    def snapshot(self, q: c.UsageQuery) -> c.UsageSnapshot:
        where, args = self._where(q)
        labels = self._labels()
        summary = self._summary(q, None)
        providers = []
        if q.provider == "all":
            for name in c.USAGE_PROVIDERS:
                one = self._summary(q, name)
                if one.turns:
                    providers.append(one)
        daily = [
            c.UsageDailyPoint(
                day=r["day"],
                input_tokens=r["input"],
                output_tokens=r["output"],
                cache_read_tokens=r["cache_read"],
                cache_write_tokens=r["cache_write"],
                total_tokens=r["total"],
            )
            for r in self.conn.execute(
                f"SELECT day, {SUMS} FROM usage_events{where} GROUP BY day ORDER BY day", args
            )
        ]
        models = [
            c.UsageBreakdownRow(
                key=f"{r['provider']}:{r['model'] or ''}",
                label=r["model"] or UNKNOWN,
                provider=r["provider"],
                **self._totals(r),
            )
            for r in self.conn.execute(
                f"SELECT provider, model, {SUMS} FROM usage_events{where}"
                " GROUP BY provider, model ORDER BY total DESC",
                args,
            )
        ]
        by_project: dict[str, dict[str, Any]] = {}
        for r in self.conn.execute(
            f"SELECT cwd, {SUMS} FROM usage_events{where} GROUP BY cwd", args
        ):
            label = self.project_label(r["cwd"], labels)
            acc = by_project.setdefault(label, {"cost": None, "unpriced": 0})
            for k in (
                "turns",
                "sessions",
                "input",
                "output",
                "cache_read",
                "cache_write",
                "reasoning",
                "total",
            ):
                acc[k] = acc.get(k, 0) + r[k]
            if r["cost"] is not None:
                acc["cost"] = (acc["cost"] or 0.0) + r["cost"]
            acc["unpriced"] += r["unpriced"]
        projects = sorted(
            (
                c.UsageBreakdownRow(key=label, label=label, **self._totals(acc))  # type: ignore[arg-type]
                for label, acc in by_project.items()
            ),
            key=lambda row: -row.total_tokens,
        )
        if projects:
            summary.top_project = projects[0].label
        sessions = [
            c.UsageSessionRow(
                provider=r["provider"],
                session_id=r["session_id"],
                last_active_at=r["last"],
                duration_minutes=max(0, round((r["last"] - r["first"]) / 60_000)),
                project_label=self.project_label(r["cwd"], labels),
                model=r["model"],
                turns=r["turns"],
                input_tokens=r["input"],
                output_tokens=r["output"],
                cache_read_tokens=r["cache_read"],
                cache_write_tokens=r["cache_write"],
                total_tokens=r["total"],
            )
            for r in self.conn.execute(
                f"SELECT provider, session_id, MAX(at) AS last, MIN(at) AS first, MAX(cwd) AS cwd,"
                f" MAX(model) AS model, {SUMS} FROM usage_events{where}"
                " GROUP BY provider, session_id ORDER BY last DESC LIMIT ?",
                [*args, q.sessions],
            )
        ]
        return c.UsageSnapshot(
            scan=self.scan_states(),
            summary=summary,
            providers=providers,
            daily=daily,
            models=models,
            projects=projects,
            recent_sessions=sessions,
        )

    # ------------------------------------------------------------------ pepo's own counters

    def stats(self) -> c.StatsSummary:
        row = self.conn.execute("SELECT * FROM usage_stats WHERE id=1").fetchone()
        return c.StatsSummary(
            total_agents_spawned=row["agents_spawned"],
            total_agent_time_ms=row["agent_time_ms"],
            total_prs_created=row["prs_created"],
            first_event_at=row["first_event_at"],
        )

    def _stat(self, sql: str, args: tuple[Any, ...] = (), at: int | None = None) -> None:
        at = at or now_ms()
        self.conn.execute(
            f"UPDATE usage_stats SET {sql}, first_event_at=COALESCE(first_event_at, ?) WHERE id=1",
            (*args, at),
        )

    def on_agent_status(self, topic: str, data: dict[str, Any]) -> None:
        """collector.ts:63-88: working starts a run, anything else (or its end) closes it."""
        agent = data.get("agent") or {}
        sid = agent.get("id")
        if not sid:
            return
        working = agent.get("state") == "working" and not agent.get("ended_at")
        at = now_ms()
        if working and sid not in self._working:
            self._working[sid] = at
            self._stat("agents_spawned = agents_spawned + 1", at=at)
            self.daemon.publish("usage.updated", c.UsageUpdatedEvent(kind="stats"))
        elif not working and sid in self._working:
            started = self._working.pop(sid)
            self._stat("agent_time_ms = agent_time_ms + ?", (max(0, at - started),), at=at)
            self.daemon.publish("usage.updated", c.UsageUpdatedEvent(kind="stats"))

    def on_workspace_updated(self, topic: str, data: dict[str, Any]) -> None:
        """A pull request made from a pepo worktree (workspace.review, action "create")."""
        if data.get("domain") != "review" or data.get("action") != "create":
            return
        row = self.conn.execute("SELECT counted_prs FROM usage_stats WHERE id=1").fetchone()
        counted: list[str] = json.loads(row["counted_prs"])
        branch = self.conn.execute(
            "SELECT branch FROM worktrees WHERE id=?", (data.get("worktree_id"),)
        ).fetchone()
        key = f"{data.get('worktree_id')}:{branch[0] if branch else ''}"
        if key in counted:  # one branch has one pull request: a second "create" is a retry
            return
        counted = [*counted, key][-MAX_COUNTED_PRS:]
        self._stat("prs_created = prs_created + 1, counted_prs = ?", (json.dumps(counted),))
        self.daemon.publish("usage.updated", c.UsageUpdatedEvent(kind="stats"))

    def close_out(self) -> None:
        """Daemon stop: running work stops being timed here (collector.ts closeOutLiveAgents)."""
        at = now_ms()
        for sid in list(self._working):
            started = self._working.pop(sid)
            self._stat("agent_time_ms = agent_time_ms + ?", (max(0, at - started),), at=at)

    # ------------------------------------------------------------------ plan usage

    def _accounts(self) -> Any | None:
        return self.daemon.service("accounts") if self.daemon.has_service("accounts") else None

    def _sources_file(self) -> Path:
        return self.daemon.paths.home / "usage-limit-sources.json"

    def _load_sources(self) -> dict[tuple[str, str], str]:
        """Which readings came from usage polling (the rest are an agent's own report). A small
        file beside pepo.db: no secret, only "<provider>:<account id>" -> "usage-api"."""
        try:
            raw = json.loads(self._sources_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        out = {}
        for key, value in raw.items() if isinstance(raw, dict) else []:
            provider, _sep, account = str(key).partition(":")
            if value in ("usage-api", "live-session"):
                out[(provider, account)] = value
        return out

    def _set_source(self, provider: str, key: str, source: str) -> None:
        if self._sources.get((provider, key)) == source:
            return
        self._sources[(provider, key)] = source
        path = self._sources_file()
        with contextlib.suppress(OSError):
            tmp = path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({f"{p}:{k}": v for (p, k), v in sorted(self._sources.items())}),
                encoding="utf-8",
            )
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)

    def _save_polled(
        self,
        provider: str,
        account_id: str | None,
        windows: list[dict[str, Any]],
        plan: str | None,
        at: int,
    ) -> None:
        """A reading the provider gave when asked. With no windows only the plan name is kept."""
        if windows:
            self._save_limits(provider, account_id, windows, plan, at, source="usage-api")
        elif plan:
            self.conn.execute(
                "UPDATE usage_limits SET plan=? WHERE provider=? AND account_key=?",
                (plan, provider, account_id or ""),
            )

    def _save_limits(
        self,
        provider: str,
        account_id: str | None,
        windows: list[dict[str, Any]],
        plan: str | None,
        at: int,
        source: str = "live-session",
    ) -> bool:
        if not windows:
            return False
        key = account_id or ""
        row = self.conn.execute(
            "SELECT updated_at FROM usage_limits WHERE provider=? AND account_key=?",
            (provider, key),
        ).fetchone()
        if row and row["updated_at"] >= at:
            return False
        self.conn.execute(
            "INSERT INTO usage_limits(provider, account_key, plan, windows, updated_at)"
            " VALUES (?,?,?,?,?) ON CONFLICT(provider, account_key) DO UPDATE SET"
            " plan=COALESCE(excluded.plan, plan), windows=excluded.windows,"
            " updated_at=excluded.updated_at",
            (provider, key, plan, json.dumps(windows), at),
        )
        self._set_source(provider, key, source)
        self.publish_limits(provider)
        for callback in list(self.on_limits):
            try:
                callback(provider, account_id)
            except Exception:
                log.exception("a limits listener failed")
        return True

    def publish_limits(self, provider: str | None = None) -> None:
        self.daemon.publish(
            "usage.updated",
            c.UsageUpdatedEvent(kind="limits", provider=provider, limits=self.limits_now().limits),
        )

    def on_accounts_changed(self, topic: str, data: dict[str, Any]) -> None:
        """Another account is selected (or one is gone): which reading is the active one changed."""
        self.publish_limits(data.get("provider"))

    def report_limits(self, p: c.LimitsReportParams) -> None:
        """Claude's status line payload, sent by the status line command pepo installs for the
        agents it launches (usage.statusline). The folder says which account it was."""
        windows = claude_windows(p.payload)
        accounts = self._accounts()
        account_id = accounts.account_of_home("claude", p.config_dir) if accounts else None
        self._save_limits("claude", account_id, windows, None, now_ms())

    def _codex_limits_from(self, results: list[scanner.FileResult]) -> None:
        newest: dict[str, Any] | None = None
        for res in results:
            limits = res.state.get("limits")
            if isinstance(limits, dict) and (newest is None or limits["at"] > newest["at"]):
                newest = limits
        if newest:
            self._save_codex_limits(newest)

    def _save_codex_limits(self, found: dict[str, Any]) -> None:
        at = int(found["at"])
        windows, plan = codex_windows(found["rate_limits"], at)
        accounts = self._accounts()
        account_id = None
        if accounts:
            # history is shared between accounts, so the record cannot say whose it is: it is the
            # selected account's when it was written after that account was selected
            account_id, selected_at = accounts.selection("codex")
            if at < selected_at:
                return
        self._save_limits("codex", account_id, windows, plan, at)

    def probe_codex_limits(self) -> None:
        """The newest Codex session record's plan usage, read from the end of the newest files
        (no full scan, so it works with usage tracking off)."""
        newest: list[tuple[int, str]] = []
        for path in scanner.codex_files(self.homes("codex")):
            with contextlib.suppress(OSError):
                newest.append((os.stat(path).st_mtime_ns, path))
        best: dict[str, Any] | None = None
        for _mtime, path in sorted(newest, reverse=True)[:3]:
            found = tail_codex_limits(path)
            if found and (best is None or found["at"] > best["at"]):
                best = found
        if best:
            self._save_codex_limits(best)

    async def poll_limits(
        self, provider: str | None = None, force: bool = True
    ) -> c.RateLimitsState:
        """Ask the providers now (the Refresh button, `pepo usage limits --refresh`)."""
        await self.poller.poll(provider, force=force)
        self.publish_limits(provider if provider not in (None, "all") else None)
        return self.limits_now()

    async def limits(self) -> c.RateLimitsState:
        if now_ms() - self._limits_probed_at > LIMITS_PROBE_MS:
            self._limits_probed_at = now_ms()
            try:
                await asyncio.to_thread(self.probe_codex_limits)
            except Exception:
                log.exception("codex limits probe failed")
        return self.limits_now()

    def limits_now(self) -> c.RateLimitsState:
        accounts = self._accounts()
        out: list[c.ProviderLimits] = []
        now = now_ms()
        seen: set[tuple[str, str]] = set()
        for r in self.conn.execute("SELECT * FROM usage_limits ORDER BY provider, account_key"):
            account_id = r["account_key"] or None
            seen.add((r["provider"], r["account_key"]))
            attempt = self.poller.status(r["provider"], account_id)
            label, active = None, True
            if accounts:
                selected, _at = accounts.selection(r["provider"])
                active = selected == account_id
                label = accounts.label(r["provider"], account_id)
                if account_id and label is None:
                    continue  # a removed account
            windows = []
            for w in json.loads(r["windows"]):
                if w.get("resets_at") and w["resets_at"] <= now:
                    w = {**w, "used_percent": 0.0, "resets_at": None}  # the window started anew
                windows.append(c.RateLimitWindow(**w))
            out.append(
                c.ProviderLimits(
                    provider=r["provider"],
                    account_id=account_id,
                    account_label=label,
                    plan=r["plan"],
                    windows=windows,
                    updated_at=r["updated_at"],
                    active=active,
                    source=self._sources.get((r["provider"], r["account_key"]), "live-session"),  # type: ignore[arg-type]
                    error=attempt.error if attempt and attempt.kind != "ok" else None,
                    checked_at=attempt.at if attempt else None,
                )
            )
        # an account that was asked and gave no reading: say why (signed out, rate limited)
        for (provider, key), attempt in sorted(self.poller.attempts.items()):
            if (provider, key) in seen or not attempt.error or attempt.kind == "no-login":
                continue
            account_id = key or None
            label, active = None, True
            if accounts and provider in ("claude", "codex"):
                selected, _at = accounts.selection(provider)
                active = selected == account_id
                label = accounts.label(provider, account_id)
                if account_id and label is None:
                    continue
            out.append(
                c.ProviderLimits(
                    provider=provider,
                    account_id=account_id,
                    account_label=label,
                    active=active,
                    source="usage-api",
                    error=attempt.error,
                    checked_at=attempt.at,
                )
            )
        return c.RateLimitsState(limits=out)

    def shutdown(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
        self.poller.stop()
        self.close_out()


def tail_codex_limits(path: str, tail_bytes: int = 256 * 1024) -> dict[str, Any] | None:
    """The last token_count line with rate_limits in the end of a rollout file."""
    from .records import parse_time

    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - tail_bytes))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if '"rate_limits"' not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        payload = rec.get("payload") if isinstance(rec, dict) else None
        if not isinstance(payload, dict) or payload.get("type") != "token_count":
            continue
        at = parse_time(rec.get("timestamp"))
        if isinstance(payload.get("rate_limits"), dict) and at:
            return {"at": at, "rate_limits": payload["rate_limits"]}
    return None
