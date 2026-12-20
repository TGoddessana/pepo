"""worker-list worker-show worker-read worker-stop worker-keep-open worker-release worker-abandon
approve deny. # tmp/orca/src/cli/orchestration/workers/worker-terminal-handlers.ts:41-252,
worker-observation-handlers.ts:22-104, worker-output.ts:103-150, worker-release-agent-view.ts"""

from __future__ import annotations

import argparse
from typing import Any

from pepo.contracts.status import TerminalState

from .flags import bare_id, common, invalid, positive_int, remote
from .output import (
    Failure,
    Fields,
    clock,
    drop,
    emit,
    escape_control,
    fields_text,
    one_line,
    with_trailer,
)
from .transport import ACT_TIMEOUT_S, mutate, query
from .views import TEXT_CHARS, waiting_fields, worker_row, worktree_of

LIST_LIMIT = (
    100  # orca pages at 100 rows (tmp/orca/src/cli/specs/orchestration-worker-specs.ts:200)
)


def _list(a: argparse.Namespace) -> int:
    params = drop(
        run_id=a.run,
        active_only=True if a.active else None,
        terminal_state=a.terminal_state,
        limit=a.limit or LIST_LIMIT,
        cursor=a.cursor,
    )
    if params["limit"] > LIST_LIMIT:
        raise invalid(f"--limit must be at most {LIST_LIMIT}.")
    res = query("worker-list", params)
    views = res.get("workers") or []
    nxt = res.get("next")
    if views:
        rows = [worker_row(v["dispatch"], v, list_next=nxt) for v in views]
    else:
        rows = [worker_row(d) for d in res["dispatches"]]
    fields: Fields = {
        "workers": rows,
        # the caller's own Run, or the one it named, goes without saying
        **drop(
            scope="all" if res.get("scope") == "all" else None,
            nextCursor=res.get("next_cursor"),
            next=nxt,
        ),
    }
    return emit(a, fields, record=res)


def _show(a: argparse.Namespace) -> int:
    res = query("worker-show", {"dispatch_id": a.dispatch})
    d = res["dispatch"]
    state = d.get("worker_state") or d["status"]
    never_started = state == "failed" and not d.get("assignee_handle")
    error = d.get("last_error")
    if never_started:
        error = f"never started: {error or 'its start failed'}"
    fields: Fields = drop(
        dispatch=d["id"],
        task=d["task_id"],
        run=d.get("run_id"),
        followUpOf=d.get("follow_up_of"),
        retryOf=d.get("retry_of"),
        state=state,
        supervised=None if d.get("supervised", True) else False,
        phase=res.get("phase"),
        liveness=res.get("liveness"),
        stateAt=clock(res.get("state_at")),
        agent=d.get("agent"),
        mode=d.get("mode"),
        terminal=d.get("terminal_id"),
        terminalState=res.get("terminal_state"),
        worktree=worktree_of(d),
        **waiting_fields(res.get("waiting")),
        taskStatus=res.get("task_status"),
        failures=d.get("failure_count") or None,
        lastText=one_line(res.get("last_text"), TEXT_CHARS),
        progress=one_line(res.get("progress"), TEXT_CHARS),
        progressAt=clock(res.get("progress_at")),
        result=one_line(res.get("result"), TEXT_CHARS),
        lastError=error,
        autoCloseAt=clock(d.get("auto_close_at")),
        closedAt=clock(d.get("closed_at")),
        helpers=res.get("helpers") or None,
        approvals=[_approval_row(x) for x in res.get("approvals") or []] or None,
        warnings=res.get("warnings") or None,
        next=res.get("next"),
    )
    return emit(a, fields, record=res)


def _approval_row(x: Fields) -> Fields:
    """A permission prompt the worker waits on. How to answer it comes by mail."""
    return drop(
        prompt=x["id"],
        tool=x.get("tool"),
        title=one_line(x["title"], TEXT_CHARS),
        detail=one_line(x.get("detail"), TEXT_CHARS),
        since=clock(x.get("created_at")),
    )


