"""Automations (contracts v2.3, P3 lane J): scheduled and event-started runs, for a bot or a project.

Ported from orca (MIT, see THIRD_PARTY_NOTICES.md):
- definition: tmp/orca/src/shared/automations/automation-definition.ts:45-105
- bot target: tmp/orca/src/shared/automation-bot-target.ts:1-45
- once (a wait): tmp/orca/src/shared/automation-once.ts:1-40
- event kinds: tmp/orca/src/shared/automation-event-triggers.ts:17-45,103-125
- run states: tmp/orca/src/shared/automations/history/automation-run.ts:7-16,40-50
- defaults: grace 720 min (tmp/orca/src/main/persistence/scheduling-automations/
  automation-definition-operations.ts:148), precheck 60 s / max 600 s
  (tmp/orca/src/shared/automations/launch/automation-precheck.ts:4-5)

Schedule: exactly one of `rrule` / `cron`, or neither for an automation only events (`on`) or a
deadline (`once`) start. `rrule` is an RFC 5545 RRULE body without the "RRULE:" prefix; `dtstart`
(ms) and `timezone` (IANA name) anchor it. `cron` is 5 fields, read in `timezone`.
The scheduler ticks every TICK_MS (env PEPO_AUTOMATION_TICK_MS overrides, for tests).

Missed runs (run_once_within_grace): when the daemon was down or asleep past one or more slots,
the newest missed slot runs once if it is at most `missed_run_grace_minutes` old; every older
missed slot is recorded once as skipped_missed (one row, occurrence_count = how many).
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

MINUTE_MS = 60_000
DAY_MS = 24 * 60 * MINUTE_MS

TICK_MS = 60_000  # tmp/orca/src/main/automations/automation-service.ts:51,118
ENV_TICK_MS = "PEPO_AUTOMATION_TICK_MS"

DEFAULT_MISSED_RUN_GRACE_MINUTES = 720
PRECHECK_DEFAULT_TIMEOUT_S = 60
PRECHECK_MAX_TIMEOUT_S = 600

# A wait (once): no `by` -> it runs only on an event and ends unrun WAIT_EXPIRY_MS after it was
# made; with `by`, at the latest then. tmp/orca/src/shared/automation-once.ts:8-12
WAIT_EXPIRY_MS = 7 * DAY_MS
WAIT_MAX_DEADLINE_MS = 360 * DAY_MS
ONCE_START_RETRY_DELAYS_MS = (2 * MINUTE_MS, 5 * MINUTE_MS, 15 * MINUTE_MS, 30 * MINUTE_MS)
ONCE_MAX_START_ATTEMPTS = len(ONCE_START_RETRY_DELAYS_MS) + 1

NAME_MAX = 120
PROMPT_MAX = 20_000


class RunStatus(StrEnum):
    PENDING = "pending"
    DISPATCHING = "dispatching"
    DISPATCHED = "dispatched"
    COMPLETED = "completed"
    SKIPPED_PRECHECK = "skipped_precheck"
    SKIPPED_MISSED = "skipped_missed"
    SKIPPED_UNAVAILABLE = "skipped_unavailable"  # bot paused or gone, project gone
    DISPATCH_FAILED = "dispatch_failed"
    # orca's skipped_needs_interactive_auth (ssh hosts) has no pepo counterpart yet (P6).


FINAL_RUN_STATUSES = frozenset(
    {
        RunStatus.COMPLETED,
        RunStatus.SKIPPED_PRECHECK,
        RunStatus.SKIPPED_MISSED,
        RunStatus.SKIPPED_UNAVAILABLE,
        RunStatus.DISPATCH_FAILED,
    }
)

# Allowed moves. pending -> skipped_* happen before any work starts.
RUN_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.PENDING: frozenset(
        {
            RunStatus.DISPATCHING,
            RunStatus.SKIPPED_PRECHECK,
            RunStatus.SKIPPED_MISSED,
            RunStatus.SKIPPED_UNAVAILABLE,
        }
    ),
    RunStatus.DISPATCHING: frozenset({RunStatus.DISPATCHED, RunStatus.DISPATCH_FAILED}),
    RunStatus.DISPATCHED: frozenset({RunStatus.COMPLETED, RunStatus.DISPATCH_FAILED}),
}

RunTrigger = Literal["scheduled", "manual", "event"]
MissedRunPolicy = Literal["run_once_within_grace"]

# What each source can start a bot automation on. orca's list, plus Telegram and Discord (pepo
# connects those directly). tmp/orca/src/shared/automation-event-triggers.ts:17-45
EVENT_KINDS: dict[str, tuple[str, ...]] = {
    "slack": ("mentioned", "message", "reaction"),
    "telegram": ("mentioned", "message"),
    "discord": ("mentioned", "message"),
    "github": (
        "issue_opened",
        "pr_opened",
        "pr_pushed",
        "pr_merged",
        "comment",
        "review_comment",
        "review",
        "mentioned",
        "review_requested",
        "assigned",
        "ci_failed",
        "ci_passed",
        "ci_finished",
        "pr_conflicted",
        "pr_closed",
        "pr_ready",
        "labeled",
        "issue_closed",
    ),
    "linear": ("assigned", "mentioned", "issue_created", "issue_moved", "labeled"),
}
EventSource = Literal["slack", "telegram", "discord", "github", "linear"]


class _M(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class Precheck(_M):
    """A shell command run in the target's folder before each run; non-zero exit skips the run
    (skipped_precheck). Its output tail is kept in the run's `error`."""

    command: str
    timeout_s: int = PRECHECK_DEFAULT_TIMEOUT_S


