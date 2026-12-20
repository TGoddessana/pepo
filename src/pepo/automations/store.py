"""Rows of automations / automation_runs (contracts/sql/004_p3.sql) and their guarded moves.

Every write publishes: automation.changed {automation, removed} and automation.run {run}. A run's
status moves only along contracts.automations.RUN_TRANSITIONS; anything else is a bug and raises.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from typing import Any

from pepo.contracts.automations import (
    Automation,
    AutomationRun,
    BotTarget,
    EventTrigger,
    Once,
    Precheck,
    ProjectTarget,
    RunStatus,
    RunTrigger,
    can_move,
)
from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import AutomationChangedEvent, AutomationRunEvent, ErrorCode, RpcError
from pepo.contracts.runtime import DaemonContext

RUN_HISTORY_KEEP = 500  # per automation; older rows are dropped on insert


def new_automation_id() -> str:
    return f"auto_{secrets.token_hex(6)}"


def new_run_id() -> str:
    return f"arun_{secrets.token_hex(6)}"


def _j(model: Any) -> str | None:
    if model is None:
        return None
    if isinstance(model, list):
        return json.dumps([m.model_dump(mode="json", by_alias=True) for m in model])
    return json.dumps(model.model_dump(mode="json", by_alias=True))


def automation_from_row(r: sqlite3.Row) -> Automation:
    return Automation(
        id=r["id"],
        name=r["name"],
        prompt=r["prompt"],
        bot=BotTarget.model_validate_json(r["bot"]) if r["bot"] else None,
        project=ProjectTarget.model_validate_json(r["project"]) if r["project"] else None,
        rrule=r["rrule"],
        cron=r["cron"],
        dtstart=r["dtstart"],
        timezone=r["timezone"],
        once=Once.model_validate_json(r["once"]) if r["once"] else None,
        on=[EventTrigger.model_validate(x) for x in json.loads(r["on_events"] or "[]")],
        precheck=Precheck.model_validate_json(r["precheck"]) if r["precheck"] else None,
        enabled=bool(r["enabled"]),
        next_run_at=r["next_run_at"],
        last_run_at=r["last_run_at"],
        missed_run_policy=r["missed_run_policy"],
        missed_run_grace_minutes=r["missed_run_grace_minutes"],
        created_by=r["created_by"],
        created_at=r["created_at"],
        updated_at=r["updated_at"],
    )


def run_from_row(r: sqlite3.Row) -> AutomationRun:
    return AutomationRun(
        id=r["id"],
        automation_id=r["automation_id"],
        status=RunStatus(r["status"]),
        trigger=r["trigger"],
        scheduled_for=r["scheduled_for"],
        event=json.loads(r["event"]) if r["event"] else None,
        bot_chat_id=r["bot_chat_id"],
        chat_session_id=r["chat_session_id"],
        agent_session_id=r["agent_session_id"],
        worktree_id=r["worktree_id"],
        error=r["error"],
        result_text=r["result_text"],
        retryable_start_failure=bool(r["retryable_start_failure"]),
        occurrence_count=r["occurrence_count"],
        created_at=r["created_at"],
        started_at=r["started_at"],
        dispatched_at=r["dispatched_at"],
        completed_at=r["completed_at"],
    )


_A_COLS = (
    "id, name, prompt, bot_id, bot, project, rrule, cron, dtstart, timezone, once, on_events, "
    "precheck, enabled, next_run_at, last_run_at, missed_run_policy, missed_run_grace_minutes, "
    "created_by, created_at, updated_at"
)

_RUN_FIELDS = (
    "bot_chat_id",
    "chat_session_id",
    "agent_session_id",
    "worktree_id",
    "error",
    "result_text",
    "retryable_start_failure",
    "started_at",
    "dispatched_at",
    "completed_at",
)


class AutomationStore:
    def __init__(self, daemon: DaemonContext):
        self.daemon = daemon

    @property
    def conn(self) -> sqlite3.Connection:
        return self.daemon.store.conn

    # ------------------------------------------------------------------ automations

    def get(self, automation_id: str) -> Automation:
        a = self.find(automation_id)
        if a is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"no automation {automation_id}")
        return a

    def find(self, automation_id: str) -> Automation | None:
        r = self.conn.execute("SELECT * FROM automations WHERE id=?", (automation_id,)).fetchone()
        return automation_from_row(r) if r else None

    def list(self, *, bot_id: str | None = None, include_disabled: bool = True) -> list[Automation]:
        sql = "SELECT * FROM automations WHERE 1=1"
        args: list[Any] = []
        if bot_id:
            sql += " AND bot_id=?"
            args.append(bot_id)
        if not include_disabled:
            sql += " AND enabled=1"
        rows = self.conn.execute(sql + " ORDER BY created_at, id", args).fetchall()
        return [automation_from_row(r) for r in rows]

    def _values(self, a: Automation) -> tuple[Any, ...]:
        return (
            a.id,
            a.name,
            a.prompt,
            a.bot.bot_id if a.bot else None,
            _j(a.bot),
            _j(a.project),
            a.rrule,
            a.cron,
            a.dtstart,
            a.timezone,
            _j(a.once),
            _j(a.on) or "[]",
            _j(a.precheck),
            1 if a.enabled else 0,
            a.next_run_at,
            a.last_run_at,
            a.missed_run_policy,
            a.missed_run_grace_minutes,
            a.created_by,
            a.created_at,
            a.updated_at,
        )

    def insert(self, a: Automation) -> Automation:
        with self.daemon.store.tx() as c:
            c.execute(
                f"INSERT INTO automations ({_A_COLS}) VALUES ({','.join('?' * 21)})",
                self._values(a),
            )
        self.publish_changed(a)
        return a

    def save(self, a: Automation, *, publish: bool = True) -> Automation:
        a = a.model_copy(update={"updated_at": now_ms()})
        cols = [c.strip() for c in _A_COLS.split(",")]
        sets = ", ".join(f"{c}=?" for c in cols[1:])
        vals = self._values(a)
        with self.daemon.store.tx() as c:
            c.execute(f"UPDATE automations SET {sets} WHERE id=?", (*vals[1:], a.id))
        if publish:
            self.publish_changed(a)
        return a

    def set_times(
        self, automation_id: str, *, next_run_at: int | None, last_run_at: int | None = None
    ) -> Automation | None:
        with self.daemon.store.tx() as c:
            if last_run_at is None:
                c.execute(
                    "UPDATE automations SET next_run_at=? WHERE id=?", (next_run_at, automation_id)
                )
            else:
                c.execute(
                    "UPDATE automations SET next_run_at=?, last_run_at=? WHERE id=?",
                    (next_run_at, last_run_at, automation_id),
                )
        a = self.find(automation_id)
        if a is not None:
            self.publish_changed(a)
        return a

    def remove(self, automation_id: str) -> Automation | None:
        a = self.find(automation_id)
        if a is None:
            return None
        with self.daemon.store.tx() as c:
            c.execute("DELETE FROM automations WHERE id=?", (automation_id,))
        self.publish_changed(a, removed=True)
        return a

    def publish_changed(self, a: Automation, removed: bool = False) -> None:
        self.daemon.publish(
            "automation.changed", AutomationChangedEvent(automation=a, removed=removed)
        )

    # ------------------------------------------------------------------ runs

    def run(self, run_id: str) -> AutomationRun:
        r = self.find_run(run_id)
        if r is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"no automation run {run_id}")
        return r

    def find_run(self, run_id: str) -> AutomationRun | None:
        r = self.conn.execute("SELECT * FROM automation_runs WHERE id=?", (run_id,)).fetchone()
        return run_from_row(r) if r else None

    def runs_of(self, automation_id: str, limit: int | None = None) -> list[AutomationRun]:
        sql = (
            "SELECT * FROM automation_runs WHERE automation_id=? "
            "ORDER BY scheduled_for DESC, created_at DESC"
        )
        args: list[Any] = [automation_id]
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit)
        return [run_from_row(r) for r in self.conn.execute(sql, args).fetchall()]

    def query_runs(
        self,
        *,
        automation_id: str | None = None,
        bot_id: str | None = None,
        statuses: list[str] | None = None,
        limit: int = 50,
        before: int | None = None,
    ) -> list[AutomationRun]:
        sql = "SELECT r.* FROM automation_runs r JOIN automations a ON a.id = r.automation_id"
        sql += " WHERE 1=1"
        args: list[Any] = []
        if automation_id:
            sql += " AND r.automation_id=?"
            args.append(automation_id)
        if bot_id:
            sql += " AND a.bot_id=?"
            args.append(bot_id)
        if statuses:
            sql += f" AND r.status IN ({','.join('?' * len(statuses))})"
            args.extend(statuses)
        if before is not None:
            sql += " AND r.scheduled_for < ?"
            args.append(before)
        sql += " ORDER BY r.scheduled_for DESC, r.created_at DESC LIMIT ?"
        args.append(max(1, min(limit, 500)))
        return [run_from_row(r) for r in self.conn.execute(sql, args).fetchall()]

    def open_runs(self) -> list[AutomationRun]:
        rows = self.conn.execute(
            "SELECT * FROM automation_runs WHERE status IN ('pending','dispatching','dispatched') "
            "ORDER BY created_at"
        ).fetchall()
        return [run_from_row(r) for r in rows]

    def create_run(
        self,
        automation_id: str,
        *,
        scheduled_for: int,
        trigger: RunTrigger,
        event: dict[str, Any] | None = None,
        status: RunStatus = RunStatus.PENDING,
        error: str | None = None,
        occurrence_count: int = 1,
    ) -> AutomationRun:
        """New rows start pending; a skip is a pending row moved at once (so the publish shows the
        same path the state diagram does)."""
        at = now_ms()
        run = AutomationRun(
            id=new_run_id(),
            automation_id=automation_id,
            trigger=trigger,
            scheduled_for=scheduled_for,
            event=event,
            occurrence_count=occurrence_count,
            created_at=at,
        )
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT INTO automation_runs (id, automation_id, status, trigger, scheduled_for, "
                "event, occurrence_count, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    run.id,
                    automation_id,
                    RunStatus.PENDING.value,
                    trigger,
                    scheduled_for,
                    json.dumps(event) if event is not None else None,
                    occurrence_count,
                    at,
                ),
            )
            c.execute(
                "DELETE FROM automation_runs WHERE automation_id=? AND id NOT IN (SELECT id FROM "
                "automation_runs WHERE automation_id=? ORDER BY scheduled_for DESC, created_at "
                "DESC LIMIT ?) AND status NOT IN ('pending','dispatching','dispatched')",
                (automation_id, automation_id, RUN_HISTORY_KEEP),
            )
        self.publish_run(run)
        if status != RunStatus.PENDING:
            run = self.move(run.id, status, error=error)
        return run

    def move(self, run_id: str, to: RunStatus, **fields: Any) -> AutomationRun:
        """pending -> dispatching -> dispatched -> completed, or a skip / failure on the way."""
        to = RunStatus(to)
        with self.daemon.store.tx() as c:
            r = c.execute("SELECT status FROM automation_runs WHERE id=?", (run_id,)).fetchone()
            if r is None:
                raise RpcError(ErrorCode.NOT_FOUND, f"no automation run {run_id}")
            if not can_move(r["status"], to):
                raise RpcError(
                    ErrorCode.BAD_STATE,
                    f"run {run_id} cannot go from {r['status']} to {to.value}",
                    {"from": r["status"], "to": to.value},
                )
            sets = {"status": to.value}
            for k, v in fields.items():
                if k not in _RUN_FIELDS:
                    raise KeyError(k)
                sets[k] = int(v) if isinstance(v, bool) else v
            cols = ", ".join(f"{k}=?" for k in sets)
            c.execute(f"UPDATE automation_runs SET {cols} WHERE id=?", (*sets.values(), run_id))
        run = self.run(run_id)
        self.publish_run(run)
        return run

    def update_run(self, run_id: str, **fields: Any) -> AutomationRun:
        """Fields only (no status move), e.g. a delivery error noted after completion."""
        for k in fields:
            if k not in _RUN_FIELDS:
                raise KeyError(k)
        if fields:
            cols = ", ".join(f"{k}=?" for k in fields)
            with self.daemon.store.tx() as c:
                c.execute(
                    f"UPDATE automation_runs SET {cols} WHERE id=?", (*fields.values(), run_id)
                )
        run = self.run(run_id)
        self.publish_run(run)
        return run

    def publish_run(self, run: AutomationRun) -> None:
        self.daemon.publish("automation.run", AutomationRunEvent(run=run))
