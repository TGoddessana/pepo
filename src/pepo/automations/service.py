"""service('automations'): the scheduler, event starts, and the runs themselves.

One asyncio task ticks every TICK_MS (env PEPO_AUTOMATION_TICK_MS). A tick
(tmp/orca/src/main/automations/automation-due-runs.ts:15-68, automation-trigger-runs.ts:54-100):
- a wait (`once`): removed once its run finished; retried with backoff after a failed start; run
  at its deadline; with no deadline, ended unrun at its expiry (contracts/automations.py);
- a schedule whose next_run_at came: every slot from next_run_at to now is counted. The newest
  runs when it is at most missed_run_grace_minutes old (plus orca's 2 minute late-start
  tolerance, LATE_START_TOLERANCE_MS); the others become one skipped_missed row
  (occurrence_count = how many). next_run_at moves to the first slot after now;
- then every tick listener (Look around, Tidy up) gets fn(now).
Event rules start runs from on_event (no precheck; orca runs prechecks before scheduled runs only,
tmp/orca/src/cli/specs/automations.ts:72-74). Run now skips the precheck too.

A run: pending -> (precheck) -> dispatching -> dispatched -> completed, with skipped_* and
dispatch_failed on the way (contracts RUN_TRANSITIONS).

Bot runs (tmp/orca/src/main/automations/bot-automation-launch.ts:161-354): runs_in "new" opens a
bot chat of kind "automation"; "chat" continues the given chat or the Home Chat. The prompt goes
through BotService.wake as "automation: <name>", so it waits behind a running turn like any
message. The run completes when *its* turn ends: the turn that took its message, found from the
chat's own events (user_message -> turn_started), never another turn that happened to end in
the same chat (orca: "never by marking a turn that may be another's", bot-automation-launch.ts
:198-199). The result (ChatService.last_turn_text) is then delivered as results_to says
(tmp/orca/src/main/bots/bot-run-results.ts:147-264). Results to the Home Chat from a run in its
own chat start a turn there only with let_bot_react; by default (v2.5, as orca) they are notes the
bot reads with the owner's next message, and a run that couldn't finish leaves one too
(pepo.chat.notes, tmp/orca/src/main/bots/bot-run-result-note.ts).

Project runs launch an agent (AgentService.launch) in the worktree, or a new one per run, and
complete when that agent session ends or reaches done (agent.status).

After a daemon restart no chat turn is alive (ChatService.recover ends them), so runs left
pending / dispatching / dispatched are closed from what the chat shows; terminal agents outlive
the daemon, so dispatched project runs keep listening.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import signal
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pepo.bots.activity import record as record_activity
from pepo.bots.display import pepo_display
from pepo.chat import notes
from pepo.contracts.automations import (
    ENV_TICK_MS,
    MINUTE_MS,
    TICK_MS,
    Automation,
    AutomationRun,
    RunStatus,
    is_final,
    once_due_at,
)
from pepo.contracts.connectors import ConnectorEvent, Place, redact
from pepo.contracts.ids import now_ms
from pepo.contracts.paths import ENV_CALLER, ENV_CALLER_TOKEN
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import DaemonContext
from pepo.contracts.status import TurnOutcome

from . import once as once_rules
from . import schedule as sch
from .prompt import author_of, run_prompt
from .store import AutomationStore
from .triggers import event_key, matches

log = logging.getLogger("pepo.automations")

PRECHECK_TAIL = 2_000
ERROR_MAX = 2_000
# A run is missed only when it is more than grace + this late: a tick (every TICK_MS) always takes
# a slot a little after it. tmp/orca/src/main/automations/dispatch/dispatch-refusal.ts:145-158
LATE_START_TOLERANCE_MS = 2 * MINUTE_MS


def takes_note(a: Automation) -> bool:
    """A run in its own chat whose result goes to the Home Chat leaves a note there, unless the
    bot is to react to it. # tmp/orca/src/main/bots/bot-run-result-note.ts:31-36"""
    bt = a.bot
    return (
        bt is not None
        and bt.results_to.kind == "chat"
        and bt.runs_in == "new"
        and not bt.let_bot_react
    )


def beyond_grace(a: Automation, scheduled_for: int, now: int) -> bool:
    return now - scheduled_for > a.missed_run_grace_minutes * MINUTE_MS + LATE_START_TOLERANCE_MS


