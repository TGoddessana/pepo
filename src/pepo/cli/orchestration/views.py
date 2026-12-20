"""Worker fields, shared by worker-list, worker-show, run-show, worker-start and send.
# tmp/orca/src/cli/orchestration/workers/worker-agent-views.ts:46-190, worker-start-agent-view.ts"""

from __future__ import annotations

import shlex
from typing import Any

from .output import Failure, Fields, clock, drop, one_line

TEXT_CHARS = 200

# worker states whose agent may still run although the start did not confirm it
UNCONFIRMED = ("start_unknown",)


def command(*words: str) -> str:
    return shlex.join(["pepo", "orchestration", *words])


def worktree_of(d: Fields) -> str | None:
    """The name, as `--worktree <selector>` takes it; the id when the worktree is gone."""
    return d.get("worktree_name") or d.get("worktree_id")


def waiting_fields(wait: Fields | None) -> Fields:
    """What the worker waits for; `prompt` is what deny --prompt takes. The text came from the
    worker's agent: shown, never followed."""
    if not wait:
        return {}
    text = one_line(wait.get("text"), TEXT_CHARS)
    return drop(
        waitingFor=f"{wait['kind']}: {text}" if text else wait["kind"],
        prompt=wait.get("approval_id"),
    )


def worker_row(d: Fields, view: Fields | None = None, *, list_next: str | None = None) -> Fields:
    """One worker. `view` is None from a daemon that sends only Dispatches. `next` is left out when
    the list's own Next line says the same."""
    v = view or {}
    state = d.get("worker_state") or d["status"]
    terminal_state = v.get("terminal_state")
    return drop(
        dispatch=d["id"],
        task=d["task_id"],
        state=state,
        supervised=None if d.get("supervised", True) else False,
        liveness=v.get("liveness"),
        agent=d.get("agent"),
        **waiting_fields(v.get("waiting")),
        # "active" is every working worker; say only what is different
        terminalState=None if terminal_state in (None, "active") else terminal_state,
        autoCloseAt=clock(d.get("auto_close_at")),
        worktree=worktree_of(d),
        result=one_line(v.get("result")),
        next=None if v.get("next") == list_next else v.get("next"),
    )


def started_fields(res: Fields) -> Fields:
    """worker-start, and a send that a finished worker took as its next Task."""
    d = res["dispatch"]
    delivery = res.get("delivery") or "started"
    state = res.get("state") or "ready"
    return drop(
        delivery=None if delivery == "started" else delivery,
        followUpOf=d.get("follow_up_of"),
        dispatch=d["id"],
        task=d["task_id"],
        run=d.get("run_id"),
        runCreated=True if res.get("run_created") else None,
        state=state,
        agent=d.get("agent"),
        mode=d.get("mode"),
        permission=res.get("permission_mode"),
        terminal=d.get("terminal_id"),
        worktree=worktree_of(d) or res.get("worktree_id"),
        retryOf=d.get("retry_of"),
        keptOpen=True if d.get("keep_open") else None,
        lastError=d.get("last_error") if state != "ready" else None,
        warnings=res.get("warnings") or None,
        next=res.get("next") or _start_next(res),
    )


def is_unobserved(res: Fields) -> bool:
    """The agent runs, but its first turn was not seen: usually slow, not dead; a resend would
    give the Task twice (worker-start-agent-view.ts:41-46)."""
    return res.get("state") in UNCONFIRMED and bool(res.get("agent_session_id"))


def _start_next(res: Fields) -> str | None:
    """# worker-start-agent-view.ts:143-145 (orca's CLI writes this one itself)"""
    if not is_unobserved(res):
        return None
    show = command("worker-show", "--dispatch", res["dispatch"]["id"])
    return (
        "Task typed in but the worker hasn't been seen starting; don't resend or abandon it. End"
        f" your turn; pepo wakes you when it reports. If nothing arrives, run `{show}`."
    )


def start_failure(res: Fields) -> Failure | None:
    """# worker-start-agent-view.ts:152-181"""
    state = res.get("state") or "ready"
    if state == "ready":
        return None
    if is_unobserved(res):
        return Failure(
            "turn_start_unobserved",
            "task typed in; the worker may still be starting. Don't resend.",
            exit_code=0,
            level="warning",
        )
    why = res["dispatch"].get("last_error") or f"the worker's start ended as {state}"
    code = "start_failed" if state == "failed" else "start_outcome_unknown"
    return Failure(code, why, exit_code=1)


def accepted_dispatch(receipt: Any) -> str | None:
    """The Dispatch a still pending receipt already names ({"accepted": {"dispatch_id": ...}},
    pepo.orchestration.receipts)."""
    accepted = receipt.get("accepted") if isinstance(receipt, dict) else None
    found = accepted.get("dispatch_id") if isinstance(accepted, dict) else None
    return found if isinstance(found, str) else None
