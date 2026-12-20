"""service('agents'): terminal agents launched on daemon PTYs, with hooks feeding their status.

Status rules come from pepo.contracts.status (ported from orca). Per hook event:
  state  = claude_hook_state(event)                (None: the event says nothing about state)
  phase  = next_agent_phase(previous, hook_state_phase(state, ended_on_purpose))
  news   = hook_row_transition(previous, phase, failed=StopFailure, session_boundary=Session*)
  list   = agent_list_status(...)  with PermissionRequest(AskUserQuestion) shown as a question
The previous phase is derived from the stored (state, list_status) pair, so nothing extra is
stored. SessionStart settles the row to idle without news (also after a blocked trust prompt).
Interrupt (Esc or a permission "No") is done + interrupted with no notification.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import sqlite3
import uuid
from typing import Any

from pepo.accounts.service import account_env
from pepo.contracts import paths as P
from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.launchenv import merge_env
from pepo.contracts.models import AgentSession, NeedsYouEntry
from pepo.contracts.rpc import AgentStatusEvent, ErrorCode, HookIngestParams, RpcError
from pepo.contracts.runtime import DaemonContext
from pepo.contracts.status import (
    AGENT_DONE_QUIET_MS,
    AgentListStatus,
    AgentPhase,
    AgentState,
    AgentTransition,
    agent_list_status,
    agent_list_status_needs_you,
    claude_hook_ended_on_purpose,
    claude_hook_failed,
    claude_hook_state,
    hook_row_transition,
    hook_state_phase,
    next_agent_phase,
    permission_request_kind,
)
from pepo.orchestration import text as orch_text
from pepo.pty.rpc import worktree_path
from pepo.settings import read_settings, setting_enabled
from pepo.usage.statusline import with_usage_statusline

from . import hook_events, verdict
from .blocked import REASON_TEXT, blocked_reason
from .catalog import (
    CATALOG,
    build_argv,
    can_resume,
    get_spec,
    permission_env,
    prompt_words,
    resolve_base_argv,
)
from .claude_trust import pretrust_worktree
from .hook_inject import codex_hook_args
from .hook_specs import HOOK_SPECS
from .hooks import TOOL_EVENTS, claude_settings
from .launch_env import launch_env, launch_removed
from .launch_policy import MODE_OF_CHOICE, plan_launch
from .startup_prompt import type_prompt

log = logging.getLogger("pepo.agents")

ATTENTION_SOURCE = "agents"
BLOCKED_AFTER_S = 8.0
BLOCKED_RECHECK_S = 2.0
BLOCKED_GIVE_UP_S = 300.0
HOOK_EVENTS_KEEP_MS = 7 * 24 * 3600 * 1000
HOOK_SPOOL_DIR = "hook-spool"  # under PepoPaths.run_dir; written by pepo.cli.hook
PREVIEW_CHARS = 200
SESSION_BOUNDARY = frozenset({"SessionStart", "SessionEnd"})

# chat.event kinds that move a chat-mode agent's row
CHAT_SYNC_KINDS = frozenset(
    {"status", "assistant_text", "tool_use", "permission_request", "question", "turn_finished"}
)
# ChatTurnStatus -> (state, list status, phase); "waiting" becomes "permission" when the open
# request is a permission card (a question card stays "waiting", as with hooks)
CHAT_AGENT_STATUS: dict[str, tuple[AgentState, AgentListStatus, AgentPhase]] = {
    "working": (AgentState.WORKING, AgentListStatus.WORKING, AgentPhase.WORKING),
    "waiting": (AgentState.WAITING, AgentListStatus.WAITING, AgentPhase.NEEDS_YOU),
    "blocked": (AgentState.BLOCKED, AgentListStatus.BLOCKED, AgentPhase.NEEDS_YOU),
    "done": (AgentState.DONE, AgentListStatus.DONE, AgentPhase.DONE),
    "failed": (AgentState.DONE, AgentListStatus.FAILED, AgentPhase.DONE),
    "interrupted": (AgentState.DONE, AgentListStatus.INTERRUPTED, AgentPhase.REST),
    "idle": (AgentState.DONE, AgentListStatus.IDLE, AgentPhase.REST),
}


def _preview(text: Any) -> str | None:
    if not isinstance(text, str):
        return None
    for line in text.strip().splitlines():
        if line.strip():
            return line.strip()[:PREVIEW_CHARS]
    return None


def prompt_preview(prompt: Any) -> str | None:
    """A prompt as the agent's short line. A worker preamble is shown by its TASK block's first
    line, never by its boilerplate (the task's title, when it has one, wins in
    AgentManager.prompt_label). orca does the same for a worker's row:
    tmp/orca/src/shared/agent-status/presentation/agent-row-primary-text.ts:54-69."""
    if orch_text.is_dispatch_prompt(prompt):
        return _preview(orch_text.dispatch_task_preview(prompt)) or "worker"
    return _preview(prompt)


def event_preview(name: str, ev: dict[str, Any]) -> str | None:
    """The short line the sidebar shows under the agent."""
    tool = ev.get("tool_name")
    inp = ev.get("tool_input") if isinstance(ev.get("tool_input"), dict) else {}
    match name:
        case "UserPromptSubmit":
            return prompt_preview(ev.get("prompt"))
        case "PreToolUse" | "PermissionRequest" if tool == "AskUserQuestion":
            qs = inp.get("questions") or []
            q = qs[0].get("question") if qs and isinstance(qs[0], dict) else None
            return _preview(q) or "asks a question"
        case "PermissionRequest":
            detail = inp.get("command") or inp.get("file_path") or inp.get("url") or ""
            return _preview(f"{tool}: {detail}" if detail else str(tool))
        case "Stop":
            return _preview(ev.get("last_assistant_message"))
        case "StopFailure":
            return _preview(ev.get("error") or ev.get("message")) or "turn failed"
        case "Notification":
            return _preview(ev.get("message"))
        case "Interrupt":
            return "permission denied" if ev.get("reason") == "permission_denied" else "stopped"
    return None


def previous_phase(state: str | None, list_status: str) -> AgentPhase:
    if state in (AgentState.WAITING, AgentState.BLOCKED):
        return AgentPhase.NEEDS_YOU
    if state == AgentState.WORKING:
        return AgentPhase.WORKING
    if state == AgentState.DONE and list_status in (AgentListStatus.DONE, AgentListStatus.FAILED):
        return AgentPhase.DONE
    return AgentPhase.REST


class AgentManager:
    def __init__(self, daemon: DaemonContext):
        self.daemon = daemon
        self.blocked_after_s = BLOCKED_AFTER_S
        self.blocked_recheck_s = BLOCKED_RECHECK_S
        self.done_quiet_ms = AGENT_DONE_QUIET_MS
        self.hook_command: str | None = None  # default: hooks.hook_command()
        self._started: set[str] = set()  # sessions that sent SessionStart
        self._stopping: set[str] = set()
        self._blocked_timers: dict[str, asyncio.TimerHandle] = {}
        self._done_timers: dict[str, asyncio.TimerHandle] = {}
        self._attention_ok = False
        self._ingested = 0
        self._closed = False  # after shutdown the chat.event listener does nothing
        self._typing: set[asyncio.Task[Any]] = set()  # first prompts being typed in
        # v2.14: what an agent's earlier hook events left behind, per session
        # (pepo.agents.hook_events_r2: which sessions are its helpers, whether its turn ended)
        self._hook_memory: dict[str, dict[str, Any]] = {}
        self.last_said: dict[str, Any] | None = None  # the last event ingest() read, canonical

    # ------------------------------------------------------------------ store helpers

    @property
    def conn(self) -> sqlite3.Connection:
        return self.daemon.store.conn

    def _row(self, sid: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM agent_sessions WHERE id=?", (sid,)).fetchone()

    def get(self, sid: str) -> AgentSession:
        row = self._row(sid)
        if row is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"agent session not found: {sid}")
        return AgentSession.model_validate(dict(row))

    def list(
        self, worktree_id: str | None = None, include_ended: bool = False
    ) -> list[AgentSession]:
        q = "SELECT * FROM agent_sessions WHERE 1=1"
        args: list[Any] = []
        if worktree_id:
            q += " AND worktree_id=?"
            args.append(worktree_id)
        if not include_ended:
            q += " AND ended_at IS NULL"
        q += " ORDER BY created_at"
        return [AgentSession.model_validate(dict(r)) for r in self.conn.execute(q, args)]

    def _update(self, sid: str, fields: dict[str, Any]) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.daemon.store.tx() as c:
            c.execute(f"UPDATE agent_sessions SET {cols} WHERE id=?", (*fields.values(), sid))

    def _publish(self, sid: str, transition: AgentTransition | None = None) -> None:
        self.daemon.publish(
            "agent.status",
            AgentStatusEvent(
                agent=self.get(sid), transition=transition.value if transition else None
            ),
        )

    # ------------------------------------------------------------------ attention

    def attention(self) -> Any | None:
        """service('attention') with our source registered, or None when lane A's is absent.
        Registered lazily: 'attention' is set up after 'agents' in SETUP_ORDER."""
        if not self.daemon.has_service("attention"):
            return None
        svc = self.daemon.service("attention")
        if not self._attention_ok:
            svc.add_source(ATTENTION_SOURCE, self.needs_you)
            self._attention_ok = True
        return svc

    def _changed(self) -> None:
        att = self.attention()
        if att is not None:
            att.changed()

    def _record(self, kind: str, sid: str, title: str, body: str | None) -> None:
        att = self.attention()
        if att is not None:
            att.record(kind=kind, subject=f"agent:{sid}", title=title, body=body, notify=True)

    def _name(self, row: sqlite3.Row | AgentSession) -> str:
        agent = row["agent"] if isinstance(row, sqlite3.Row) else row.agent
        spec = CATALOG.get(agent)
        return spec.name if spec else agent

    def _source(self, worktree_id: str | None, agent: str) -> str | None:
        if not worktree_id or not self.daemon.has_service("workspace"):
            return agent
        try:
            wt = self.daemon.service("workspace").get_worktree(worktree_id)
        except Exception:
            wt = None
        return f"{wt.name} ({agent})" if wt is not None else agent

    def prompt_label(self, prompt: Any) -> str | None:
        """The short line for an agent's prompt. For a worker preamble: its task's title (from
        `worker-start --task-title`), else the TASK block's first line; never the preamble.
        orca: tmp/orca/src/shared/agent-status/presentation/agent-row-primary-text.ts:54-69
        (displayName / taskTitle, then the TASK-body preview)."""
        task_id = orch_text.dispatch_task_id(prompt)
        if task_id:
            try:
                row = self.conn.execute("SELECT title FROM tasks WHERE id=?", (task_id,)).fetchone()
            except sqlite3.Error:
                row = None
            title = _preview(row["title"]) if row is not None else None
            if title:
                return title
        return prompt_preview(prompt)

    def _needs_title(self, row: sqlite3.Row) -> str:
        name = self._name(row)
        match row["list_status"]:
            case AgentListStatus.PERMISSION:
                tool = row["last_tool"]
                return f"{name} needs permission" + (f" for {tool}" if tool else "")
            case AgentListStatus.BLOCKED:
                return f"{name} is blocked"
        return f"{name} has a question"

    def needs_you(self) -> list[NeedsYouEntry]:
        """Attention source: terminal agents waiting on their own prompt (open with attach).
        Chat-mode agents are left out: the "chat" source lists their open cards (with
        agent_session_id), which the TUI answers in place."""
        rows = self.conn.execute(
            "SELECT * FROM agent_sessions WHERE ended_at IS NULL AND chat_session_id IS NULL"
            " AND list_status IN ('waiting','blocked','permission') ORDER BY state_at, created_at"
        ).fetchall()
        out = []
        for r in rows:
            if not agent_list_status_needs_you(AgentListStatus(r["list_status"])):
                continue
            out.append(
                NeedsYouEntry(
                    key=f"agent:{r['id']}",
                    kind="agent",
                    ref=r["id"],
                    title=self._needs_title(r),
                    detail=r["last_text"],
                    source=self._source(r["worktree_id"], r["agent"]),
                    agent_session_id=r["id"],
                    at=r["state_at"] or r["created_at"],
                )
            )
        return out

    # ------------------------------------------------------------------ AgentService

    async def launch(
        self,
        *,
        worktree_id: str,
        agent: str,
        prompt: str | None,
        mode: str = "terminal",
        model: str | None = None,
        permission_mode: str | None = None,
        parent_session_id: str | None = None,
        extra_env: dict[str, str] | None = None,
        append_system_prompt: str | None = None,
        effort: str | None = None,
        resume: str | None = None,
        chat_owner: str | None = None,
        user_permission: bool = True,
    ) -> AgentSession:
        """user_permission: the person's Permissions choice (Settings > Agents) applies when no
        permission_mode is given. Workers pass False: they follow worker_permission (docs/08 s5)."""
        settings_now = read_settings(self.daemon.paths)
        plan = plan_launch(
            settings_now,
            get_spec(agent),
            permission_mode=permission_mode,
            user_permission=user_permission,
        )
        # v2.13 (docs/11): the selected AI provider account's folder for this agent
        # (a team's lead is Claude Code: it runs on the Claude account)
        extra_env = account_env(
            self.daemon, "claude" if agent == "claude-agent-teams" else agent, extra_env
        )
        if mode == "chat":
            if plan.choice:  # a chat has no flags: the choice is its permission mode
                permission_mode = MODE_OF_CHOICE[plan.choice]
            return await self._launch_chat(
                worktree_id=worktree_id,
                agent=agent,
                prompt=prompt,
                model=model,
                permission_mode=permission_mode,
                parent_session_id=parent_session_id,
                extra_env=extra_env,
                append_system_prompt=append_system_prompt,
                resume=resume,
                chat_owner=chat_owner,
                applied=plan.applied,
            )
        if not self.daemon.has_service("pty"):
            raise RpcError(ErrorCode.UNAVAILABLE, "pty service not running")
        spec = get_spec(agent)
        cwd = worktree_path(self.daemon, worktree_id)
        base = resolve_base_argv(spec, command=plan.command)
        if spec.teams and not any(
            w == "--teammate-mode" or w.startswith("--teammate-mode=") for w in (*base, *plan.args)
        ):
            # a Command override drops the catalog's launch words; the team needs this one (orca
            # addClaudeTeammateModeAuto, claude-agent-teams-tmux-compat.ts:181-193)
            base = [base[0], "--teammate-mode", "auto", *base[1:]]
        sid = new_id("agent_session")
        tid = new_id("terminal")
        token = secrets.token_urlsafe(24)
        if resume and not can_resume(spec.id):
            raise RpcError(ErrorCode.INVALID_PARAMS, f"{spec.name} cannot resume a conversation")
        psid = resume or (str(uuid.uuid4()) if spec.session_id_flag else None)
        settings = claude_settings(self.hook_command) if spec.hooks == "claude" else None
        # v2.12: what this start runs as. One place for every surface (pepo.agents.launch_env):
        # the person's per-agent environment, a permission choice that is an env var (Goose,
        # DSH), then whatever a registered applier adds (the selected account).
        env = dict(settings_now.agent_default_env.get(spec.id, {}))
        env.update(permission_env(spec.id, plan.choice))
        # v2.14: a caller's variables go on top, and its remove list joins the catalog's
        # (pepo.contracts.launchenv: what this start must not inherit from the daemon)
        env = launch_removed(spec.id, merge_env(env, extra_env))
        env = launch_env(spec.id, "terminal", env)
        hook_args: list[str] = []
        codex_spec = HOOK_SPECS.get("codex")
        if spec.id == "codex" and codex_spec is not None and codex_spec.mode == "per-run":
            # Codex takes its status hooks on the command line, trusted for this start alone
            hook_args = await codex_hook_args(base, cwd=cwd, env=env)
        plugin_spec = HOOK_SPECS.get(spec.id)
        if plugin_spec is not None and plugin_spec.mode == "per-run" and plugin_spec.plugin:
            # v2.14: the OpenCode and Pi families report through a plugin that runs inside the
            # agent; pepo hands it over for this start (pepo.agents.plugin_inject)
            from . import plugin_inject

            if not plugin_inject.has_plugin(plan.args):
                plugin_env, plugin_args = plugin_inject.prepare(plugin_spec, self.daemon.paths, env)
                env.update(plugin_env)
                hook_args += plugin_args
        if spec.id in ("claude", "claude-agent-teams"):
            # v2.13 (docs/11): Claude reports its plan usage to pepo
            settings = with_usage_statusline(self.daemon, settings, env)
        argv = build_argv(
            spec,
            base,
            prompt=prompt,
            settings=settings,
            provider_session_id=psid,
            model=model,
            permission_mode=permission_mode,
            append_system_prompt=append_system_prompt,
            effort=effort,
            resume=resume,
            extra_args=plan.args,
            permission_choice=plan.choice,
            hook_args=hook_args,
        )
        _words, typed = prompt_words(spec, prompt)
        env.update(
            {
                P.ENV_AGENT_SESSION_ID: sid,
                P.ENV_CALLER: f"terminal:{tid}",
                P.ENV_CALLER_TOKEN: token,
            }
        )
        team_env: dict[str, str] = {}
        if spec.teams and self.daemon.has_service("agent-teams"):
            # v2.14: Claude Code Agent Teams. The lead gets a team and a `tmux` that is pepo
            # (pepo.agents.teams); its teammates open as terminal tabs of this worktree.
            team_env = self.daemon.service("agent-teams").prepare(
                terminal_id=tid,
                agent_session_id=sid,
                worktree_id=worktree_id,
                cwd=cwd,
                claude=base[0],
                base_env=env,
                hook_settings=claude_settings(self.hook_command),
            )
            env.update(team_env)
        created = now_ms()
        # a worker is named by its task from the start (the dock shows last_text at once)
        label = self.prompt_label(prompt) if orch_text.is_dispatch_prompt(prompt) else None
        if spec.hooks == "claude":
            await self._pretrust_claude(worktree_id, env)

        def insert_row(terminal_id: str) -> None:  # inside the terminal row's transaction
            self.conn.execute(
                "INSERT INTO agent_sessions(id, agent, mode, worktree_id, terminal_id,"
                " parent_session_id, prompt, list_status, last_text, provider_session_id,"
                " caller_token, created_at, permission) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    spec.id,
                    "terminal",
                    worktree_id,
                    terminal_id,
                    parent_session_id,
                    prompt,
                    AgentListStatus.IDLE.value,
                    label,
                    psid,
                    token,
                    created,
                    plan.applied,
                ),
            )

        try:
            await self.daemon.service("pty").create(
                argv=argv,
                cwd=cwd,
                env=env,
                cols=120,
                rows=36,
                title=spec.name,
                worktree_id=worktree_id,
                kind="agent",
                terminal_id=tid,
                before_spawn=insert_row,
            )
        except BaseException:
            if team_env:
                self.daemon.service("agent-teams").discard(team_env)
            raise
        if typed:
            # promptInjectionMode "stdin-after-start": the agent takes no prompt on its command
            # line, so it is typed in once its screen is up (pepo.agents.startup_prompt)
            task = asyncio.get_running_loop().create_task(
                type_prompt(self.daemon.service("pty"), tid, typed)
            )
            self._typing.add(task)
            task.add_done_callback(self._typing.discard)
        self._schedule_blocked_check(sid, self.blocked_after_s, created)
        self._publish(sid)
        return self.get(sid)

    async def _pretrust_claude(self, worktree_id: str, env: dict[str, str]) -> None:
        """Skip Claude's folder trust dialog in a worktree pepo made (non-main, under
        PepoPaths.workspaces), unless settings.json turns it off. orca does this as a fresh Claude
        launch spawns (pepo.agents.claude_trust has the citations)."""
        paths = self.daemon.paths
        if not setting_enabled(paths, P.SETTING_AGENT_WORKSPACE_TRUST):
            return
        if not self.daemon.has_service("workspace"):
            return
        wt = self.daemon.service("workspace").get_worktree(worktree_id)
        if wt is None or wt.is_main:
            return
        from pepo.workspace.service import under_workspaces

        if not under_workspaces(self.daemon, wt):
            return
        await pretrust_worktree(
            workspace=str(wt.path), agent_home=paths.agent_home, env={**os.environ, **env}
        )

    async def _launch_chat(self, *, worktree_id: str, agent: str, **kw: Any) -> AgentSession:
        if not self.daemon.has_service("chat"):
            raise RpcError(
                ErrorCode.UNAVAILABLE, "chat mode needs structured sessions (lane E, P2)"
            )
        cwd = worktree_path(self.daemon, worktree_id)
        chat = await self.daemon.service("chat").start(
            cwd=cwd,
            agent=agent,
            model=kw.get("model"),
            permission_mode=kw.get("permission_mode") or "default",
            system_prompt=kw.get("append_system_prompt"),
            prompt=kw.get("prompt"),
            owner=kw.get("chat_owner") or ("worker" if kw.get("parent_session_id") else "user"),
            env=kw.get("extra_env"),
            **({"resume": kw["resume"]} if kw.get("resume") else {}),
        )
        sid = new_id("agent_session")
        prompt = kw.get("prompt")
        label = self.prompt_label(prompt) if orch_text.is_dispatch_prompt(prompt) else None
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT INTO agent_sessions(id, agent, mode, worktree_id, chat_session_id,"
                " parent_session_id, prompt, list_status, last_text, provider_session_id,"
                " created_at, permission) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    agent,
                    "chat",
                    worktree_id,
                    chat.id,
                    kw.get("parent_session_id"),
                    kw.get("prompt"),
                    AgentListStatus.IDLE.value,
                    label,
                    getattr(chat, "provider_session_id", None),
                    now_ms(),
                    kw.get("applied"),
                ),
            )
        self._publish(sid)
        return self.get(sid)

    async def stop(self, agent_session_id: str) -> None:
        row = self._row(agent_session_id)
        if row is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"agent session not found: {agent_session_id}")
        if row["ended_at"] is not None:
            return
        self._stopping.add(agent_session_id)
        if row["terminal_id"] and self.daemon.has_service("pty"):
            await self.daemon.service("pty").close(row["terminal_id"])
            fresh = self._row(agent_session_id)
            term = self.conn.execute(
                "SELECT status FROM terminals WHERE id=?", (row["terminal_id"],)
            ).fetchone()
            if fresh is not None and fresh["ended_at"] is None and term and term[0] == "exited":
                self._end(agent_session_id, None)  # it was gone already; no exit event is due
            elif fresh is not None and fresh["ended_at"] is None:
                # the pty service saw no exit even after SIGKILL: never claim it stopped
                self._stopping.discard(agent_session_id)
                raise RpcError(
                    ErrorCode.UNAVAILABLE,
                    f"the agent in terminal {row['terminal_id']} did not exit",
                )
        elif row["chat_session_id"] and self.daemon.has_service("chat"):
            await self.daemon.service("chat").interrupt(row["chat_session_id"])
            self._end(agent_session_id, None)

    def end_chat(self, agent_session_id: str) -> None:
        """A chat worker was closed: its process is gone and its row leaves the live agents. The
        chat itself stays (revive_chat, or its next turn, brings the row back)."""
        self._stopping.add(agent_session_id)
        self._end(agent_session_id, None)
        self._stopping.discard(agent_session_id)

    def revive_chat(self, agent_session_id: str) -> None:
        """A closed chat goes on: its row is a live agent again."""
        row = self._row(agent_session_id)
        if row is None or row["ended_at"] is None or not row["chat_session_id"]:
            return
        self._update(agent_session_id, {"ended_at": None})
        self._publish(agent_session_id)
        self._changed()

    # ------------------------------------------------------------------ terminal exit

    def terminal_exited(self, terminal_id: str, exit_code: int | None) -> None:
        rows = self.conn.execute(
            "SELECT * FROM agent_sessions WHERE terminal_id=? AND ended_at IS NULL", (terminal_id,)
        ).fetchall()
        for r in rows:
            self._end(r["id"], exit_code)

    def _end(self, sid: str, exit_code: int | None) -> None:
        row = self._row(sid)
        if row is None or row["ended_at"] is not None:
            return
        pending_done = self._done_timers.pop(sid, None)
        if pending_done is not None:  # finished, then exited inside the quiet window: announce
            pending_done.cancel()
            self._done_fire(sid, f"{self._name(row)} finished", row["last_text"])
        self._cancel_timers(sid)
        self._started.discard(sid)
        self._hook_memory.pop(sid, None)
        stopped = sid in self._stopping
        self._stopping.discard(sid)
        at = now_ms()
        fields: dict[str, Any] = {"ended_at": at}
        transition = None
        lst = row["list_status"]
        live = lst in ("working", "waiting", "blocked", "permission", "monitoring")
        if live:
            fields["state"] = AgentState.DONE.value
            # the same time as ended_at says its turn was cut (orchestration.restart reads it)
            fields["state_at"] = at
            if stopped:
                fields["list_status"] = AgentListStatus.INTERRUPTED.value
            elif exit_code not in (0, None):
                fields["list_status"] = AgentListStatus.FAILED.value
                transition = AgentTransition.ERRORED
            else:
                fields["list_status"] = AgentListStatus.DONE.value
        self._update(sid, fields)
        self._publish(sid, transition)
        if transition == AgentTransition.ERRORED:
            self._record("failed", sid, f"{self._name(row)} exited with code {exit_code}", None)
        self._changed()

    # ------------------------------------------------------------------ chat-mode agents

    def on_chat_event(self, topic: str, data: dict[str, Any]) -> None:
        """daemon.add_listener(["chat.event"]): a chat-mode agent has no hooks, so its row follows
        its chat (lane E) the way hook.ingest moves a terminal agent's row: the turn status sets
        state/list_status, the chat's text and tools set last_text/last_tool, and the same
        agent.status (with its news transition) and attention.changed go out."""
        ev = data.get("event") or {}
        kind = ev.get("kind")
        if kind not in CHAT_SYNC_KINDS or self._closed:
            return
        row = self.conn.execute(
            "SELECT * FROM agent_sessions WHERE chat_session_id=?"
            " ORDER BY ended_at IS NULL DESC, created_at DESC LIMIT 1",
            (ev.get("chat_id"),),
        ).fetchone()
        if row is None:
            return
        if row["ended_at"] is not None:
            # a closed chat worker someone writes to again: a new turn brings its row back
            if kind != "status" or (ev.get("data") or {}).get("status") != "working":
                return
            self.revive_chat(row["id"])
            row = self._row(row["id"]) or row
        try:
            self._apply_chat(row, kind, ev.get("data") or {}, int(ev.get("at") or now_ms()))
        except Exception:
            log.exception("chat-mode agent %s: status sync failed", row["id"])

    def _apply_chat(self, row: sqlite3.Row, kind: str, d: dict[str, Any], at: int) -> None:
        sid = row["id"]
        fields: dict[str, Any] = {}
        if kind == "assistant_text":
            text = _preview(d.get("text"))
            if text:
                fields["last_text"] = text
        elif kind == "tool_use":
            if isinstance(d.get("name"), str):
                fields["last_tool"] = d["name"]
        elif kind == "permission_request":
            tool = d.get("tool_name")
            if isinstance(tool, str):
                fields["last_tool"] = tool
            summary = d.get("summary")
            fields["last_text"] = _preview(f"{tool}: {summary}" if summary else str(tool))
        elif kind == "question":
            qs = d.get("questions") or [{}]
            q = qs[0].get("text") if isinstance(qs[0], dict) else None
            fields["last_tool"] = "AskUserQuestion"
            fields["last_text"] = _preview(q) or "asks a question"
        elif kind == "turn_finished" and d.get("outcome") == "failure":
            fields["last_text"] = _preview(d.get("error")) or "turn failed"
        if kind != "status":
            self._update(sid, {k: v for k, v in fields.items() if v is not None})
            if fields:
                self._publish(sid)
            return

        status = d.get("status")
        if status not in CHAT_AGENT_STATUS:
            return
        state, lst, phase = CHAT_AGENT_STATUS[status]
        if status == "waiting":
            open_kind = self.conn.execute(
                "SELECT kind FROM chat_requests WHERE chat_id=? AND status='open'"
                " ORDER BY created_at DESC LIMIT 1",
                (row["chat_session_id"],),
            ).fetchone()
            if open_kind is not None and open_kind[0] == "permission":
                lst = AgentListStatus.PERMISSION
        prev_state, prev_list = row["state"], row["list_status"]
        transition = hook_row_transition(
            previous_phase(prev_state, prev_list), phase, failed=status == "failed"
        )
        fields["state"] = state.value
        fields["list_status"] = lst.value
        if state.value != prev_state or lst.value != prev_list:
            fields["state_at"] = at
        if not row["provider_session_id"]:
            chat = self.conn.execute(
                "SELECT provider_session_id FROM chat_sessions WHERE id=?",
                (row["chat_session_id"],),
            ).fetchone()
            if chat is not None and chat[0]:
                fields["provider_session_id"] = chat[0]
        self._update(sid, fields)
        self._publish(sid, transition)
        if lst.value != prev_list:
            self._changed()
        # the chat service records a failed turn itself (subject chat:<id>)
        self._news(row, sid, transition, state.value, record_failure=False)

    # ------------------------------------------------------------------ hooks

    def _find(self, p: HookIngestParams) -> sqlite3.Row | None:
        if p.agent_session_id:
            row = self._row(p.agent_session_id)
            if row is not None:
                return row
        if p.terminal_id:
            row = self.conn.execute(
                "SELECT * FROM agent_sessions WHERE terminal_id=? ORDER BY created_at DESC LIMIT 1",
                (p.terminal_id,),
            ).fetchone()
            if row is not None:
                return row
        psid = p.event.get("session_id")
        if isinstance(psid, str) and psid:
            return self.conn.execute(
                "SELECT * FROM agent_sessions WHERE provider_session_id=?"
                " ORDER BY created_at DESC LIMIT 1",
                (psid,),
            ).fetchone()
        return None

    def session_of_hook(self, p: HookIngestParams) -> AgentSession | None:
        """The live session a hook event belongs to."""
        row = self._find(p)
        if row is None or row["ended_at"] is not None:
            return None
        return AgentSession.model_validate(dict(row))

    def ingest(self, p: HookIngestParams, caller: str = "owner") -> str | None:
        """Store one hook event and move the session's status. Returns the session's state."""
        ev = p.event
        name = ev.get("hook_event_name")
        if not isinstance(name, str) or not name:
            raise RpcError(ErrorCode.INVALID_PARAMS, "event.hook_event_name is required")
        row = self._find(p)
        # v2.12: another agent's event becomes the Claude event that means the same; None when it
        # says nothing about state (the raw event is still stored below)
        said = hook_events.canonical(
            p.source,
            ev,
            row["state"] if row is not None else None,
            self._hook_memory.setdefault(row["id"], {}) if row is not None else None,
        )
        self.last_said = said  # for hook.ingest, which tells orchestration the same event
        if row is not None and caller.startswith("terminal:"):
            if row["terminal_id"] != caller.split(":", 1)[1]:
                raise RpcError(ErrorCode.REFUSED, "hook from another terminal")
        at = now_ms()
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT INTO hook_events(agent_session_id, terminal_id, source, event_name,"
                " payload, at) VALUES (?,?,?,?,?,?)",
                (
                    row["id"] if row else None,
                    p.terminal_id or (row["terminal_id"] if row else None),
                    p.source,
                    name,
                    json.dumps(ev),
                    at,
                ),
            )
        self._ingested += 1
        if self._ingested % 500 == 0:
            with self.daemon.store.tx() as c:
                c.execute("DELETE FROM hook_events WHERE at < ?", (at - HOOK_EVENTS_KEEP_MS,))
        if row is None:
            return None
        if row["ended_at"] is not None or said is None:
            return row["state"]
        return self._apply(row, str(said["hook_event_name"]), said, at)

    def _settle(self, row: sqlite3.Row, name: str, ev: dict[str, Any]) -> tuple[str, str | None]:
        """(the event to apply, the outcome of the turn it ends). A Stop that does not say how the
        turn ended is settled from the agent's transcript: a stop by the person becomes an
        Interrupt, a reported failure a StopFailure (pepo.agents.verdict, docs/10 section 4)."""
        if name == "Interrupt":
            return name, "cancellation"
        if name == "StopFailure":
            return name, "failure"
        if name != "Stop":
            return name, None
        path = ev.get("transcript_path") or row["transcript_path"]
        seen = verdict.transcript_outcome(row["agent"], path if isinstance(path, str) else None)
        if seen is not None and seen.value == "cancellation":
            return "Interrupt", "cancellation"
        if seen is not None and seen.value == "failure":
            return "StopFailure", "failure"
        return name, "success"

    def _apply(self, row: sqlite3.Row, name: str, ev: dict[str, Any], at: int) -> str | None:
        sid = row["id"]
        fields: dict[str, Any] = {}
        name, outcome = self._settle(row, name, ev)
        if outcome is not None:
            fields["outcome"] = outcome
        elif name == "UserPromptSubmit" and row["outcome"] is not None:
            fields["outcome"] = None  # a new turn: the last one's verdict is history
        path = ev.get("transcript_path")
        if isinstance(path, str) and path and path != row["transcript_path"]:
            fields["transcript_path"] = path
        tool = ev.get("tool_name")
        if name in TOOL_EVENTS and isinstance(tool, str):
            fields["last_tool"] = tool
        text = (
            self.prompt_label(ev.get("prompt"))
            if name == "UserPromptSubmit"
            else event_preview(name, ev)
        )
        if text:
            fields["last_text"] = text
        psid = ev.get("session_id")
        # SessionStart names the conversation the terminal runs now: `/clear` starts another one, and
        # a closed worker reopens in the newest (orca: worker-resume-session-capture.ts
        # watchMovedWorkerResumeSessions)
        if isinstance(psid, str) and psid and psid != row["provider_session_id"]:
            if not row["provider_session_id"] or name == "SessionStart":
                fields["provider_session_id"] = psid
        if name == "SessionStart":
            self._started.add(sid)
            self._cancel_blocked(sid)

        prev_state, prev_list = row["state"], row["list_status"]
        prev_phase = previous_phase(prev_state, prev_list)
        state = claude_hook_state(name, ev)
        transition: AgentTransition | None = None
        if state is not None:
            on_purpose = claude_hook_ended_on_purpose(name, ev)
            failed = claude_hook_failed(name, ev)
            if name == "SessionStart":
                phase = AgentPhase.REST  # a (re)started session waits for its first prompt
            else:
                phase = next_agent_phase(prev_phase, hook_state_phase(state, on_purpose))
            transition = hook_row_transition(
                prev_phase, phase, failed=failed, session_boundary=name in SESSION_BOUNDARY
            )
            lst = self._list_status(name, ev, state, phase, prev_state, prev_list, prev_phase)
            fields["state"] = state.value
            fields["list_status"] = lst.value
            if state.value != prev_state or lst.value != prev_list:
                fields["state_at"] = at
        self._update(sid, fields)
        self._publish(sid, transition)
        new_list = fields.get("list_status", prev_list)
        if new_list != prev_list:
            self._changed()
        self._news(row, sid, transition, fields.get("state", prev_state))
        return fields.get("state", prev_state)

    def prompt_answered(self, sid: str) -> bool:
        """pepo answered this terminal agent's permission prompt (lane D): the turn goes on, but no
        hook says so (docs/07 S1), so its row goes from waiting back to working here."""
        row = self._row(sid)
        if row is None or row["ended_at"] is not None:
            return False
        if row["state"] != AgentState.WAITING or row["list_status"] != AgentListStatus.PERMISSION:
            return False  # a later hook moved it already
        self._update(
            sid,
            {
                "state": AgentState.WORKING.value,
                "list_status": AgentListStatus.WORKING.value,
                "state_at": now_ms(),
            },
        )
        self._cancel_done(sid)
        self._publish(sid)
        self._changed()
        return True

    @staticmethod
    def _list_status(
        name: str,
        ev: dict[str, Any],
        state: AgentState,
        phase: AgentPhase,
        prev_state: str | None,
        prev_list: str,
        prev_phase: AgentPhase,
    ) -> AgentListStatus:
        if state == AgentState.WAITING:
            if name == "Notification" and prev_state == AgentState.WAITING:
                return AgentListStatus(prev_list)  # backup signal: keep question vs permission
            if name == "PermissionRequest":
                kind = permission_request_kind(ev.get("tool_name"))
                return agent_list_status(state, permission=kind == "permission")
            return agent_list_status(state, permission=name == "Notification")
        if state == AgentState.DONE:
            if phase == AgentPhase.REST:
                if claude_hook_ended_on_purpose(name, ev):
                    return AgentListStatus.INTERRUPTED
                if name != "SessionStart" and prev_phase == AgentPhase.REST:
                    return AgentListStatus(prev_list)
                return AgentListStatus.IDLE
            failed = claude_hook_failed(name, ev)
            if prev_phase == AgentPhase.DONE and not failed:
                return AgentListStatus(prev_list)  # SessionEnd after a failed turn stays failed
            return agent_list_status(state, failed=failed)
        return agent_list_status(state)

    def _news(
        self,
        row: sqlite3.Row,
        sid: str,
        transition: AgentTransition | None,
        state: str | None,
        *,
        record_failure: bool = True,
    ) -> None:
        if state == AgentState.WORKING:
            self._cancel_done(sid)  # a done->working milestone is not a finish
        if transition is None:
            return
        fresh = self._row(sid)
        assert fresh is not None
        name = self._name(row)
        if transition == AgentTransition.NEEDS_INPUT:
            self._record("needs_you", sid, self._needs_title(fresh), fresh["last_text"])
        elif transition == AgentTransition.ERRORED:
            self._cancel_done(sid)
            if record_failure:
                self._record("failed", sid, f"{name} failed", fresh["last_text"])
        elif transition == AgentTransition.TURN_FINISHED:
            body = fresh["last_text"]
            if self.done_quiet_ms <= 0:
                self._record("done", sid, f"{name} finished", body)
            else:
                self._cancel_done(sid)
                loop = asyncio.get_running_loop()
                self._done_timers[sid] = loop.call_later(
                    self.done_quiet_ms / 1000, self._done_fire, sid, f"{name} finished", body
                )

    def _done_fire(self, sid: str, title: str, body: str | None) -> None:
        self._done_timers.pop(sid, None)
        row = self._row(sid)
        if row is not None and row["list_status"] in ("done", "idle"):
            self._record("done", sid, title, body)

    # ------------------------------------------------------------------ blocked detection

    def _schedule_blocked_check(self, sid: str, delay: float, launched_at: int) -> None:
        if delay < 0:
            return
        loop = asyncio.get_running_loop()
        self._blocked_timers[sid] = loop.call_later(delay, self._check_blocked, sid, launched_at)

    def _check_blocked(self, sid: str, launched_at: int) -> None:
        self._blocked_timers.pop(sid, None)
        if sid in self._started:
            return
        row = self._row(sid)
        if row is None or row["ended_at"] is not None or not row["terminal_id"]:
            return
        if row["state"] is not None and row["state"] != AgentState.BLOCKED:
            return  # hooks are flowing even without SessionStart
        try:
            lines = self.daemon.service("pty").snapshot(row["terminal_id"]).lines
        except (KeyError, RpcError):
            return
        reason = blocked_reason(lines)
        blocked = row["list_status"] == AgentListStatus.BLOCKED
        # another dialog may follow the one just answered: the full-access warning comes right
        # after the folder trust prompt, with no hook in between
        if reason and (not blocked or row["last_text"] != REASON_TEXT[reason]):
            self._update(
                sid,
                {
                    "state": AgentState.BLOCKED.value,
                    "list_status": AgentListStatus.BLOCKED.value,
                    "state_at": now_ms(),
                    "last_text": REASON_TEXT[reason],
                },
            )
            self._publish(sid, AgentTransition.NEEDS_INPUT)
            self._changed()
            self._record("needs_you", sid, f"{self._name(row)} is blocked", REASON_TEXT[reason])
            blocked = True
        if blocked or now_ms() - launched_at < BLOCKED_GIVE_UP_S * 1000:
            self._schedule_blocked_check(sid, self.blocked_recheck_s, launched_at)

    def _cancel_blocked(self, sid: str) -> None:
        h = self._blocked_timers.pop(sid, None)
        if h:
            h.cancel()

    def _cancel_done(self, sid: str) -> None:
        h = self._done_timers.pop(sid, None)
        if h:
            h.cancel()

    def _cancel_timers(self, sid: str) -> None:
        self._cancel_blocked(sid)
        self._cancel_done(sid)

    def recover(self) -> int:
        """Daemon start, after pty's reattach: a terminal agent whose terminal the pty host kept
        stays live; the others end, with the exit code of a terminal that ended while no daemon
        ran (failed when it is not 0). Returns how many ended."""
        rows = self.conn.execute(
            "SELECT a.id, t.status AS t_status, t.exit_code AS t_code FROM agent_sessions a "
            "LEFT JOIN terminals t ON t.id = a.terminal_id "
            "WHERE a.ended_at IS NULL AND a.mode='terminal'"
        ).fetchall()
        n = 0
        for r in rows:
            if r["t_status"] == "running":
                continue
            self._end(r["id"], r["t_code"])
            n += 1
        return n

    def ingest_spool(self) -> int:
        """Hook events `pepo hook` could not deliver while no daemon ran (pepo.cli.hook spools
        them), in the order they happened. Returns how many were applied."""
        from pepo.daemon.callers import verify_caller

        if self._closed:
            return 0
        d = self.daemon.paths.run_dir / HOOK_SPOOL_DIR
        try:
            files = sorted(d.glob("*.json"))
        except OSError:
            return 0
        n = 0
        for f in files:
            try:
                msg = json.loads(f.read_text())
                caller = verify_caller(self.daemon.store, msg.get("caller"), msg.get("token"))
                self.ingest(HookIngestParams.model_validate(msg["params"]), caller)
                n += 1
            except Exception as e:
                log.warning("spooled hook %s skipped: %s", f.name, e)
            finally:
                f.unlink(missing_ok=True)
        if n:
            log.info("applied %d hook event(s) sent while the daemon was down", n)
        return n

    def shutdown(self) -> None:
        self._closed = True
        for h in [*self._blocked_timers.values(), *self._done_timers.values()]:
            h.cancel()
        for task in list(self._typing):
            task.cancel()
        self._blocked_timers.clear()
        self._done_timers.clear()