# tmp/orca/src/main/bots/bot-run-results.ts:120-145 (COPY), in pepo's words
COPY = {
    "failed": "The bot's turn ended without finishing ({outcome}).",
    "chat_result": 'Result of "{name}":\n\n{message}',
    "chat_result_failed": '"{name}" couldn\'t finish:\n\n{message}',
    "connectors_off": "Connectors are not running, so the result wasn't posted.",
    "post_failed": "The result couldn't be posted: {why}",
    "chat_failed": "The result couldn't be sent to the bot's Home Chat.",
    "not_in_thread": (
        "This run did not come from an event in a thread, so the result stayed in its chat."
    ),
    "no_linear": "The bot has no Linear connector, so the result wasn't posted.",
    "dropped": "The run's message was dropped when its chat was stopped.",
    "restart_pending": "pepo restarted before this run started.",
    "restart_starting": "pepo restarted while this run was starting.",
    "restart_unanswered": "pepo restarted before the bot answered this run.",
    "canceled": "Canceled by the owner.",
    "missed": "pepo was not running at {n} scheduled time(s).",
}

# tmp/orca/src/shared/bot-quiet-result.ts:3-15
_QUIET = re.compile(r"^[`*_]*NO_REPLY(?:[`*.!_]*|[^\s_]\S{0,15})$")


def quiet_result(message: str | None) -> str | None:
    """None for an empty or NO_REPLY result: there is nothing to deliver."""
    if not message or not message.strip():
        return None
    m = message.strip()
    return None if _QUIET.match(m) else m


def _err(text: str) -> str:
    return redact(text)[:ERROR_MAX]


def tick_ms() -> int:
    try:
        v = int(os.environ.get(ENV_TICK_MS, ""))
    except ValueError:
        return TICK_MS
    return max(10, v)


@dataclass
class _Watch:
    """A dispatched bot run waiting for the turn that takes its message."""

    run_id: str
    chat_session_id: str
    after_seq: int  # the chat's last event before the message was handed over
    author: str
    text: str


# ------------------------------------------------------------------ which turn is ours


def turn_of(
    conn: Any, chat_id: str, after_seq: int, author: str, text: str | None
) -> dict[str, Any]:
    """Where the message an automation sent stands in its chat:
    state "absent" (not in the chat yet) | "waiting" (queued) | "dropped" | "running" |
    "ended" (its turn finished and is the chat's newest) | "passed" (finished, newer turns since).
    For ended / passed: outcome and the turn's last assistant text (not bot.reply notes).

    Turns take messages in order. A message sent while a turn ran is marked queued; then the
    queued messages before it, since that turn started, go first."""
    rows = conn.execute(
        "SELECT seq, kind, data FROM chat_events WHERE chat_id=? AND seq>? AND kind IN "
        "('user_message','turn_started','turn_finished','assistant_text','system') ORDER BY seq",
        (chat_id, after_seq),
    ).fetchall()
    evs = [(r["seq"], r["kind"], json.loads(r["data"])) for r in rows]
    mine = next(
        (
            (s, d)
            for s, k, d in evs
            if k == "user_message"
            and d.get("author") == author
            and (text is None or d.get("text") == text)
        ),
        None,
    )
    if mine is None:
        return {"state": "absent"}
    u, ud = mine
    ahead = 0
    if ud.get("queued"):
        r = conn.execute(
            "SELECT MAX(seq) FROM chat_events WHERE chat_id=? AND kind='turn_started' AND seq<?",
            (chat_id, u),
        ).fetchone()
        last_start = r[0] or 0
        for qr in conn.execute(
            "SELECT data FROM chat_events WHERE chat_id=? AND kind='user_message' AND seq>? "
            "AND seq<?",
            (chat_id, last_start, u),
        ).fetchall():
            if json.loads(qr["data"]).get("queued"):
                ahead += 1
    starts = [s for s, k, _ in evs if k == "turn_started" and s > u]
    if len(starts) <= ahead:
        dropped = any(k == "system" and d.get("dropped") for s, k, d in evs if s > u)
        return {"state": "dropped" if dropped else "waiting"}
    start = starts[ahead]
    finish = next(((s, d) for s, k, d in evs if k == "turn_finished" and s > start), None)
    if finish is None:
        return {"state": "running"}
    fin_seq, fin = finish
    text_out = None
    for s, k, d in evs:
        if start < s < fin_seq and k == "assistant_text" and d.get("via") != "bot.reply":
            if (d.get("text") or "").strip():
                text_out = d["text"]
    newest = starts[-1] == start
    return {
        "state": "ended" if newest else "passed",
        "outcome": fin.get("outcome", TurnOutcome.SUCCESS.value),
        "error": fin.get("error"),
        "text": text_out,
        "finish_seq": fin_seq,
    }


def _max_seq(conn: Any, chat_id: str) -> int:
    r = conn.execute("SELECT MAX(seq) FROM chat_events WHERE chat_id=?", (chat_id,)).fetchone()
    return int(r[0] or 0)