class EventTrigger(_M):
    """One rule that starts the automation. tmp/orca/src/shared/automation-event-triggers.ts:103-125"""

    id: str
    source: EventSource
    event: str  # one of EVENT_KINDS[source]
    # Slack/Discord channel ids, Telegram chat ids, GitHub "owner/name", Linear team keys.
    # Absent: wherever the bot hears.
    in_: list[str] | None = Field(default=None, alias="in")
    text_contains: str | None = None  # case-insensitive
    label: str | None = None  # github/linear labeled only
    from_: list[str] | None = Field(default=None, alias="from")  # "<kind>:<id>" people only


class Once(_M):
    by: int | None = None  # deadline (ms); absent: event only, expires WAIT_EXPIRY_MS after made


ResultsKind = Literal["chat", "thread", "none", "channel", "linear_issue"]


class ResultsTo(_M):
    """Where a bot run's result goes when its turn ends (tmp/orca/src/main/automations/
    bot-run-results.ts:148 deliverBotRunResult).
    chat: the chat it ran in (default). thread: the Slack/Telegram/Discord thread, PR or issue the
    starting event came from (needs runs_in "new"). channel: a connector place, `connector` = the
    ConnectorConfig id, `ref` = channel/chat id. linear_issue: `ref` = "ENG-123"."""

    kind: ResultsKind = "chat"
    connector: str | None = None
    ref: str | None = None
    label: str | None = None  # what people see ("#eng", "ENG-123")


class BotTarget(_M):
    """The bot an automation runs as. runs_in "new": a new bot chat (kind automation) each run;
    "chat": continue `chat_id` (a bot_chats id) or, when absent, the Home Chat."""

    bot_id: str
    runs_in: Literal["new", "chat"] = "new"
    chat_id: str | None = None
    results_to: ResultsTo = Field(default_factory=ResultsTo)
    # With runs_in "new" and results_to chat: on, each result starts a turn in the Home Chat; off
    # (v2.5 default, as orca), it waits there as a note the bot reads with the owner's next
    # message (pepo.chat.notes). # tmp/orca/src/shared/automation-bot-target.ts:35-37,
    # tmp/orca/src/main/automations/bot-automation-launch.ts:251
    let_bot_react: bool = False


class ProjectTarget(_M):
    """A plain (non-bot) automation: launch an agent in a project worktree."""

    project_id: str
    agent: str = "claude"
    mode: Literal["terminal", "chat"] = "terminal"
    workspace_mode: Literal["existing", "new_per_run"] = "new_per_run"
    worktree_id: str | None = None  # with existing
    base_branch: str | None = None  # with new_per_run
    model: str | None = None


class Automation(_M):
    id: str  # "auto_<12 hex>"
    name: str
    prompt: str
    bot: BotTarget | None = None  # exactly one of bot / project
    project: ProjectTarget | None = None
    rrule: str | None = None
    cron: str | None = None
    dtstart: int
    timezone: str
    once: Once | None = None
    on: list[EventTrigger] = Field(default_factory=list)
    precheck: Precheck | None = None
    enabled: bool = True
    next_run_at: int | None = None  # None: nothing scheduled (event-only, or disabled)
    last_run_at: int | None = None
    missed_run_policy: MissedRunPolicy = "run_once_within_grace"
    missed_run_grace_minutes: int = DEFAULT_MISSED_RUN_GRACE_MINUTES
    created_by: str = "owner"  # "owner" | "bot-chat:<id>" (a bot made it, e.g. a wait)
    created_at: int
    updated_at: int


class AutomationRun(_M):
    id: str  # "arun_<12 hex>"
    automation_id: str
    status: RunStatus = RunStatus.PENDING
    trigger: RunTrigger = "scheduled"
    scheduled_for: int
    event: dict[str, Any] | None = None  # ConnectorEvent dump for trigger "event"
    bot_chat_id: str | None = None
    chat_session_id: str | None = None
    agent_session_id: str | None = None
    worktree_id: str | None = None
    error: str | None = None
    result_text: str | None = None  # the turn's last assistant text (bot runs)
    retryable_start_failure: bool = False
    occurrence_count: int = 1  # folded skipped_missed rows
    created_at: int
    started_at: int | None = None
    dispatched_at: int | None = None
    completed_at: int | None = None


def is_final(status: RunStatus | str) -> bool:
    return RunStatus(status) in FINAL_RUN_STATUSES


def can_move(frm: RunStatus | str, to: RunStatus | str) -> bool:
    return RunStatus(to) in RUN_TRANSITIONS.get(RunStatus(frm), frozenset())


def once_due_at(once: Once | None, created_at: int) -> int | None:
    """When the tick takes a wait: its deadline, or its expiry without one.
    tmp/orca/src/shared/automation-once.ts:14-20"""
    if once is None:
        return None
    return once.by if once.by is not None else created_at + WAIT_EXPIRY_MS
