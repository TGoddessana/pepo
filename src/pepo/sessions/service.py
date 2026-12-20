"""service('sessions'): keeps the session list current, answers list / search / show, and takes a
past session up again in a pepo worktree.

Decisions (docs/11 section 3), orca's unless said:
- The list is always there; searching inside sessions is a switch that is off until the person
  turns it on (orca DEFAULT_AI_VAULT_SEARCH_SETTINGS: enabled false, historyDays null;
  tmp/orca/src/shared/ai-vault/search/ai-vault-search-settings.ts:18-21).
- "Clear search data" turns search off and removes the searchable copy; the agents' own sessions
  are never touched (SessionSearchAdvancedSection.tsx:15-23).
- One row per session in the results, with its best matching message (orca: one hit per
  session, session-search-hit-ranking.ts).
- Resume starts the agent's own resume command in the folder the session ran in, because that is
  where the agent looks for it. With Claude in a pepo worktree's own folder it is a normal pepo
  agent (hooks, status); any other case runs the command in a terminal of that worktree.
- Round 2: every agent orca's Session History reads (pepo.sessions.sources), delete as orca
  does it (pepo.sessions.delete: to the Trash, or the agent's own delete command), and Claude
  subagent transcripts listed under their parent (pepo.sessions.subagents).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import shlex
import sqlite3
from pathlib import Path
from typing import Any

from pepo.contracts import p5_data as c
from pepo.contracts import r2_data as r2
from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import DaemonContext
from pepo.settings import read_settings

from . import delete, index, sources, subagents, transcripts

log = logging.getLogger("pepo.sessions")

STALE_AFTER_MS = 30_000
SORT = {
    "updated": "COALESCE(updated_at, modified_at)",
    "created": "COALESCE(created_at, modified_at)",
}


class Place:
    """Where a folder sits in pepo: its worktree and project, by the longest matching path."""

    def __init__(self, conn: sqlite3.Connection):
        self.worktrees: list[tuple[str, str, str]] = []  # path, worktree id, project id
        self.projects: dict[str, tuple[str, str]] = {}  # project id -> (label, path)
        for r in conn.execute(
            "SELECT id, path, COALESCE(display_name, name) AS label FROM projects"
        ):
            self.projects[r["id"]] = (r["label"], r["path"])
        for r in conn.execute(
            "SELECT id, path, project_id FROM worktrees WHERE archived_at IS NULL"
        ):
            self.worktrees.append((r["path"].rstrip("/"), r["id"], r["project_id"]))
        self.worktrees.sort(key=lambda w: -len(w[0]))

    def of(self, cwd: str | None) -> tuple[str | None, str | None, str | None]:
        """(worktree id, project id, project label) for a folder."""
        if not cwd:
            return None, None, None
        for path, wid, pid in self.worktrees:
            if cwd == path or cwd.startswith(path + "/"):
                return wid, pid, self.projects.get(pid, (None, ""))[0]
        for pid, (label, path) in self.projects.items():
            root = path.rstrip("/")
            if cwd == root or cwd.startswith(root + "/"):
                return None, pid, label
        return None, None, None

    def roots(self, *, worktree_id: str | None = None, project_id: str | None = None) -> list[str]:
        if worktree_id:
            return [p for p, wid, _pid in self.worktrees if wid == worktree_id]
        out = [p for p, _wid, pid in self.worktrees if pid == project_id]
        if project_id in self.projects:
            out.append(self.projects[project_id][1].rstrip("/"))
        return sorted(set(out))


def _under(cwd: str | None, roots: list[str]) -> bool:
    return bool(cwd) and any(cwd == r or cwd.startswith(r + "/") for r in roots)  # type: ignore[union-attr]


class SessionService:
    def __init__(self, daemon: DaemonContext):
        self.daemon = daemon
        self.db_path: Path = daemon.paths.sessions_db
        self.conn = index.connect(self.db_path)
        self._lock = asyncio.Lock()
        self._scanning = False
        self._task: asyncio.Task[Any] | None = None
        self._last_error: str | None = None
        self._last_scan = 0

    # ------------------------------------------------------------------ status and scanning

    def ctx(self) -> sources.Ctx:
        ctx = sources.Ctx.of(self.daemon.paths)
        owned = self._cursor_acp_sessions(ctx)
        return dataclasses.replace(ctx, cursor_acp_sessions=owned) if owned else ctx

    def _cursor_acp_sessions(self, ctx: sources.Ctx) -> tuple[tuple[Path, str], ...]:
        """The Cursor ACP sessions pepo's own chats own: orca lists only those in history, by
        path (cursorAcpDiscoveries, session-scanner-cursor-acp-sessions.ts:38-74)."""
        try:
            rows = self.daemon.store.conn.execute(
                "SELECT provider_session_id, env FROM chat_sessions"
                " WHERE agent='cursor' AND provider_session_id IS NOT NULL"
            ).fetchall()
        except sqlite3.Error:
            return ()
        out: list[tuple[Path, str]] = []
        for row in rows:
            try:
                env = json.loads(row["env"] or "{}")
            except ValueError:
                env = {}
            folder = sources.cursor_config_dir(ctx, env if isinstance(env, dict) else None)
            out.append((folder, str(row["provider_session_id"])))
        return tuple(out)

    def _scan(self, search: bool, history_days: int | None) -> None:
        """Worker thread: find every agent's sessions, then bring the list up to date."""
        found = sources.discover(self.ctx())
        index.scan(self.db_path, found, search=search, history_days=history_days)

    def status(self) -> c.SessionIndexStatus:
        settings = read_settings(self.daemon.paths)
        return c.SessionIndexStatus(
            enabled=settings.session_search_enabled,
            history_days=settings.session_search_history_days,
            scanning=self._scanning,
            last_error=self._last_error,
            **index.stats(self.conn, self.db_path),
        )

    async def scan(self) -> c.SessionIndexStatus:
        async with self._lock:
            settings = read_settings(self.daemon.paths)
            self._scanning = True
            try:
                await asyncio.to_thread(
                    self._scan,
                    settings.session_search_enabled,
                    settings.session_search_history_days,
                )
                self._last_error = None
            except Exception as e:
                log.exception("session scan failed")
                self._last_error = f"{type(e).__name__}: {e}"[:300]
            finally:
                self._scanning = False
                self._last_scan = now_ms()
        status = self.status()
        self.daemon.publish("sessions.index", c.SessionIndexEvent(status=status))
        return status

    def scan_if_stale(self) -> None:
        if self._task and not self._task.done():
            return
        if now_ms() - self._last_scan > STALE_AFTER_MS:
            self._task = asyncio.get_running_loop().create_task(self.scan())

    async def set_search(self, p: c.SessionSearchSetParams) -> c.SessionIndexStatus:
        from pepo.contracts import rpc
        from pepo.settings import update_settings

        changes: dict[str, Any] = {}
        reset: list[str] = []
        if p.enabled is not None:
            changes["session_search_enabled"] = p.enabled
        if p.all_history:
            reset.append("session_search_history_days")
        elif p.history_days is not None:
            changes["session_search_history_days"] = p.history_days
        try:
            update_settings(self.daemon.paths, changes, reset=reset)
        except (OSError, ValueError) as e:
            raise RpcError(ErrorCode.BAD_STATE, f"settings.json was not changed: {e}") from None
        settings = read_settings(self.daemon.paths)
        self.daemon.publish(
            "settings.changed",
            rpc.SettingsChangedEvent(settings=settings, changed=sorted({*changes, *reset})),
        )
        return await self.scan()

    async def clear_index(self) -> c.SessionIndexStatus:
        """orca's "Clear search data": search off, the searchable copy gone."""
        await self.set_search_off()
        async with self._lock:
            await asyncio.to_thread(self._clear)
        status = self.status()
        self.daemon.publish("sessions.index", c.SessionIndexEvent(status=status))
        return status

    async def set_search_off(self) -> None:
        from pepo.contracts import rpc
        from pepo.settings import update_settings

        try:
            update_settings(self.daemon.paths, {"session_search_enabled": False})
        except (OSError, ValueError) as e:
            raise RpcError(ErrorCode.BAD_STATE, f"settings.json was not changed: {e}") from None
        self.daemon.publish(
            "settings.changed",
            rpc.SettingsChangedEvent(
                settings=read_settings(self.daemon.paths), changed=["session_search_enabled"]
            ),
        )

    def _clear(self) -> None:
        conn = index.connect(self.db_path)
        try:
            index.clear_index(conn)
        finally:
            conn.close()

    # ------------------------------------------------------------------ rows

    def _row(self, r: sqlite3.Row, place: Place) -> c.SessionRow:
        wid, pid, label = place.of(r["cwd"])
        if label is None and r["cwd"]:
            label = os.path.basename(r["cwd"].rstrip("/")) or r["cwd"]
        command = self._command(r["agent"])
        return c.SessionRow(
            id=r["id"],
            agent=r["agent"],
            session_id=r["session_id"],
            title=r["title"] or "(no prompt yet)",
            title_kind=r["title_kind"],
            cwd=r["cwd"],
            branch=r["branch"],
            model=r["model"],
            file_path=r["path"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
            modified_at=r["modified_at"],
            message_count=r["message_count"],
            total_tokens=r["total_tokens"],
            resume_command=shlex.join(
                transcripts.resume_argv(r["agent"], r["session_id"], command, r["path"])
            )
            if sources.can_resume(r["agent"], r["path"])
            else "",
            worktree_id=wid,
            project_id=pid,
            project_label=label,
            can_delete=r["agent"] in delete.DELETABLE,
            can_resume=sources.can_resume(r["agent"], r["path"]),
        )

    @staticmethod
    def _counted(rows: list[c.SessionRow]) -> list[c.SessionRow]:
        """The rows about to be shown, each Claude session with how many subagent transcripts it
        has: one folder listing per shown row, never per session of the whole list."""
        for row in rows:
            if row.agent == "claude":
                row.subagents = subagents.count(row.file_path)
        return rows

    def _command(self, agent: str) -> str | None:
        """The person's Command override for the agent (Settings > Agents); None for the agent's
        own resume command (pepo.sessions.sources.BASE_COMMAND)."""
        override = read_settings(self.daemon.paths).agent_cmd_overrides.get(agent)
        return (override or "").strip() or None

    def _filtered(
        self,
        rows: list[sqlite3.Row],
        place: Place,
        *,
        scope: str,
        worktree_id: str | None,
        project_id: str | None,
        agent: str | None,
        q: index.Query | None,
        match_text: bool,
    ) -> list[c.SessionRow]:
        roots: list[str] | None = None
        if scope == "workspace":
            roots = place.roots(worktree_id=worktree_id) if worktree_id else []
        elif scope == "project":
            roots = place.roots(project_id=project_id) if project_id else []
        out = []
        for r in rows:
            if agent and r["agent"] != agent:
                continue
            if roots is not None and not _under(r["cwd"], roots):
                continue
            row = self._row(r, place)
            if q is not None:
                label = (row.project_label or "").lower()
                cwd = (row.cwd or "").lower()
                if any(term.lower() not in label for term in q.repo):
                    continue
                if any(term.lower() not in cwd for term in q.path):
                    continue
                if match_text:
                    hay = " ".join((row.title, row.cwd or "", row.branch or "", label)).lower()
                    if any(text.lower() not in hay for text, _quoted in q.terms):
                        continue
            out.append(row)
        return out

    def list(self, p: c.SessionListParams) -> c.SessionList:
        place = Place(self.daemon.store.conn)
        rows = self.conn.execute(f"SELECT * FROM sessions ORDER BY {SORT[p.sort]} DESC").fetchall()
        q = index.split_query(p.query) if p.query else None
        found = self._filtered(
            rows,
            place,
            scope=p.scope,
            worktree_id=p.worktree_id,
            project_id=p.project_id,
            agent=p.agent,
            q=q,
            match_text=True,
        )
        if p.agent:
            everyone = self._filtered(
                rows,
                place,
                scope=p.scope,
                worktree_id=p.worktree_id,
                project_id=p.project_id,
                agent=None,
                q=None,
                match_text=False,
            )
        else:
            everyone = found
        present = {s.agent for s in everyone}
        return c.SessionList(
            sessions=self._counted(found[p.offset : p.offset + p.limit]),
            total=len(found),
            status=self.status(),
            agents=[a for a in c.SESSION_AGENTS if a in present],
        )

    def search(self, p: c.SessionSearchParams) -> c.SessionSearchResult:
        status = self.status()
        q = index.split_query(p.query)
        place = Place(self.daemon.store.conn)
        by_num = {r["num"]: r for r in self.conn.execute("SELECT * FROM sessions")}
        kw: dict[str, Any] = {
            "scope": p.scope,
            "worktree_id": p.worktree_id,
            "project_id": p.project_id,
            "agent": p.agent,
            "q": q,
        }
        hits: list[c.SessionHit] = []
        if not q.has_text:
            # only repo: / path: : the sessions they name, newest first
            if q.repo or q.path:
                rows = sorted(by_num.values(), key=lambda r: -(r["updated_at"] or r["modified_at"]))
                hits = [
                    c.SessionHit(session=s, matches=0)
                    for s in self._filtered(rows, place, match_text=False, **kw)
                ]
        elif status.enabled:
            best: dict[int, dict[str, Any]] = {}
            counts: dict[int, int] = {}
            for m in index.search_rows(self.conn, q):
                counts[m["num"]] = counts.get(m["num"], 0) + 1
                best.setdefault(m["num"], m)
            rows = [by_num[n] for n in best if n in by_num]
            kept = {s.id: s for s in self._filtered(rows, place, match_text=False, **kw)}
            for num, m in best.items():
                row = by_num.get(num)
                if row is None or row["id"] not in kept:
                    continue
                hits.append(
                    c.SessionHit(
                        session=kept[row["id"]],
                        snippet=m["snippet"],
                        role=m["role"],
                        message_index=m["idx"],
                        timestamp=m["at"],
                        matches=counts[num],
                    )
                )
            if p.sort == "newest":
                hits.sort(key=lambda h: -(h.session.updated_at or h.session.modified_at))
        page = hits[p.offset : p.offset + p.limit]
        self._counted([h.session for h in page])
        return c.SessionSearchResult(hits=page, total=len(hits), status=status)

    def _get(self, session_id: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM sessions WHERE id=? OR session_id=? ORDER BY id=? DESC LIMIT 1",
            (session_id, session_id, session_id),
        ).fetchone()
        if row is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"session not found: {session_id}")
        return row

    async def show(self, p: c.SessionShowParams) -> c.SessionTranscript:
        row = self._get(p.id)
        agent, path = row["agent"], row["path"]
        if p.subagent is not None:
            path = self._subagent_path(row, p.subagent)
            agent = "claude"
        try:
            t = await asyncio.to_thread(transcripts.parse, agent, path, tools=p.tools)
        except (OSError, ValueError):
            raise RpcError(
                ErrorCode.NOT_FOUND,
                "This session's file is gone. It leaves the list at the next scan.",
            ) from None
        except Exception as e:  # values of a kind the agent's parser did not foresee
            log.warning("a %s session could not be read (%s)", agent, type(e).__name__)
            raise RpcError(ErrorCode.BAD_STATE, "pepo cannot read this session's file.") from None
        messages = [
            c.SessionMessage(index=i, role=m.role, text=m.text, timestamp=m.at)  # type: ignore[arg-type]
            for i, m in enumerate(t.messages)
        ]
        return c.SessionTranscript(
            session=self._counted([self._row(row, Place(self.daemon.store.conn))])[0],
            messages=messages[p.offset : p.offset + p.limit],
            total=len(messages),
        )

    # ------------------------------------------------------------------ subagents, delete

    def _subagent_path(self, row: sqlite3.Row, agent_id: str) -> str:
        """A subagent transcript of this session by its id: only a name the folder really holds,
        so the id can never walk out of it."""
        if row["agent"] != "claude":
            raise RpcError(ErrorCode.NOT_FOUND, "only Claude sessions have subagent transcripts")
        name = f"{subagents.PREFIX}{agent_id}.jsonl"
        if name not in subagents.names(row["path"]):
            raise RpcError(ErrorCode.NOT_FOUND, f"subagent not found: {agent_id}")
        return os.path.join(subagents.folder_of(row["path"]), name)

    async def subagents(self, p: r2.SessionSubagentsParams) -> r2.SessionSubagents:
        row = self._get(p.id)
        found = (
            await asyncio.to_thread(subagents.list_subagents, row["path"])
            if row["agent"] == "claude"
            else []
        )
        return r2.SessionSubagents(
            parent=self._counted([self._row(row, Place(self.daemon.store.conn))])[0],
            subagents=[
                r2.SessionSubagent(
                    agent_id=s.agent_id,
                    title=s.transcript.title or "(no prompt yet)",
                    agent_type=s.agent_type,
                    status=s.status,  # type: ignore[arg-type]
                    file_path=s.path,
                    model=s.transcript.model,
                    message_count=s.transcript.message_count,
                    total_tokens=s.transcript.total_tokens,
                    created_at=s.transcript.created_at,
                    updated_at=s.transcript.updated_at,
                    modified_at=s.modified_at,
                )
                for s in found
            ],
        )

    def _in_use(self, agent: str, session_id: str) -> bool:
        """An agent pepo runs is working in this conversation."""
        try:
            return (
                self.daemon.store.conn.execute(
                    "SELECT 1 FROM agent_sessions WHERE provider_session_id=? AND ended_at IS NULL"
                    " LIMIT 1",
                    (session_id,),
                ).fetchone()
                is not None
            )
        except sqlite3.Error:
            return False

    async def delete(self, p: r2.SessionDeleteParams) -> r2.SessionDeleted:
        """orca's delete (pepo.sessions.delete): files to the Trash, or the agent's own delete
        command for Codex and OpenCode 2. The row leaves the list at once."""
        row = self._get(p.id)
        agent, path, sid = row["agent"], row["path"], row["session_id"]
        if agent not in delete.DELETABLE:
            out = delete._rejected("unsupported-agent")
        elif self._in_use(agent, sid):
            out = delete._rejected("session-in-use")
        elif agent in delete.CLI_AGENTS:
            base = self._command(agent) or ("codex" if agent == "codex" else "opencode")
            out = await delete.delete_with_cli(self.ctx(), agent, path, sid, base)
        else:
            out = await asyncio.to_thread(delete.delete_files, self.ctx(), agent, path, sid)
        if out.outcome == "deleted":
            async with self._lock:
                with contextlib.suppress(sqlite3.Error):
                    index._drop_messages(self.conn, row["num"])
                    self.conn.execute("DELETE FROM sessions WHERE num=?", (row["num"],))
            self.daemon.publish("sessions.index", c.SessionIndexEvent(status=self.status()))
        return r2.SessionDeleted(
            outcome=out.outcome,  # type: ignore[arg-type]
            reason=out.reason,
            message=out.message,
            removed=list(out.removed),
            trashed=out.trashed,
        )

    # ------------------------------------------------------------------ resume

    async def resume(self, p: c.SessionResumeParams) -> c.SessionResumed:
        row = self._get(p.id)
        place = Place(self.daemon.store.conn)
        cwd: str | None = row["cwd"]
        agent: str = row["agent"]
        if not sources.can_resume(agent, row["path"]):
            raise RpcError(
                ErrorCode.BAD_STATE, "This session can only be opened from the chat that owns it."
            )
        argv = transcripts.resume_argv(agent, row["session_id"], self._command(agent), row["path"])
        command = shlex.join(argv)
        wid = p.worktree_id or place.of(cwd)[0]
        if wid is None:
            raise RpcError(
                ErrorCode.NOT_FOUND,
                "This session ran in a folder that is not a pepo workspace"
                + (f" ({cwd})" if cwd else "")
                + f". Add the folder as a project, or run it there yourself: {command}",
                {"command": command, "cwd": cwd},
            )
        roots = place.roots(worktree_id=wid)
        if not roots:
            raise RpcError(ErrorCode.NOT_FOUND, f"worktree not found: {wid}")
        root = roots[0]
        if not self.daemon.has_service("agents") or not self.daemon.has_service("pty"):
            raise RpcError(ErrorCode.UNAVAILABLE, "agents and terminals are not running")
        from pepo.accounts.service import account_env

        # An agent finds a session by the folder it ran in: at the worktree's own folder it
        # starts as a pepo agent (status hooks, the selected account), for every agent the
        # catalog can resume (docs/10 section 3). A subfolder runs the agent's own resume
        # command in a terminal there.
        from pepo.agents.catalog import can_resume, resume_target

        # only where the catalog's resume words are enough for this session: one that needs a
        # pinned home or a profile flag (OMP, Hermes) runs its exact command instead. What is
        # resumed is the catalog's choice too: the id, or the session file for Pi and Prime
        # Agent (agent-resume-argv.ts:46-53)
        pin = sources.resume_env(agent, row["path"])
        target = resume_target(agent, row["session_id"], row["path"])
        native = can_resume(agent) and not pin and agent not in ("omp", "hermes") and target
        if native and cwd is not None and cwd.rstrip("/") == root:
            session = await self.daemon.service("agents").launch(
                worktree_id=wid, agent=agent, prompt=None, resume=target
            )
            return c.SessionResumed(
                worktree_id=wid,
                agent_session_id=session.id,
                terminal_id=session.terminal_id,
                command=command,
            )
        folder = cwd if cwd and _under(cwd, [root]) and os.path.isdir(cwd) else root
        terminal = await self.daemon.service("pty").create(
            argv=argv,
            cwd=folder,
            env={**(account_env(self.daemon, agent, None) or {}), **pin},
            cols=120,
            rows=36,
            title=f"{c.SESSION_AGENT_LABELS.get(agent, agent)}: {row['title'][:40]}",
            worktree_id=wid,
            kind="shell",
        )
        return c.SessionResumed(worktree_id=wid, terminal_id=terminal.id, command=command)

    def shutdown(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
        self.conn.close()
