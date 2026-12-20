"""worker-start: the Task, the Dispatch, the workspace, the agent.

Port of tmp/orca/src/main/runtime/rpc/methods/orchestration/worker/worker-start-method.ts with
start/local-worker-start.ts, start/launch/worker-start-validation.ts,
start/worker-retry-launch-defaults.ts, start/worker-keep-open-default.ts,
start/worker-question-link.ts and start/placement/explicit-worker-terminal-validation.ts.

Everything that can refuse a start is checked first and synchronously, so a refused start leaves no
Run, Task or Dispatch behind. Then the Dispatch is the Task's claim: it exists before the workspace
is made and the agent started, so two starts of one Task never both run."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from pepo.agents.catalog import CATALOG, get_spec
from pepo.agents.hook_specs import reports_state
from pepo.agents.launch_policy import default_agent
from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.models import AgentMode, Task
from pepo.contracts.rpc import ErrorCode, RpcError, WorkerStarted, WorkerStartParams
from pepo.contracts.status import Liveness, TaskStatus, WorkerState
from pepo.settings import read_settings

from . import text
from .backends.submit import what_blocks
from .lineage import in_bot_lineage
from .naming import suggest_creature_name_for_paths
from .text import CLI
from .worker_records import STOP_REQUESTED, WorkerRecords

DEFAULT_AGENT = "claude"
START_POLL_S = 0.1

# orca: rpc/methods/orchestration/receipt-next.ts AWAIT_WAKE
AWAIT_WAKE = "pepo wakes you when workers report; end your turn when you're done."

log = logging.getLogger("pepo.orchestration")


def _refuse(message: str, code: ErrorCode = ErrorCode.INVALID_PARAMS, **data: Any) -> RpcError:
    return RpcError(code, f"{message} No effects were applied.", {"effects_applied": False, **data})


@dataclass
class StartPlan:
    """One start, decided: what _open_worker needs to make the workspace and the agent."""

    dispatch_id: str
    task: Task
    caller: str
    agent: str
    mode: AgentMode
    options: dict[str, Any]
    worktree_id: str | None  # None: make one with `create`
    create: dict[str, Any] = field(default_factory=dict)
    parent_session_id: str | None = None
    permission: dict[str, Any] = field(default_factory=dict)
    extra_env: dict[str, str] = field(default_factory=dict)
    bot_ctx: Any = None
    item: int | None = None
    unread_mail: bool = False
    moved_from: str | None = None  # the closed worker's handle this agent takes over


class StartingMixin(WorkerRecords):
    def _default_agent(self) -> str:
        """Settings > Agents "Default agent" (Auto = the first agent found; blank = Auto here: a
        worker needs an agent). The CLI sends PEPO_DEFAULT_AGENT itself and that still wins."""
        try:
            return default_agent(read_settings(self.daemon.paths))
        except Exception:  # a broken settings file never stops a start
            log.warning("default agent: settings unreadable", exc_info=True)
            return DEFAULT_AGENT

    def _new_worktree_name(self) -> str:
        paths = [r[0] for r in self.conn.execute("SELECT path FROM worktrees")]
        return suggest_creature_name_for_paths(paths)

    # ------------------------------------------------------------------ checks without effects

    @staticmethod
    def _creates_worktree(p: WorkerStartParams) -> bool:
        return not (p.worktree_id or p.terminal_id)

    @staticmethod
    def _creation_flags(p: WorkerStartParams) -> list[str]:
        named = {
            "--name": p.worktree_name,
            "--repo": p.project_id,
            "--base-branch": p.base_branch,
            "--display-name": p.display_name,
            "--comment": p.comment,
            "--setup": p.setup,
        }
        return [flag for flag, value in named.items() if value]

    def _check_params(self, p: WorkerStartParams) -> None:
        """orca: shared/rpc-contract/orchestration/orchestration-worker-start-params.ts and
        start/launch/worker-start-validation.ts prepareLocalWorkerStart."""
        if not p.task_id and not (p.spec and p.spec.strip()):
            raise RpcError(ErrorCode.INVALID_PARAMS, "pass --task <id> or --spec <text>")
        if p.task_id and p.spec:
            raise _refuse("--task and --spec are mutually exclusive.")
        if p.retry_of and not p.task_id:
            raise _refuse(
                "--retry-of needs --task <task_id> naming the failed Task; --spec creates a new one."
            )
        if p.terminal_id:
            if p.model or p.effort:
                raise _refuse(
                    "--model and --effort cannot be applied when reusing an existing terminal."
                )
            if p.agent or p.mode:
                raise _refuse(
                    "--terminal continues the agent already running there, in its current"
                    " conversation. To start fresh, use --worktree or --agent without --terminal."
                )
        if p.effort and not p.model:
            raise _refuse("--effort requires --model.")
        if p.new_worktree and not self._creates_worktree(p):
            raise _refuse("A new worktree cannot combine with --worktree <existing> or --terminal.")
        flags = self._creation_flags(p)
        if flags and not self._creates_worktree(p):
            raise _refuse(
                f"Creation and setup options ({', '.join(flags)}) apply only to a new worktree."
            )

    def _creator_dispatch(self, caller: str) -> sqlite3.Row | None:
        """The Dispatch the caller works, when it is a worker starting a helper."""
        if not caller.startswith(("terminal:", "chat:")):
            return None
        d = self.worker_dispatch_of(caller, active_only=True)
        if d is not None and d["creator_handle"] == caller:
            return None  # a Task it gave itself does not make it a worker
        if d is not None and d["worker_state"] in STOP_REQUESTED:
            raise _refuse(
                f"Dispatch {d['id']} is being stopped, so it starts no helper.", ErrorCode.REFUSED
            )
        return d

    def _start_run(self, caller: str, p: WorkerStartParams, creator: Any) -> str | None:
        """The Run of --spec: the one named, else the caller's own; None: make one."""
        if not p.run_id:
            run = self.latest_run(caller)  # type: ignore[attr-defined]
            if run is not None:
                return run.id
            # a worker's helper joins the worker's Run, without making it that Run's coordinator
            # (orca: worker-start-authority.ts resolveWorkerStartRun)
            return creator["run_id"] if creator is not None else None
        run = self.get_run(p.run_id)
        if (
            caller != "owner"
            and run.coordinator_handle != caller
            and (creator is None or creator["run_id"] != run.id)
        ):
            # orca: worker/follow-up/worker-follow-up-admission.ts consumer_fenced
            raise _refuse(
                "worker-start needs the coordinator bound to the Run, or a worker on an active"
                " Dispatch in it.",
                ErrorCode.REFUSED,
            )
        return run.id

    def _check_may_start(self, caller: str, task: Task, creator: sqlite3.Row | None) -> None:
        """The Task must be in a Run the caller coordinates; a worker otherwise only restarts what
        its own helper ran (orca: worker-start-method.ts:250-256, helper-start-scope.ts:113-121)."""
        if creator is None or self.get_run(task.run_id).coordinator_handle == caller:
            self.coordinated_run(caller, task.run_id)  # type: ignore[attr-defined]
            return
        row = self.conn.execute(
            "SELECT id FROM dispatch_contexts WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
            (task.id,),
        ).fetchone()
        last = self._dispatch_row(row[0]) if row is not None else None
        by = self._options(last).get("creator_dispatch")
        if by is None or by not in {d["id"] for d in self._line_back(creator)}:
            raise _refuse(
                f"Task {task.id} was not last run by a helper of Dispatch {creator['id']}; start new"
                " helper work with --spec.",
                ErrorCode.REFUSED,
            )

    def _worktree_gone(self, worktree_id: str | None) -> bool:
        ws = self._svc("workspace")
        wt = ws.get_worktree(worktree_id) if ws is not None and worktree_id else None
        return wt is None or bool(wt.archived_at) or not os.path.isdir(wt.path)

    def _project_for(self, caller: str, project_id: str | None) -> str:
        if project_id:
            return project_id
        cw = self.caller_worktree_id(caller)
        cwt = self._svc("workspace").get_worktree(cw) if cw else None
        if cwt is None:
            raise RpcError(
                ErrorCode.INVALID_PARAMS,
                "no project: run from a pepo worktree or pass --repo <project>",
            )
        return cwt.project_id

    def _started_for_bot(self, caller: str, *earlier: str | None) -> bool:
        """Whether a bot's chat is at the root of this start, itself or through its workers.
        orca: start/worker-keep-open-default.ts startedForBot."""
        return in_bot_lineage(self.conn, caller, *earlier)

    def _permission_for(
        self, caller: str, agent: str, mode: AgentMode, earlier: sqlite3.Row | None
    ) -> dict[str, Any]:
        """The starting chat's own permission, or the setting. A bot's worker that someone else
        retries or continues keeps what the bot's chat allowed it."""
        permission = self.launch_permission(caller, agent, mode)  # type: ignore[attr-defined]
        kept = self._options(earlier).get("permission_mode")
        if (
            earlier is not None
            and kept
            and mode == "chat"
            and in_bot_lineage(self.conn, None, earlier["id"])
            and not self._started_for_bot(caller)
        ):
            return {**permission, "permission_mode": kept}
        return permission

    def _unlinked(self, caller: str, message_id: str | None) -> str | None:
        """Why the worker is not linked to the question it was started to answer, or None. A start
        is never refused for it (worker-question-link.ts linkWorkerToQuestion)."""
        if not message_id:
            return None
        row = self.conn.execute(
            "SELECT type, to_handle FROM messages WHERE id=?", (message_id,)
        ).fetchone()
        if row is None or row["type"] != "question":
            why = f"{message_id} is not a question this pepo holds"
        elif not self._is_recipient(caller, row["to_handle"]):  # type: ignore[attr-defined]
            why = f"{message_id} was not sent to you"
        else:
            return None
        return f"Question not linked: {why}."

    def _unobserved(self, agent: str) -> bool:
        """A terminal of this agent tells pepo nothing: it has no status hooks (v2.12, docs/10)."""
        spec = CATALOG.get(agent)
        if spec is not None and spec.hooks == "claude":
            return False
        return not reports_state(agent, self.daemon.paths)

    def _agent_warnings(self, dispatch_id: str, agent: str, mode: str) -> list[str]:
        """What pepo cannot do with this agent in a terminal (docs/07 scene 17, docs/10 s1)."""
        spec = CATALOG.get(agent)
        if mode == "chat" or (spec is not None and spec.hooks == "claude"):
            return []
        name = spec.name if spec is not None else agent
        as_chat = (
            f" Start it with `--mode chat` and pepo does all of that for {name}."
            if spec is not None and spec.chat
            else ""
        )
        if not self._unobserved(agent):
            return [
                f"pepo reads {name}'s state from its hooks but cannot type into its terminal: mail"
                f" waits until it runs `{CLI} orchestration check`, and its approvals are answered"
                f" in the terminal.{as_chat}"
            ]
        return [
            f"pepo cannot read {name}'s state in a terminal: an answer to its question is not"
            " delivered to it, pepo cannot tell when it stops or waits, and it cannot be"
            f" interrupted. Mail waits until it runs `{CLI} orchestration check`. Read what it"
            f" does with `{CLI} orchestration worker-read --dispatch {dispatch_id}`.{as_chat}",
            "It does not close on its own after it reports; close it with"
            f" `{CLI} orchestration worker-release --dispatch {dispatch_id}`.",
        ]

    def _start_next(self, dispatch_id: str, agent: str, mode: str) -> str:
        """orca: receipt-next.ts withWorkerStartNext."""
        if mode == "chat" or not self._unobserved(agent):
            return AWAIT_WAKE
        name = CATALOG[agent].name if agent in CATALOG else agent
        return (
            f"{AWAIT_WAKE} {name} cannot report a worker that stops without worker_done, so if no"
            f" report arrives, run `{CLI} orchestration worker-read --dispatch {dispatch_id}`."
        )

    # ------------------------------------------------------------------ worker-start

    async def start_worker(self, caller: str, p: WorkerStartParams) -> WorkerStarted:
        self._check_params(p)
        creator = self._creator_dispatch(caller)
        self._check_depth(creator)
        bot_ctx = None
        if caller.startswith("bot-chat:") and self.daemon.has_service("bots"):
            bot_ctx = self.daemon.service("bots").bot_of_caller(caller)
        claim = None
        if p.task_id:
            self._check_may_start(caller, self.get_task(p.task_id), creator)
            claim = self.claim_task_start(p.task_id, p.retry_of)  # type: ignore[attr-defined]
            if p.run_id and claim.task.run_id != p.run_id:
                raise _refuse(
                    f"Task {p.task_id} was not found in Run {p.run_id}.", ErrorCode.NOT_FOUND
                )
        elif p.deps:
            open_deps = [x for x in p.deps if self.get_task(x).status != TaskStatus.COMPLETED]
            if open_deps:
                raise _refuse(
                    f"A Task that waits on {', '.join(open_deps)} cannot start yet; create it with"
                    " task-create --deps and start it once it is ready.",
                    ErrorCode.BAD_STATE,
                )
        if p.parent_id:
            self.get_task(p.parent_id)  # NOT_FOUND before anything exists
        unlinked = self._unlinked(caller, p.for_message)
        for_message = p.for_message if unlinked is None else None
        warnings = [unlinked] if unlinked else []
        if p.terminal_id:
            return await self._start_in_terminal(
                caller, p, creator, claim, bot_ctx, for_message, warnings
            )

        # a retry starts where and as the retried attempt did (worker-retry-launch-defaults.ts)
        prior = self._dispatch_row(p.retry_of) if p.retry_of else None
        was = self._options(prior)
        prior_agent = was.get("agent") or (prior["agent"] if prior is not None else None)
        agent = p.agent or prior_agent or self._default_agent()
        get_spec(agent)
        model, effort = p.model, p.effort
        if not model and not effort and prior_agent == agent:
            model, effort = was.get("model"), was.get("effort")  # as a unit
        mode = self.start_mode(  # type: ignore[attr-defined]
            caller, p.mode, agent=agent, earlier=p.retry_of
        )
        elsewhere = self.start_mode_warning(  # type: ignore[attr-defined]
            caller, p.mode, agent=agent, earlier=p.retry_of
        )
        if elsewhere:
            warnings.append(elsewhere)
        if effort and mode == "chat":
            warnings.append(
                f"--effort {effort} is not applied: chat workers have no effort setting."
            )

        # the workspace
        if self._svc("workspace") is None:
            raise RpcError(ErrorCode.UNAVAILABLE, "workspace service not running")
        worktree_id, create = p.worktree_id, {}
        if worktree_id:
            if self._svc("workspace").get_worktree(worktree_id) is None:
                raise RpcError(ErrorCode.NOT_FOUND, f"worktree not found: {worktree_id}")
            if self._worktree_gone(worktree_id):
                raise _refuse(f"Worktree {worktree_id} was removed.", ErrorCode.NOT_FOUND)
        elif prior is not None and not p.new_worktree and not self._creation_flags(p):
            worktree_id = prior["worktree_id"]
            if not worktree_id and not prior["supervised"]:
                worktree_id = self.caller_worktree_id(prior["assignee_handle"] or "")
            if not worktree_id:
                raise _refuse(
                    f"Dispatch {p.retry_of} has no recorded workspace to reuse; pass --worktree to"
                    " choose where to start the retry.",
                    ErrorCode.NOT_FOUND,
                )
            if self._worktree_gone(worktree_id):
                name = self._worktree_name(worktree_id) or worktree_id
                raise _refuse(
                    f"The workspace Dispatch {p.retry_of}'s worker ran in ({name}) no longer"
                    " exists; pass --worktree to choose where to start the retry.",
                    ErrorCode.NOT_FOUND,
                )
        else:
            create = {
                "project_id": self._project_for(caller, p.project_id),
                # pepo has one name: the label shown; the folder and branch are made from it
                "name": p.display_name or p.worktree_name or self._new_worktree_name(),
                "base": p.base_branch,
                "comment": p.comment,
                # --setup run / skip, else the project's "When to run" (v2.9)
                "run_setup": {"run": True, "skip": False}.get(p.setup or ""),
            }
            if p.display_name and p.worktree_name:
                create["name"], create["branch"] = p.display_name, p.worktree_name
        # read before anything waits: a permission switch meanwhile must not change it
        # (worker-start-method.ts parentPermission)
        permission = self._permission_for(caller, agent, mode, prior)
        parent = self.caller_agent(caller)

        # effects from here on
        run_created, task = False, claim.task if claim is not None else None
        if task is None:
            run_id = self._start_run(caller, p, creator)
            if run_id is None:
                first = (p.title or p.spec or "").strip().splitlines()[0][:200]
                run_id = self.create_run(first, caller).id  # type: ignore[attr-defined]
                run_created = True
            task = self.create_task(  # type: ignore[attr-defined]
                run_id=run_id,
                spec=p.spec,
                title=p.title,
                deps=p.deps,
                parent_id=p.parent_id,
                created_by=caller,
            )
        if create and not create["comment"]:
            create["comment"] = f"worker: {task.title or task.spec.strip().splitlines()[0][:80]}"
        new = bool(create)
        if p.keep_open is not None:
            keep, by = p.keep_open, "coordinator"
        else:
            keep, by = new and not self._started_for_bot(caller, p.retry_of), "default"
        options = {
            "agent": agent,
            "mode": mode,
            "model": model,
            "effort": effort,
            "permission_mode": permission.get("permission_mode"),
            "worktree": "new" if new else "existing",
            "kept_by": by if keep else None,
            "for_message": for_message,
        }
        did = self._insert_dispatch(
            task,
            caller,
            options,
            creator=creator,
            worktree_id=worktree_id,
            keep_open=keep,
            failures=claim.failures if claim is not None else 0,
            retry_of=claim.retry_of if claim is not None else None,
        )
        if prior is not None:
            self._spawn(self._release_retried(prior["id"]))
        plan = StartPlan(
            dispatch_id=did,
            task=task,
            caller=caller,
            agent=agent,
            mode=mode,
            options=options,
            worktree_id=worktree_id,
            create=create,
            parent_session_id=self._parent_id(parent, bot_ctx),
            permission=permission,
            bot_ctx=bot_ctx,
            item=p.item,
        )
        async with self._life_lock(did):
            sid = await self._open_worker(plan)
        warnings += self._agent_warnings(did, agent, mode)
        state = "ready"
        if p.timeout_ms and mode != "chat" and not self._unobserved(agent):
            seen = await self._saw_start(did, sid, p.timeout_ms / 1000)
            if not seen:
                state = "start_unknown"
                warnings.append(
                    f"pepo has not seen its agent start within {p.timeout_ms} ms. If it starts or"
                    " reports, this Dispatch settles normally; see where it is with"
                    f" `{CLI} orchestration worker-show --dispatch {did}`."
                )
        self._stop_if_creator_stopped(did, creator)
        return self._started(
            did, state=state, run_created=run_created, warnings=warnings, permission=permission
        )

    def _started(
        self,
        did: str,
        *,
        warnings: list[str],
        permission: dict[str, Any] | None = None,
        state: str = "ready",
        **extra: Any,
    ) -> WorkerStarted:
        d = self.get_dispatch(did)
        opts = self._options(self._dispatch_row(did))
        if d.worker_state == WorkerState.FAILED and d.agent_session_id:
            state = "ready"  # it ran and settled already; its outcome is on the Dispatch
        elif d.worker_state in (WorkerState.STOPPED, WorkerState.ABANDONED):
            state = "failed"  # taken back while it opened
        return WorkerStarted(
            dispatch=d,
            worktree_id=d.worktree_id or "",
            agent_session_id=d.agent_session_id,
            state=state,  # type: ignore[arg-type]
            permission_mode=(permission or {}).get("permission_mode")
            or opts.get("permission_mode"),
            warnings=warnings,
            next=self._start_next(did, opts.get("agent") or d.agent or "", d.mode or "terminal"),
            **extra,
        )

    def _insert_dispatch(
        self,
        task: Task,
        caller: str,
        options: dict[str, Any],
        *,
        creator: sqlite3.Row | None,
        worktree_id: str | None,
        keep_open: bool,
        failures: int = 0,
        retry_of: str | None = None,
        follow_up_of: str | None = None,
        owns: bool = True,
        agent: sqlite3.Row | None = None,
        handle: str | None = None,
    ) -> str:
        """The Dispatch and its worker row, state starting. `agent`: the open agent that takes it."""
        did = new_id("dispatch")
        at = now_ms()
        opts = {
            "worker": did,
            **options,
            "creator_dispatch": creator["id"] if creator else None,
            "depth": self._depth(creator) + 1,
        }
        opts = {k: v for k, v in opts.items() if v is not None}
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT INTO dispatch_contexts(id, run_id, task_id, status, assignee_handle,"
                " creator_handle, failure_count, retry_of, follow_up_of, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    did,
                    task.run_id,
                    task.id,
                    "pending",
                    handle,
                    caller,
                    failures,
                    retry_of,
                    follow_up_of,
                    at,
                    at,
                ),
            )
            c.execute(
                "INSERT INTO worker_dispatches(dispatch_id, state, worktree_id, terminal_id,"
                " agent_session_id, chat_session_id, owns_terminal, keep_open, start_options,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    did,
                    WorkerState.STARTING.value,
                    worktree_id,
                    agent["terminal_id"] if agent is not None else None,
                    agent["id"] if agent is not None else None,
                    agent["chat_session_id"] if agent is not None else None,
                    int(owns),
                    int(keep_open),
                    json.dumps(opts, ensure_ascii=False),
                    at,
                    at,
                ),
            )
            c.execute(
                "UPDATE tasks SET status='dispatched', completed_at=NULL WHERE id=?", (task.id,)
            )
        self._publish_dispatch(did)
        return did

    async def _open_worker(self, plan: StartPlan) -> str:
        """Make the workspace and the agent of an inserted Dispatch, under its life lock. Returns
        the agent session id; on any error the Dispatch has failed and its coordinator was told."""
        did = plan.dispatch_id
        try:
            if plan.create:
                wt = await self._svc("workspace").create_worktree(**plan.create)
                plan.worktree_id = wt.id
                self._update_worker(did, worktree_id=wt.id)
            assert plan.worktree_id is not None
            self._record_bot_work(plan.bot_ctx, did, plan.worktree_id, plan.item)
            self._link_item(plan.bot_ctx, did, plan.item)
            self._still_starting(did)
            agents = self._svc("agents")
            if agents is None:
                raise RpcError(ErrorCode.UNAVAILABLE, "agents service not running")
            session = await agents.launch(
                worktree_id=plan.worktree_id,
                agent=plan.agent,
                prompt=self._brief(plan),
                mode=plan.mode,
                model=plan.options.get("model"),
                parent_session_id=plan.parent_session_id,
                user_permission=False,  # a worker follows worker_permission (docs/08 s5)
                extra_env={
                    "PEPO_DISPATCH_ID": did,
                    "PEPO_TASK_ID": plan.task.id,
                    **plan.extra_env,
                },
                **({"effort": plan.options["effort"]} if plan.options.get("effort") else {}),
                **plan.permission,
            )
        except Exception as e:  # any launch error, or the Dispatch stays active forever
            await self._fail_start(did, e)
            raise
        self._bind(did, session.id, moved_from=plan.moved_from)
        await self._stop_unowned(did, session.id)
        return session.id

    def _brief(self, plan: StartPlan) -> str:
        return self._brief_text(
            plan.task, plan.dispatch_id, chat=plan.mode == "chat", unread=plan.unread_mail
        )

    def _still_starting(self, did: str) -> None:
        """A stop or an abandon can land while the workspace is made: then no agent opens."""
        d = self._dispatch_row(did)
        if did in self._stop_wanted:
            self._settle_stop(did)  # type: ignore[attr-defined]
            d = self._dispatch_row(did)
        if d is None or d["worker_state"] != WorkerState.STARTING:
            state = d["worker_state"] if d is not None else "gone"
            raise RpcError(
                ErrorCode.CONFLICT, f"Dispatch {did} was {state} before its agent started."
            )

    def _bind(self, did: str, sid: str, *, moved_from: str | None = None) -> None:
        """The Dispatch has its agent. Only a Dispatch still open moves on; a stop, an abandon or a
        report that came first keeps its outcome, and the ids say which agent it was."""
        a = self.conn.execute("SELECT * FROM agent_sessions WHERE id=?", (sid,)).fetchone()
        kind, ref = ("terminal", a["terminal_id"]) if a["terminal_id"] else ("chat", None)
        handle = f"{kind}:{ref or a['chat_session_id']}"
        at = now_ms()
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE dispatch_contexts SET assignee_handle=?, updated_at=?,"
                " status=CASE status WHEN 'pending' THEN 'dispatched' ELSE status END WHERE id=?",
                (handle, at, did),
            )
            c.execute(
                "UPDATE worker_dispatches SET terminal_id=?, agent_session_id=?, chat_session_id=?,"
                " state=CASE state WHEN 'starting' THEN 'ready' ELSE state END, updated_at=?"
                " WHERE dispatch_id=?",
                (a["terminal_id"], sid, a["chat_session_id"], at, did),
            )
        if moved_from:
            self.rehome_mail(moved_from, handle)  # type: ignore[attr-defined]
        self._publish_dispatch(did)
        self.hook_chat()  # type: ignore[attr-defined]
        self._watch_start(did, sid)  # type: ignore[attr-defined]
        if a["ended_at"] is not None:
            # it ended before anything could connect that to this Dispatch: say it again
            self._spawn(self._worker_status(did, dict(a), None))  # type: ignore[attr-defined]

    async def _stop_unowned(self, did: str, sid: str) -> None:
        """reset deleted the Dispatch, or it was stopped or abandoned, while its agent opened. The
        Task was taken back before anyone could see that agent, so nothing is kept: end it."""
        d = self._dispatch_row(did)
        if d is not None and d["worker_state"] not in (WorkerState.STOPPED, WorkerState.ABANDONED):
            return
        try:
            await self._svc("agents").stop(sid)
        except RpcError as e:
            log.warning("agent %s of the gone Dispatch %s still runs: %s", sid, did, e.message)

    async def _fail_start(
        self, did: str, error: Exception | str, *, reason: str = "start_failed"
    ) -> None:
        """orca: turn-stops/failed-worker-start-report.ts. The Task is nobody's now, and the caller
        may never read this start's error, so the coordinator also gets it as mail."""
        why = (
            error
            if isinstance(error, str)
            else error.message
            if isinstance(error, RpcError)
            else f"{type(error).__name__}: {error}"
        )
        d = self._dispatch_row(did)
        if d is None or not self._is_active(d):
            return  # stopped, abandoned or reset first: that outcome stands
        self._fail_dispatch(  # type: ignore[attr-defined]
            did, f"start failed: {why}", count=reason != "restarted", reason=reason
        )
        self._close_bot_work(None, "start_failed", did)
        await self._escalate(
            d, "start-failed", None, cause=why, has_output=bool(d["agent_session_id"])
        )
        await self._bounce_unread(did, why)

    async def _saw_start(self, did: str, sid: str, timeout_s: float) -> bool:
        """--timeout-ms: wait for the agent's first hook event. Late is not failed."""
        end = asyncio.get_running_loop().time() + timeout_s
        while True:
            a = self.conn.execute(
                "SELECT state, ended_at FROM agent_sessions WHERE id=?", (sid,)
            ).fetchone()
            if a is None or a["state"] is not None or a["ended_at"] is not None:
                return True
            if asyncio.get_running_loop().time() >= end:
                break
            await asyncio.sleep(min(START_POLL_S, timeout_s))
        d = self._dispatch_row(did)
        if d is not None and d["worker_state"] == WorkerState.READY:
            self._update_worker(did, state=WorkerState.START_UNKNOWN.value)
            self._publish_dispatch(did)
        return False

    def _stop_if_creator_stopped(self, did: str, creator: sqlite3.Row | None) -> None:
        """orca: worker-stop.ts stopHelperAfterStart. The creator's stop could not see this one."""
        if creator is None:
            return
        now = self._dispatch_row(creator["id"])
        if now is not None and now["worker_state"] in (*STOP_REQUESTED, WorkerState.STOPPED):
            self._spawn(self.worker_stop("owner", did))  # type: ignore[attr-defined]

    async def _release_retried(self, dispatch_id: str) -> None:
        """The failed attempt's agent makes way for its retry (retried-worker-terminal-release.ts).
        Best effort: it never blocks or fails the new start."""
        async with self._life_lock(dispatch_id):
            d = self._dispatch_row(dispatch_id)
            if (
                d is not None
                and d["worker_state"] == WorkerState.FAILED
                and not d["keep_open"]
                and self._holds_agent(d)  # type: ignore[attr-defined]
            ):
                await self._close_worker(d)  # type: ignore[attr-defined]

    # ------------------------------------------------------------------ --terminal

    def _terminal_ref(self, value: str) -> Any:
        """`--terminal` names a terminal, or a chat ("chat:<id>")."""
        handle = value if value.startswith(("terminal:", "chat:")) else f"terminal:{value}"
        kind, _, ref = handle.partition(":")
        table = "terminals" if kind == "terminal" else "chat_sessions"
        row = self.conn.execute(f"SELECT 1 FROM {table} WHERE id=?", (ref,)).fetchone()
        if row is None:
            raise _refuse(
                f"No terminal matches --terminal {value}. Nothing was started;", ErrorCode.NOT_FOUND
            )
        return self.ref_for_handle(handle)

    def _check_borrow(
        self, caller: str, p: WorkerStartParams, creator: sqlite3.Row | None, ref: Any
    ) -> sqlite3.Row:
        """Whether that open agent can take new work; returns its agent row. Synchronous."""
        tid = p.terminal_id
        if creator is not None:
            # orca: start/admission/helper-start-scope.ts
            raise _refuse("A worker starts helpers in a new agent; omit --terminal.")
        if ref.handle == caller:
            raise _refuse(
                f"Terminal {tid} is this coordinator's own terminal. Pass --terminal for a different"
                " agent pane, or omit it so worker-start creates one."
            )
        a = self.conn.execute(
            "SELECT * FROM agent_sessions WHERE id=?", (ref.agent_session_id,)
        ).fetchone()
        if p.worktree_id and a is not None and a["worktree_id"] != p.worktree_id:
            raise _refuse(f"Terminal {tid} does not belong to worktree {p.worktree_id}.")
        held = self.worker_dispatch_of(ref.handle)
        if held is not None and self._is_active(held):
            raise _refuse(
                f"Terminal {tid} already has an active dispatch ({held['id']} for task"
                f" {held['task_id']}).",
                ErrorCode.CONFLICT,
            )
        if held is not None and held["release_state"] in ("pending", "unknown"):
            raise _refuse(
                f"Terminal {tid} has a release in progress; wait for cleanup or use another"
                " terminal.",
                ErrorCode.CONFLICT,
            )
        seen = self.backends.of(ref).observe(ref)
        if a is None or seen.liveness == Liveness.EXITED:
            raise _refuse(f"Terminal {tid} is not running a recognized agent.", ErrorCode.BAD_STATE)
        self._refuse_typing_over(f"terminal {tid}", ref)
        if seen.phase in ("starting", "working", "waiting"):
            raise _refuse(
                f"The agent in terminal {tid} is {seen.phase}; start on it once it rests.",
                ErrorCode.CONFLICT,
            )
        return a

    def _refuse_typing_over(self, name: str, ref: Any) -> None:
        """Before anything exists: an open dialog would take the Enter as its answer, and words the
        user typed there would go with the brief (backends/submit.py looks again while it types)."""
        blocked = what_blocks(self, ref.terminal_id or "") if ref.mode == "terminal" else None
        if blocked is not None:
            raise _refuse(
                f"The agent of {name} cannot take it now: {blocked.words}. Clear that where it runs,"
                " then try again.",
                ErrorCode.CONFLICT,
            )

    async def _start_in_terminal(
        self,
        caller: str,
        p: WorkerStartParams,
        creator: sqlite3.Row | None,
        claim: Any,
        bot_ctx: Any,
        for_message: str | None,
        warnings: list[str],
    ) -> WorkerStarted:
        """Give the Task to an agent that is already open. pepo never closes it, not even when pepo
        started it once: its earlier Dispatch hands it on (docs/07 section 4)."""
        ref = self._terminal_ref(p.terminal_id or "")
        self._check_borrow(caller, p, creator, ref)
        held = self.worker_dispatch_of(ref.handle)
        lock = self._life_lock(held["id"]) if held is not None else asyncio.Lock()
        async with lock:
            # a close, a follow-up or a turn may have come first
            a = self._check_borrow(caller, p, creator, ref)
            held = self.worker_dispatch_of(ref.handle)
            run_created, task = False, None
            if p.task_id:
                claim = self.claim_task_start(p.task_id, p.retry_of)  # type: ignore[attr-defined]
                task = claim.task
            else:
                run_id = self._start_run(caller, p, creator)
                if run_id is None:
                    first = (p.title or p.spec or "").strip().splitlines()[0][:200]
                    run_id = self.create_run(first, caller).id  # type: ignore[attr-defined]
                    run_created = True
                task = self.create_task(  # type: ignore[attr-defined]
                    run_id=run_id,
                    spec=p.spec,
                    title=p.title,
                    deps=p.deps,
                    parent_id=p.parent_id,
                    created_by=caller,
                )
            was = self._options(held)
            keep = p.keep_open if p.keep_open is not None else bool(held and held["keep_open"])
            options = {
                "agent": a["agent"],
                "mode": a["mode"],
                "model": was.get("model"),
                "effort": was.get("effort"),
                "permission_mode": was.get("permission_mode"),
                "worktree": "existing",
                "worker": self._worker_key(held["id"]) if held is not None else None,
                "kept_by": (was.get("kept_by") or "coordinator") if keep else None,
                "for_message": for_message,
            }
            if options["worker"] is None:
                del options["worker"]
            did = self._insert_dispatch(
                task,
                caller,
                options,
                creator=creator,
                worktree_id=a["worktree_id"],
                keep_open=keep,
                failures=claim.failures if claim is not None else 0,
                retry_of=claim.retry_of if claim is not None else None,
                owns=False,
                agent=a,
                handle=ref.handle,
            )
            if held is not None:
                self._hand_on(held)
            self._record_bot_work(bot_ctx, did, a["worktree_id"], p.item)
            self._link_item(bot_ctx, did, p.item)
            brief = self._brief_text(
                task,
                did,
                chat=a["mode"] == "chat",
                unread=bool(self._unread(self._dispatch_row(did), ("status", "dispatch"))),  # type: ignore[arg-type]
            )
            try:
                await self._give_brief(did, brief, task)
            except Exception as e:
                await self._fail_start(did, e)
                raise
        warnings += self._agent_warnings(did, a["agent"], a["mode"])
        return self._started(did, run_created=run_created, warnings=warnings)

    def _hand_on(self, d: sqlite3.Row) -> None:
        """The worker's newer Dispatch has its agent: this one never closes it any more."""
        self._cancel_clock(d["id"])  # type: ignore[attr-defined]
        if d["supervised"]:
            self._update_worker(d["id"], owns_terminal=0, auto_close_at=None, release_state=None)
            self._close_bot_work(None, "superseded", d["id"])
            self._publish_dispatch(d["id"])

    async def _give_brief(self, did: str, brief: str, task: Task) -> None:
        """Hand a Dispatch to the open agent it was inserted for."""
        ref = self.ref_for_dispatch(did)
        assert ref is not None
        display = text.brief_display(task.title, task.spec)

        def still_wanted() -> None:
            d = self._dispatch_row(did)
            if d is None or d["worker_state"] != WorkerState.STARTING:
                state = d["worker_state"] if d is not None else "gone"
                raise RpcError(
                    ErrorCode.CONFLICT, f"Dispatch {did} was {state} before its brief went in."
                )

        await self.backends.of(ref).give_brief(  # type: ignore[attr-defined]
            ref, brief, display, still_wanted
        )
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE dispatch_contexts SET status='dispatched', updated_at=?"
                " WHERE id=? AND status='pending'",
                (now_ms(), did),
            )
            c.execute(
                "UPDATE worker_dispatches SET state='ready', updated_at=?"
                " WHERE dispatch_id=? AND state='starting'",
                (now_ms(), did),
            )
        self._publish_dispatch(did)
        self.hook_chat()  # type: ignore[attr-defined]

    # ------------------------------------------------------------------ bots and items

    @staticmethod
    def _parent_id(parent: sqlite3.Row | None, bot_ctx: Any) -> str | None:
        """The coordinator the worker nests under: the caller's agent session, or for a bot chat
        the chat session (lane F's bot tree groups workers by it)."""
        if parent is not None:
            return parent["id"]
        if bot_ctx:
            return bot_ctx[1].chat_session_id
        return None

    def _link_item(self, bot_ctx: Any, dispatch_id: str, item: int | None) -> None:
        """`worker-start --item N`: link the dispatch to the item (orca bot-items-writes.ts:142)."""
        if item is None or not self.daemon.has_service("items"):
            return
        bot_id = bc_id = None
        if bot_ctx:
            bot_id, bc_id = bot_ctx[0].id, bot_ctx[1].id
        uid = self._item_uid(bot_ctx, item)
        if uid is None:
            return
        try:
            self.daemon.service("items").link_started_worker(uid, dispatch_id, bot_id, bc_id)
        except Exception:  # the worker runs anyway; the link is a convenience
            log.exception("linking dispatch %s to item %s failed", dispatch_id, item)

    def _item_uid(self, bot_ctx: Any, item: int) -> str | None:
        sql, args = "SELECT uid FROM bot_items WHERE number=?", [item]
        if bot_ctx:
            sql += " AND owner_bot_id=?"
            args.append(bot_ctx[0].id)
        row = self.conn.execute(sql, args).fetchone()
        return row[0] if row is not None else None

    def _record_bot_work(
        self, bot_ctx: Any, dispatch_id: str, worktree_id: str, item: int | None
    ) -> str | None:
        """Lane F's sidebar shows open bot_work rows as workers under the bot."""
        if not bot_ctx:
            return None
        bot, bc = bot_ctx
        item_uid = self._item_uid(bot_ctx, item) if item is not None else None
        bwid = new_id("bot_work")
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT INTO bot_work(id, bot_id, bot_chat_id, item_uid, dispatch_id, worktree_id,"
                " created_at) VALUES (?,?,?,?,?,?,?)",
                (bwid, bot.id, bc.id, item_uid, dispatch_id, worktree_id, now_ms()),
            )
        return bwid

    def _close_bot_work(self, bot_work_id: str | None, reason: str, dispatch_id: str = "") -> None:
        with self.daemon.store.tx() as c:
            if bot_work_id:
                c.execute(
                    "UPDATE bot_work SET state='closed', close_reason=?, closed_at=? WHERE id=?",
                    (reason, now_ms(), bot_work_id),
                )
            elif dispatch_id:
                c.execute(
                    "UPDATE bot_work SET state='closed', close_reason=?, closed_at=?"
                    " WHERE dispatch_id=? AND state='open'",
                    (reason, now_ms(), dispatch_id),
                )
