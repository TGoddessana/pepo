"""A wait (`once`): an automation that runs at most once, on its first event or at its deadline,
then is removed. Pure decisions from the stored runs, ported from tmp/orca/src/shared/
automation-once.ts:36-170 (MIT, see THIRD_PARTY_NOTICES.md).

pepo's contract differs from orca in one place: a wait with no `by` ends unrun at its 7-day
expiry (contracts/automations.py WAIT_EXPIRY_MS); orca ran a bot wait once at expiry
(tmp/orca/src/main/automations/automation-due-runs.ts:137-141).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from pepo.contracts.automations import (
    ONCE_MAX_START_ATTEMPTS,
    ONCE_START_RETRY_DELAYS_MS,
    AutomationRun,
    RunStatus,
    is_final,
)


def _retryable_failure(run: AutomationRun) -> bool:
    # automation-once.ts:36-40
    return run.status == RunStatus.DISPATCH_FAILED and run.retryable_start_failure


def _claims_the_run(run: AutomationRun) -> bool:
    """A refused, missed or retryably failed start never started the agent, so it does not spend
    the one run. automation-once.ts:49-52"""
    return not str(run.status).startswith("skipped_") and not _retryable_failure(run)


def has_retryable_failure(runs: Iterable[AutomationRun]) -> bool:
    return any(r.trigger != "manual" and _retryable_failure(r) for r in runs)


def claimed(runs: Iterable[AutomationRun]) -> bool:
    """Its one run has started (or used every start attempt). automation-once.ts:61-78"""
    failures = 0
    for r in runs:
        if r.trigger == "manual":
            continue
        if _claims_the_run(r):
            return True
        if _retryable_failure(r):
            failures += 1
    return failures >= ONCE_MAX_START_ATTEMPTS


@dataclass(frozen=True)
class RetryState:
    kind: Literal["none", "claimed", "exhausted", "waiting", "retry"]
    next_at: int | None = None
    trigger: Literal["scheduled", "event"] = "scheduled"
    scheduled_for: int | None = None
    event: dict[str, Any] | None = None


def retry_state(runs: Iterable[AutomationRun], now: int) -> RetryState:
    """Bounded backoff for a wait whose start failed. automation-once.ts:92-148"""
    failed: list[AutomationRun] = []
    for r in runs:
        if r.trigger == "manual":
            continue
        if _claims_the_run(r):
            return RetryState("claimed")
        if _retryable_failure(r):
            failed.append(r)
    if not failed:
        return RetryState("none")
    if len(failed) >= ONCE_MAX_START_ATTEMPTS:
        return RetryState("exhausted")

    def fail_at(r: AutomationRun) -> int:
        return max(r.created_at, r.started_at or 0, r.dispatched_at or 0)

    latest = max(failed, key=fail_at)
    next_at = fail_at(latest) + ONCE_START_RETRY_DELAYS_MS[len(failed) - 1]
    if now < next_at:
        return RetryState("waiting", next_at=next_at)
    return RetryState(
        "retry",
        trigger="event" if latest.trigger == "event" else "scheduled",
        scheduled_for=latest.scheduled_for,
        event=latest.event,
    )


def finished(runs: Iterable[AutomationRun]) -> bool:
    """Its one run started and has finished, or every start attempt failed.
    automation-once.ts:150-170"""
    failures = 0
    took: list[AutomationRun] = []
    for r in runs:
        if r.trigger == "manual":
            continue
        if _claims_the_run(r):
            took.append(r)
        elif _retryable_failure(r):
            failures += 1
    if took:
        return all(is_final(r.status) for r in took)
    return failures >= ONCE_MAX_START_ATTEMPTS