def _read(a: argparse.Namespace) -> int:
    params = drop(dispatch_id=a.dispatch, source=a.source, cursor=a.cursor, limit=a.limit)
    res = query("worker-read", params)
    head = drop(
        dispatch=res["dispatch_id"],
        source=res["source"],
        state=res.get("worker_state"),
        liveness=res.get("liveness"),
        archived=True if res.get("archived") else None,
        limited=True if res.get("limited") else None,
        fallbackReason=res.get("fallback_reason"),
        cursor=res.get("cursor"),
    )
    if res["source"] == "terminal":
        output = "\n".join(res.get("lines") or [])
    else:
        output = "\n\n".join(_entry(e) for e in res.get("entries") or [])
    empty = f"No {'terminal output' if res['source'] == 'terminal' else 'transcript messages'} returned."
    text = f"{fields_text(head)}\n\n{escape_control(output) or empty}"
    trailer = drop(warnings=res.get("warnings") or None, next=res.get("next"))
    text = with_trailer(text, trailer)
    body: Fields = (
        {"lines": res.get("lines") or []}
        if res["source"] == "terminal"
        else {"entries": [drop(**e) for e in res.get("entries") or []]}
    )
    return emit(a, {**head, **body, **trailer}, record=res, text=text, full_text=text)


def _entry(e: Fields) -> str:
    """# tmp/orca/src/shared/native-chat/transcript/worker-transcript-text.ts:12-44"""
    if e["role"] == "tool":
        return f"[tool {e.get('tool') or 'unknown'}] {e['text']}".rstrip()
    if e["role"] == "tool_result":
        return f"[tool result] {e['text']}".rstrip()
    return f"[{e['role']}] {e['text']}".rstrip()


def _stop(a: argparse.Namespace) -> int:
    res = mutate(a, "worker-stop", {"dispatch_id": a.dispatch}, timeout=ACT_TIMEOUT_S)
    did = res.get("dispatch_id") or a.dispatch
    state = res.get("state")
    fields = drop(
        dispatch=did,
        state=state,
        processAction=res.get("process_action"),
        helpers=res.get("helpers") or None,
        keptOpenHelpers=res.get("kept_helpers") or None,
        warnings=res.get("warnings") or None,
        next=res.get("next"),
    )
    failure = None
    if state == "stop_unknown":
        failure = Failure("stop_unknown", f"Stop of {did} is unconfirmed.", exit_code=1)
    return emit(a, fields, record=res, failure=failure)


def _resource(method: str) -> Any:
    """worker-release and worker-keep-open answer with the same receipt."""

    def run(a: argparse.Namespace) -> int:
        res = mutate(a, method, {"dispatch_id": a.dispatch}, timeout=ACT_TIMEOUT_S)
        fields = drop(
            dispatch=res["dispatch_id"],
            state=res["state"],
            reason=res.get("reason"),
            processAction=res.get("process_action"),
            warnings=res.get("warnings") or None,
            next=res.get("next"),
        )
        failure = None
        # retained, release_pending and already_released are settled outcomes
        if res["state"] == "release_unknown":
            failure = Failure(
                "release_unknown", f"Release of {res['dispatch_id']} is unconfirmed.", exit_code=1
            )
        return emit(a, fields, record=res, failure=failure)

    return run


def _abandon(a: argparse.Namespace) -> int:
    res = mutate(a, "worker-abandon", {"dispatch_id": a.dispatch})
    fields = drop(
        dispatch=res["dispatch_id"],
        state=res["state"],
        warnings=res.get("warnings") or None,
        next=res.get("next"),
    )
    return emit(a, fields, record=res)


def _answer(decision: str) -> Any:
    """approve and deny. # worker-terminal-handlers.ts:60-91"""

    def run(a: argparse.Namespace) -> int:
        if not a.reason.strip():
            raise invalid("--reason is empty; the worker reads it.")
        params = {"dispatch_id": a.dispatch, "approval_id": a.prompt, "reason": a.reason}
        res = mutate(a, decision, params, timeout=ACT_TIMEOUT_S)
        ap = res["approval"]
        mailed = res.get("reason_message_id")
        if mailed:
            reason = f"sent to the worker as message {mailed}"
        else:
            reason = (
                "given with the answer" if ap.get("reason_delivered") else "not sent to the worker"
            )
        fields = drop(
            dispatch=ap["dispatch_id"],
            prompt=ap["id"],
            decision=ap.get("decision") or ("allow" if decision == "approve" else "deny"),
            title=one_line(ap["title"], TEXT_CHARS),
            reason=reason,
            next=res.get("next"),
        )
        return emit(a, fields, record=res)

    return run