# ------------------------------------------------------------------ precheck


async def run_precheck(command: str, timeout_s: int, cwd: str) -> tuple[bool, str]:
    """(ok, output tail). Non-zero exit, a timeout or a failure to start is not ok.
    tmp/orca/src/shared/automations/launch/automation-precheck.ts:4-5 (timeouts)"""
    env = {k: v for k, v in os.environ.items() if k not in (ENV_CALLER, ENV_CALLER_TOKEN)}
    try:
        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as e:
        return False, _err(f"precheck could not start: {e}")
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout_s)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            await proc.wait()
        return False, f"precheck timed out after {timeout_s}s"
    except asyncio.CancelledError:
        # Shutdown (or a removed automation) cancels the run: the command is in its own session,
        # so nothing else would stop it before its timeout.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        raise
    tail = redact(out.decode(errors="replace"))[-PRECHECK_TAIL:].strip()
    if proc.returncode != 0:
        msg = f"precheck exited {proc.returncode}"
        return False, f"{msg}: {tail}" if tail else msg
    return True, tail


def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return (s or "automation")[:40]


class AutomationManager:
    """Implements contracts.connectors.AutomationService (on_event, add_tick_listener, tick)."""

    def __init__(self, daemon: DaemonContext):
        self.daemon = daemon
        self.store = AutomationStore(daemon)
        self._tick_listeners: list[Callable[[int], Awaitable[None] | None]] = []
        self._tasks: set[asyncio.Task[Any]] = set()
        self._loop_task: asyncio.Task[None] | None = None
        self._tick_lock = asyncio.Lock()
        self._watches: dict[str, _Watch] = {}
        self._early: dict[str, tuple[str, str | None, str | None]] = {}
        self._agent_runs: dict[str, str] = {}  # agent session id -> run id
        self._hooked: Any = None
        self._closing = False
        self._pending_deliveries: list[tuple[Automation, AutomationRun, str]] = []

    # ------------------------------------------------------------------ lifecycle

    async def start(self, *, loop: bool = True) -> None:
        self.daemon.add_listener(["agent.status"], self._on_agent_status)
        self._hook_chat()
        self.recover()
        if self._pending_deliveries:
            self._spawn(self.deliver_recovered())
        if loop:
            self._loop_task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self) -> None:
        self._closing = True
        if self._loop_task is not None:
            self._loop_task.cancel()
            with contextlib.suppress(BaseException):
                await self._loop_task
        for t in list(self._tasks):
            t.cancel()
        for t in list(self._tasks):
            with contextlib.suppress(BaseException):
                await t

    async def _loop(self) -> None:
        while not self._closing:
            await asyncio.sleep(tick_ms() / 1000)
            try:
                await self.tick(wait=False)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("automation tick failed")

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("automation task failed", exc_info=task.exception())

    async def settle(self, timeout: float = 10.0) -> None:
        """Wait for runs being started and results being delivered (tests)."""
        end = asyncio.get_running_loop().time() + timeout
        while self._tasks:
            left = end - asyncio.get_running_loop().time()
            if left <= 0:
                raise TimeoutError("automation tasks did not settle")
            await asyncio.wait(list(self._tasks), timeout=left)

    # ------------------------------------------------------------------ services

    def _svc(self, name: str) -> Any | None:
        return self.daemon.service(name) if self.daemon.has_service(name) else None

    def _hook_chat(self) -> Any | None:
        chat = self._svc("chat")
        if chat is not None and self._hooked is not chat:
            chat.on_turn_end(self._on_turn_end)
            self._hooked = chat
        return chat

    # ------------------------------------------------------------------ AutomationService

    def add_tick_listener(self, fn: Callable[[int], Awaitable[None] | None]) -> None:
        if fn not in self._tick_listeners:
            self._tick_listeners.append(fn)

    async def tick(self, now: int | None = None, *, wait: bool = True) -> None:
        now = now_ms() if now is None else now
        async with self._tick_lock:
            started: list[asyncio.Task[Any]] = []
            for a in self.store.list(include_disabled=False):
                try:
                    if a.once is not None:
                        started += self._due_wait(a, now)
                    elif a.next_run_at is not None and a.next_run_at <= now:
                        started += self._due_schedule(a, now)
                except Exception:
                    log.exception("automation %s could not be evaluated", a.id)
        for fn in list(self._tick_listeners):
            try:
                r = fn(now)
                if asyncio.iscoroutine(r):
                    started.append(self._spawn(r))
            except Exception:
                log.exception("tick listener failed")
        if wait and started:
            await asyncio.gather(*started, return_exceptions=True)

    def on_event(self, ev: ConnectorEvent) -> None:
        """Start every enabled automation of the event's bot whose rule matches. Dedupe on the
        source's key; a run beyond grace is recorded skipped_missed
        (tmp/orca/src/main/automations/automation-trigger-runs.ts:162-242)."""
        now = now_ms()
        dumped = ev.model_dump(mode="json")
        key = event_key(ev)
        for a in self.store.list(include_disabled=False):
            if a.bot is None or a.bot.bot_id != ev.bot_id or not a.on:
                continue
            if not any(matches(tr, ev) for tr in a.on):
                continue
            if ev.at < a.created_at:  # a late resend from before it existed
                continue
            runs = self.store.runs_of(a.id)
            if a.once is not None and (
                once_rules.claimed(runs) or once_rules.has_retryable_failure(runs)
            ):
                continue
            if any(r.event and event_key(r.event) == key for r in runs):
                continue
            if beyond_grace(a, ev.at, now):
                self.store.create_run(
                    a.id,
                    scheduled_for=ev.at,
                    trigger="event",
                    event=dumped,
                    status=RunStatus.SKIPPED_MISSED,
                    error=COPY["missed"].format(n=1),
                )
                continue
            run = self.store.create_run(a.id, scheduled_for=ev.at, trigger="event", event=dumped)
            self._spawn(self.launch(a.id, run.id, precheck=False))

    # ------------------------------------------------------------------ due

    def _due_schedule(self, a: Automation, now: int) -> list[asyncio.Task[Any]]:
        s = sch.schedule_of(rrule=a.rrule, cron=a.cron, dtstart=a.dtstart, timezone=a.timezone)
        if s is None or a.next_run_at is None:
            self.store.set_times(a.id, next_run_at=None)
            return []
        count, oldest, newest = s.slots(a.next_run_at, now)
        next_at = s.next_after(now)
        if count == 0 or newest is None:
            self.store.set_times(a.id, next_run_at=next_at)
            return []
        runs_newest = not beyond_grace(a, newest, now)
        skipped = count - 1 if runs_newest else count
        if skipped > 0:
            self.store.create_run(
                a.id,
                scheduled_for=oldest if oldest is not None else newest,
                trigger="scheduled",
                status=RunStatus.SKIPPED_MISSED,
                error=COPY["missed"].format(n=skipped),
                occurrence_count=skipped,
            )
        self.store.set_times(a.id, next_run_at=next_at)
        if not runs_newest:
            return []
        run = self.store.create_run(a.id, scheduled_for=newest, trigger="scheduled")
        return [self._spawn(self.launch(a.id, run.id, precheck=True))]

    def _due_wait(self, a: Automation, now: int) -> list[asyncio.Task[Any]]:
        """tmp/orca/src/main/automations/automation-due-runs.ts:88-220"""
        runs = self.store.runs_of(a.id)
        in_flight = any(r.status in (RunStatus.PENDING, RunStatus.DISPATCHING) for r in runs)
        if not in_flight and once_rules.finished(runs):
            self.store.remove(a.id)
            return []
        if in_flight:
            return []
        rs = once_rules.retry_state(runs, now)
        if rs.kind in ("claimed", "waiting", "exhausted"):
            return []
        due = once_due_at(a.once, a.created_at)
        if rs.kind == "none" and (due is None or due > now):
            return []
        if rs.kind == "none" and a.once is not None and a.once.by is None:
            self.store.remove(a.id)  # expired: nothing it waited for came
            return []
        if rs.kind == "retry":
            run = self.store.create_run(
                a.id,
                scheduled_for=rs.scheduled_for if rs.scheduled_for is not None else now,
                trigger=rs.trigger,
                event=rs.event,
            )
        else:
            assert due is not None
            run = self.store.create_run(a.id, scheduled_for=due, trigger="scheduled")
        return [self._spawn(self.launch(a.id, run.id, precheck=run.trigger == "scheduled"))]

    # ------------------------------------------------------------------ run now / cancel

    async def run_now(self, automation_id: str) -> AutomationRun:
        a = self.store.get(automation_id)
        run = self.store.create_run(a.id, scheduled_for=now_ms(), trigger="manual")
        await self.launch(a.id, run.id, precheck=False)
        return self.store.run(run.id)

    def cancel_run(self, run_id: str) -> AutomationRun:
        """Marks a started run failed so it no longer counts as running; it does not stop the
        agent (tmp/orca/src/cli/specs/automations.ts:216)."""
        run = self.store.run(run_id)
        if is_final(run.status):
            return run
        if run.status == RunStatus.DISPATCHING:
            raise RpcError(
                ErrorCode.BAD_STATE, "that run is still starting; cancel it once it has started"
            )
        self._watches.pop(run_id, None)
        self._agent_runs = {k: v for k, v in self._agent_runs.items() if v != run_id}
        if run.status == RunStatus.PENDING:
            return self.store.move(run_id, RunStatus.SKIPPED_UNAVAILABLE, error=COPY["canceled"])
        return self.store.move(
            run_id, RunStatus.DISPATCH_FAILED, error=COPY["canceled"], completed_at=now_ms()
        )

    def remove(self, automation_id: str) -> Automation:
        a = self.store.get(automation_id)
        for r in self.store.runs_of(a.id):
            self._watches.pop(r.id, None)
        self.store.remove(a.id)
        return a

    # ------------------------------------------------------------------ launch

    def _refusal(self, a: Automation) -> str | None:
        """Why the target cannot take a run now (skipped_unavailable), or None."""
        if a.bot is not None:
            bots = self._svc("bots")
            if bots is None:
                return "Bots are not running."
            try:
                bot = bots.get_bot(a.bot.bot_id)
            except RpcError:
                return "The bot is gone."
            if bot.paused:
                return f"{bot.name} is paused."
            return None
        assert a.project is not None
        ws, agents = self._svc("workspace"), self._svc("agents")
        if ws is None or agents is None:
            return "Workspaces or agents are not running."
        try:
            ws.get_project(a.project.project_id)
        except Exception:
            return "The project is gone."
        if a.project.workspace_mode == "existing":
            try:
                wt = ws.get_worktree(a.project.worktree_id or "")
            except Exception:
                return "The worktree is gone."
            if getattr(wt, "archived_at", None):
                return "The worktree is archived."
        return None

    def _precheck_cwd(self, a: Automation) -> str:
        if a.bot is not None:
            bot = self.daemon.service("bots").get_bot(a.bot.bot_id)
            folder = self.daemon.paths.bot_home(bot.folder)
            folder.mkdir(parents=True, exist_ok=True)
            return str(folder)
        assert a.project is not None
        ws = self.daemon.service("workspace")
        if a.project.workspace_mode == "existing" and a.project.worktree_id:
            return str(ws.get_worktree(a.project.worktree_id).path)
        return str(ws.get_project(a.project.project_id).path)

    async def launch(self, automation_id: str, run_id: str, *, precheck: bool) -> None:
        a = self.store.find(automation_id)
        run = self.store.find_run(run_id)
        if a is None or run is None or run.status != RunStatus.PENDING:
            return
        try:
            why = self._refusal(a)
            if why:
                self.store.move(run_id, RunStatus.SKIPPED_UNAVAILABLE, error=why)
                return
            if precheck and a.precheck is not None:
                ok, tail = await run_precheck(
                    a.precheck.command, a.precheck.timeout_s, self._precheck_cwd(a)
                )
                if not ok:
                    self.store.move(run_id, RunStatus.SKIPPED_PRECHECK, error=_err(tail))
                    return
            self.store.move(run_id, RunStatus.DISPATCHING, started_at=now_ms())
            if a.bot is not None:
                await self._dispatch_bot(a, run_id)
            else:
                await self._dispatch_project(a, run_id)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("automation run %s failed to start", run_id, exc_info=True)
            cur = self.store.find_run(run_id)
            if cur is not None and cur.status == RunStatus.DISPATCHING:
                self.store.move(
                    run_id,
                    RunStatus.DISPATCH_FAILED,
                    error=_err(getattr(e, "message", None) or str(e) or type(e).__name__),
                    retryable_start_failure=not isinstance(e, RpcError)
                    or e.code != ErrorCode.REFUSED,
                    completed_at=now_ms(),
                )
            elif cur is not None and cur.status == RunStatus.PENDING:
                self.store.move(run_id, RunStatus.SKIPPED_UNAVAILABLE, error=_err(str(e)))
        finally:
            self._after_final(automation_id)

    async def _dispatch_bot(self, a: Automation, run_id: str) -> None:
        assert a.bot is not None
        bots = self.daemon.service("bots")
        chat = self._hook_chat()
        run = self.store.run(run_id)
        bt = a.bot
        if bt.runs_in == "new":
            bc = await bots.ensure_chat(bt.bot_id, kind="automation", title=a.name)
        elif bt.chat_id:
            r = self.daemon.store.conn.execute(
                "SELECT * FROM bot_chats WHERE id=?", (bt.chat_id,)
            ).fetchone()
            if r is None:
                raise RpcError(ErrorCode.NOT_FOUND, "the chat this automation runs in is gone")
            bc = _Row(r)
        else:
            bc = await bots.ensure_chat(bt.bot_id)
        cs = bc.chat_session_id
        text = run_prompt(a, run)
        author = author_of(a)
        after = _max_seq(self.daemon.store.conn, cs)
        self._watches[run_id] = _Watch(run_id, cs, after, author, text)
        try:
            await bots.wake(
                bt.bot_id,
                text,
                bot_chat_id=bc.id,
                author=author,
                display=pepo_display("automation", a.name, a.prompt),
            )
        except BaseException:
            self._watches.pop(run_id, None)
            with self.daemon.store.tx() as c:
                c.execute(
                    "UPDATE automation_runs SET bot_chat_id=?, chat_session_id=? WHERE id=?",
                    (bc.id, cs, run_id),
                )
            raise
        at = now_ms()
        self.store.move(
            run_id, RunStatus.DISPATCHED, dispatched_at=at, bot_chat_id=bc.id, chat_session_id=cs
        )
        self.store.set_times(a.id, next_run_at=self._next_of(a.id), last_run_at=at)
        early = self._early.pop(run_id, None)
        if early is not None:
            await self._finish_bot(run_id, *early)
        elif chat is None:
            log.warning("no chat service: run %s cannot see its turn end", run_id)

    def _next_of(self, automation_id: str) -> int | None:
        a = self.store.find(automation_id)
        return a.next_run_at if a else None

    async def _dispatch_project(self, a: Automation, run_id: str) -> None:
        assert a.project is not None
        pt = a.project
        ws = self.daemon.service("workspace")
        agents = self.daemon.service("agents")
        if pt.workspace_mode == "existing" and pt.worktree_id:
            wt_id = pt.worktree_id
        else:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            wt = await ws.create_worktree(
                project_id=pt.project_id,
                name=f"{_slug(a.name)}-{stamp}",
                base=pt.base_branch,
                comment=f"automation: {a.name}",
            )
            wt_id = wt.id
            with self.daemon.store.tx() as c:
                c.execute("UPDATE automation_runs SET worktree_id=? WHERE id=?", (wt_id, run_id))
        ag = await agents.launch(
            worktree_id=wt_id, agent=pt.agent, prompt=a.prompt, mode=pt.mode, model=pt.model
        )
        self._agent_runs[ag.id] = run_id
        at = now_ms()
        self.store.move(
            run_id,
            RunStatus.DISPATCHED,
            dispatched_at=at,
            agent_session_id=ag.id,
            worktree_id=wt_id,
            chat_session_id=getattr(ag, "chat_session_id", None),
        )
        self.store.set_times(a.id, next_run_at=self._next_of(a.id), last_run_at=at)
        if getattr(ag, "ended_at", None) or str(getattr(ag, "state", "") or "") == "done":
            await self._finish_project(run_id, ag.model_dump(mode="json"))

    # ------------------------------------------------------------------ ends

    def _on_turn_end(self, chat_id: str, outcome: str) -> None:
        """Sync on purpose: ChatService calls it before the chat's next turn starts, so the
        events and last_turn_text still describe the turn that ended."""
        watches = [w for w in self._watches.values() if w.chat_session_id == chat_id]
        if not watches:
            return
        chat = self._svc("chat")
        conn = self.daemon.store.conn
        for w in watches:
            st = turn_of(conn, chat_id, w.after_seq, w.author, w.text)
            if st["state"] == "dropped":
                self._watches.pop(w.run_id, None)
                self._spawn(self._finish_bot(w.run_id, "dropped", None, COPY["dropped"]))
                continue
            if st["state"] not in ("ended", "passed"):
                continue
            self._watches.pop(w.run_id, None)
            text = st.get("text")
            if st["state"] == "ended" and chat is not None:
                with contextlib.suppress(Exception):
                    text = chat.last_turn_text(chat_id)
            self._spawn(self._finish_bot(w.run_id, str(st["outcome"]), text, st.get("error")))

    async def _finish_bot(
        self, run_id: str, outcome: str, text: str | None, error: str | None = None
    ) -> None:
        run = self.store.find_run(run_id)
        if run is None or is_final(run.status):
            return
        if run.status == RunStatus.DISPATCHING:
            self._early[run_id] = (outcome, text, error)
            return
        if run.status != RunStatus.DISPATCHED:
            return
        try:
            if outcome != TurnOutcome.SUCCESS.value:
                msg = (
                    error
                    if outcome == "dropped" and error
                    else COPY["failed"].format(outcome=outcome)
                )
                if error and outcome != "dropped":
                    msg = f"{msg} {error}"
                run = self.store.move(
                    run_id, RunStatus.DISPATCH_FAILED, error=_err(msg), completed_at=now_ms()
                )
                a = self.store.find(run.automation_id)
                self._record_done(a, run, False)
                if a is not None and takes_note(a):
                    # tmp/orca/src/main/bots/bot-run-results.ts:172 (a note says it couldn't
                    # finish; failing to leave it changes nothing about the run)
                    try:
                        await self._leave_note(
                            a, run, "could_not_finish", (text or "").strip() or msg
                        )
                    except Exception:
                        log.warning("could not leave a run's note in the Home Chat", exc_info=True)
                return
            message = quiet_result(text)
            run = self.store.move(
                run_id, RunStatus.COMPLETED, result_text=message, completed_at=now_ms()
            )
            a = self.store.find(run.automation_id)
            self._record_done(a, run, True)
            if a is not None and message:
                why = await self.deliver(a, run, message)
                if why:
                    self.store.update_run(run_id, error=_err(why))
        finally:
            self._after_final(run.automation_id)

    def _record_done(self, a: Automation | None, run: AutomationRun, ok: bool) -> None:
        """v2.6: a bot automation run ended (bot_activity "automation_done")."""
        if a is None or a.bot is None:
            return
        record_activity(
            self.daemon,
            a.bot.bot_id,
            "automation_done",
            title=a.name,
            ok=ok,
            ref=run.id,
            bot_chat_id=run.bot_chat_id,
        )

    def _on_agent_status(self, topic: str, data: Any) -> None:
        agent = (data or {}).get("agent") or {}
        run_id = self._agent_runs.get(agent.get("id", ""))
        if run_id is None:
            return
        if agent.get("ended_at") or agent.get("state") == "done":
            self._agent_runs.pop(agent["id"], None)
            self._spawn(self._finish_project(run_id, agent))

    async def _finish_project(self, run_id: str, agent: dict[str, Any]) -> None:
        self._agent_runs.pop(agent.get("id", ""), None)
        run = self.store.find_run(run_id)
        if run is None or run.status != RunStatus.DISPATCHED:
            return
        self.store.move(
            run_id,
            RunStatus.COMPLETED,
            result_text=agent.get("last_text"),
            completed_at=now_ms(),
        )
        self._after_final(run.automation_id)

    def _after_final(self, automation_id: str) -> None:
        """A wait goes once its one run finished (automation-due-runs.ts:88-113)."""
        a = self.store.find(automation_id)
        if a is None or a.once is None:
            return
        runs = self.store.runs_of(a.id)
        if any(r.status in (RunStatus.PENDING, RunStatus.DISPATCHING) for r in runs):
            return
        if once_rules.finished(runs):
            self.store.remove(a.id)

    # ------------------------------------------------------------------ results

    async def _leave_note(
        self, a: Automation, run: AutomationRun, outcome: notes.Outcome, result: str
    ) -> None:
        """The result as a note in the bot's Home Chat: the owner sees it; the bot reads it only
        with the owner's next message there (pepo.chat.notes).
        tmp/orca/src/main/bots/bot-run-result-note.ts:38-59"""
        assert a.bot is not None
        home = await self.daemon.service("bots").ensure_chat(a.bot.bot_id)
        key = "chat_result" if outcome == "finished" else "chat_result_failed"
        self.daemon.service("chat").append_event(
            home.chat_session_id,
            "system",
            notes.note_event(
                automation_id=a.id,
                automation_name=a.name,
                run_id=run.id,
                outcome=outcome,
                result=result,
                text=COPY[key].format(name=a.name, message=notes.clip(result, notes.RESULT_MAX)),
                at=now_ms(),
            ),
        )

    async def deliver(self, a: Automation, run: AutomationRun, message: str) -> str | None:
        """Send a finished bot run's result where results_to says. Returns why it was not
        delivered (kept in the run's error; the run stays completed), or None.
        tmp/orca/src/main/bots/bot-run-results.ts:148-264"""
        if a.bot is None:
            return None
        bt, rt = a.bot, a.bot.results_to
        if rt.kind == "none":
            return None
        if rt.kind == "chat":
            if bt.runs_in == "chat":
                return None  # it ran in the chat; the result is already there
            try:
                if takes_note(a):
                    await self._leave_note(a, run, "finished", message)
                else:
                    text = COPY["chat_result"].format(name=a.name, message=message)
                    await self.daemon.service("bots").wake(
                        bt.bot_id,
                        text,
                        author=author_of(a),
                        display=pepo_display(
                            "automation",
                            a.name,
                            COPY["chat_result"].format(name=a.name, message=message),
                        ),
                    )
            except Exception:
                log.warning("could not send a run result to the Home Chat", exc_info=True)
                return COPY["chat_failed"]
            return None
        hub = self._svc("connectors")
        if rt.kind == "thread":
            ev = ConnectorEvent.model_validate(run.event) if run.event else None
            if ev is None or ev.place is None:
                return COPY["not_in_thread"]
            if hub is None:
                return COPY["connectors_off"]
            place, conn_id = ev.place, ev.place.connector_id
        elif rt.kind == "channel":
            if hub is None:
                return COPY["connectors_off"]
            conn_id = rt.connector or ""
            try:
                conf = hub.get(conn_id)
            except Exception:
                return COPY["post_failed"].format(why=f"no connector {conn_id}")
            place = Place(
                connector_id=conn_id, kind=conf.kind, channel=rt.ref or "", label=rt.label
            )
        else:  # linear_issue
            if hub is None:
                return COPY["connectors_off"]
            if rt.connector:
                conn_id = rt.connector
            else:
                mine = [c for c in hub.list(bt.bot_id) if c.kind == "linear"]
                if not mine:
                    return COPY["no_linear"]
                conn_id = mine[0].id
            place = Place(connector_id=conn_id, kind="linear", channel=rt.ref or "", label=rt.ref)
        try:
            await hub.post(conn_id, place, message, origin="result", bot_chat_id=run.bot_chat_id)
        except Exception as e:
            return COPY["post_failed"].format(why=redact(str(e)) or type(e).__name__)
        return None

    # ------------------------------------------------------------------ restart

    def recover(self) -> None:
        """Close what a daemon restart left open. Runs before the scheduler starts."""
        conn = self.daemon.store.conn
        for run in self.store.open_runs():
            try:
                self._recover_one(conn, run)
            except Exception:
                log.exception("could not recover automation run %s", run.id)

    def _recover_one(self, conn: Any, run: AutomationRun) -> None:
        at = now_ms()
        if run.status == RunStatus.PENDING:
            self.store.move(run.id, RunStatus.SKIPPED_UNAVAILABLE, error=COPY["restart_pending"])
            return
        if run.status == RunStatus.DISPATCHING:
            self.store.move(
                run.id,
                RunStatus.DISPATCH_FAILED,
                error=COPY["restart_starting"],
                retryable_start_failure=True,
                completed_at=at,
            )
            return
        if run.agent_session_id:
            r = conn.execute(
                "SELECT * FROM agent_sessions WHERE id=?", (run.agent_session_id,)
            ).fetchone()
            if r is None:
                self.store.move(
                    run.id,
                    RunStatus.DISPATCH_FAILED,
                    error=COPY["restart_unanswered"],
                    completed_at=at,
                )
            elif r["ended_at"] is not None or r["state"] == "done":
                self.store.move(
                    run.id, RunStatus.COMPLETED, result_text=r["last_text"], completed_at=at
                )
            else:
                self._agent_runs[run.agent_session_id] = run.id  # terminal agents outlive us
            return
        a = self.store.find(run.automation_id)
        st: dict[str, Any] = {"state": "absent"}
        if run.chat_session_id and a is not None:
            after = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM chat_events WHERE chat_id=? AND at<?",
                (run.chat_session_id, run.started_at or run.created_at),
            ).fetchone()[0]
            st = turn_of(conn, run.chat_session_id, int(after), author_of(a), None)
        if st["state"] in ("ended", "passed") and st.get("outcome") == TurnOutcome.SUCCESS.value:
            message = quiet_result(st.get("text"))
            done = self.store.move(
                run.id, RunStatus.COMPLETED, result_text=message, completed_at=at
            )
            if a is not None and message:
                self._pending_deliveries.append((a, done, message))
        elif st["state"] in ("ended", "passed"):
            self.store.move(
                run.id,
                RunStatus.DISPATCH_FAILED,
                error=COPY["failed"].format(outcome=st.get("outcome")),
                completed_at=at,
            )
        else:
            self.store.move(
                run.id, RunStatus.DISPATCH_FAILED, error=COPY["restart_unanswered"], completed_at=at
            )
        self._after_final(run.automation_id)

    async def deliver_recovered(self) -> None:
        """Results of runs a restart found finished (connectors' own outbox keeps posts that were
        already handed over; these never were)."""
        items, self._pending_deliveries = self._pending_deliveries, []
        for a, run, message in items:
            why = await self.deliver(a, run, message)
            if why:
                self.store.update_run(run.id, error=_err(why))


class _Row:
    """A bot_chats row read directly (runs_in chat with a chosen chat)."""

    def __init__(self, r: Any):
        self.id = r["id"]
        self.chat_session_id = r["chat_session_id"]
        self.closed_at = r["closed_at"]