def register(sub: Any) -> None:
    def dispatch_flag(c: argparse.ArgumentParser) -> None:
        c.add_argument(
            "--dispatch", required=True, type=bare_id("dispatch"), metavar="<dispatch_id>"
        )

    c = sub.add_parser(
        "worker-list",
        help="list workers and what each needs next",
        description="terminalState accounts for a worker's process, apart from its Task: a"
        " finished Task can still own an open terminal. A reclaimable worker closes at"
        " autoCloseAt unless it works again or is kept open. liveness unverifiable is not proof"
        " that a worker exited.",
    )
    c.add_argument("--run", type=bare_id("run"), metavar="<run_id>", help="default: your Run")
    c.add_argument("--active", action="store_true", help="only running workers")
    c.add_argument("--terminal-state", choices=[s.value for s in TerminalState])
    c.add_argument("--limit", type=positive_int, metavar="<n>", help="at most 100")
    c.add_argument("--cursor", help="nextCursor of the page before")
    remote(c, "--on", "--include-remote")
    common(c, _list)

    c = sub.add_parser(
        "worker-show",
        help="inspect one worker: alive, waiting, closing",
        description="waitingFor names what the worker waits on. A waiting worker is healthy, not"
        " failed.",
    )
    dispatch_flag(c)
    common(c, _show)

    c = sub.add_parser(
        "worker-read",
        help="read a worker's recent output, also after it closed",
        description="auto reads the worker's transcript when there is one, else its terminal."
        " Works for every worker; some are chats with no terminal.",
    )
    dispatch_flag(c)
    c.add_argument("--source", choices=["auto", "transcript", "terminal"])
    c.add_argument("--cursor", help="cursor of the last read: only what came after")
    c.add_argument("--limit", type=positive_int, metavar="<n>", help="default 50, at most 500")
    common(c, _read)

    c = sub.add_parser(
        "worker-stop",
        help="stop a worker's agent and every helper it started",
        description="Stop a worker. Its Task becomes blocked. Also stops every helper it started"
        " and theirs; a helper the user kept open is listed and keeps running. Never deletes the"
        " worktree.",
    )
    dispatch_flag(c)
    common(c, _stop, mutates=True)

    c = sub.add_parser(
        "worker-keep-open",
        help="keep a worker open after it finishes",
        description="Works on a running worker too, before it reports. worker-release undoes it.",
    )
    dispatch_flag(c)
    common(c, _resource("worker-keep-open"), mutates=True)

    c = sub.add_parser(
        "worker-release",
        help="close a finished worker now",
        description="Close a finished worker's agent instead of waiting for autoCloseAt, or after"
        " worker-keep-open. Never closes a borrowed terminal or one the user kept open. Its output"
        " stays readable with worker-read.",
    )
    dispatch_flag(c)
    common(c, _resource("worker-release"), mutates=True)

    c = sub.add_parser(
        "worker-abandon",
        help="take the Task from a worker that may still run",
        description="Settle the assignment without claiming its process stopped. Touches no"
        " process and no files.",
    )
    dispatch_flag(c)
    common(c, _abandon, mutates=True)

    for name, summary, description in (
        # no help: --help does not list it. It is told by mail, when the user's setting is on.
        ("approve", None, "Allow a worker's permission prompt, this once."),
        (
            "deny",
            "deny a worker's permission prompt with a reason; the worker carries on",
            "Refuse a worker's permission prompt, this once. The worker reads the reason and"
            " carries on. The prompt's id is in the mail that reported it.",
        ),
    ):
        kw = {"help": summary} if summary else {}
        c = sub.add_parser(name, description=description, **kw)
        dispatch_flag(c)
        c.add_argument("--prompt", required=True, metavar="<approval_id>")
        c.add_argument("--reason", required=True, help="the worker reads it")
        common(c, _answer(name), mutates=True)
