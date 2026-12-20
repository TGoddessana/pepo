"""run-create run-use run-current run-list run-show, request-show, reset.
# tmp/orca/src/cli/orchestration/runs/run-handlers.ts:19-156, runs/reset-handler.ts:8-31,
# recovery/mutation-request-show-handler.ts:8-32"""

from __future__ import annotations

import argparse
from typing import Any

from .flags import bare_id, common, invalid, positive_int, remote
from .gates import gate_row
from .output import Fields, clock, drop, emit, escape_control, fields_text, one_line, with_trailer
from .tasks import task_row
from .transport import ACT_TIMEOUT_S, mutate, query
from .views import worker_row

RUN_LIST_DEFAULT = (
    10  # a 100-Run page costs an agent thousands of tokens (run-handlers.ts:17,81-84)
)
RUN_LIST_FULL = 100


def _run_fields(run: Fields) -> Fields:
    return drop(run=run["id"], objective=run["objective"], next=run.get("next"))


def _create(a: argparse.Namespace) -> int:
    if not a.objective.strip():
        raise invalid("--objective is empty.")
    res = mutate(a, "run-create", {"objective": a.objective})
    return emit(a, _run_fields(res), record=res)


def _use(a: argparse.Namespace) -> int:
    res = mutate(a, "run-use", {"run_id": a.id})
    return emit(a, _run_fields(res), record=res)


def _current(a: argparse.Namespace) -> int:
    res = query("run-current")
    run = res.get("run")
    fields = _run_fields({**run, "next": res.get("next")}) if run else {"run": None}
    if not run and res.get("next"):
        fields["next"] = res["next"]
    return emit(a, fields, record=res)


def _list(a: argparse.Namespace) -> int:
    limit = a.limit or (RUN_LIST_FULL if a.full else RUN_LIST_DEFAULT)
    res = query("run-list", drop(limit=limit, cursor=a.cursor))
    rows = [{"run": r["id"], "objective": one_line(r["objective"])} for r in res["runs"]]
    fields = {
        "runs": rows,
        **drop(nextCursor=res.get("next_cursor"), next=res.get("next")),
    }
    return emit(a, fields, record=res)


def _show(a: argparse.Namespace) -> int:
    res = query("run-show", {"run_id": a.id})
    run = res["run"]
    fields: Fields = {
        "run": run["id"],
        "objective": one_line(run["objective"]),
        "tasks": [task_row(t, result=True) for t in res["tasks"]],
        "workers": [worker_row(w["dispatch"], w) for w in res["workers"]],
        "gates": [gate_row(g) for g in res["gates"]],
        **drop(next=res.get("next")),
    }
    # a Run without workers or gates says so by saying nothing
    for key in ("workers", "gates"):
        if not fields[key]:
            del fields[key]
    return emit(a, fields, record=res)


def _request_show(a: argparse.Namespace) -> int:
    res = query("request-show", {"request_id": a.request})
    fields = drop(
        request=res["request_id"],
        state=res["state"],
        method=res.get("method"),
        updatedAt=clock(res.get("updated_at")),
        interpretation=res["interpretation"],
        receipt=res.get("receipt"),
        next=res.get("next"),
    )
    head = {k: v for k, v in fields.items() if k in ("request", "state", "method", "updatedAt")}
    text = f"{fields_text(head)}\n{escape_control(res['interpretation'])}"
    return emit(a, fields, record=res, text=with_trailer(text, drop(next=res.get("next"))))


def _reset(a: argparse.Namespace) -> int:
    scopes = [s for s in ("all", "tasks", "messages") if getattr(a, s)]
    if len(scopes) != 1:
        raise invalid("Choose exactly one reset scope: --all, --tasks, or --messages.")
    res = mutate(a, "reset", {"scope": scopes[0]}, timeout=ACT_TIMEOUT_S)
    fields = drop(reset=res["scope"], removed=res.get("removed") or None, next=res.get("next"))
    return emit(a, fields, record=res)


def register(sub: Any) -> None:
    c = sub.add_parser(
        "run-create",
        help="create a Run (a goal and its home inbox) and make it yours",
        description="Create and bind a Run: a namespace and home inbox. It never schedules or"
        " places workers. worker-start --spec creates one when none is bound; use run-create for"
        " Task graphs or a new goal.",
    )
    c.add_argument("--objective", required=True)
    common(c, _create, mutates=True)

    c = sub.add_parser(
        "run-use",
        help="resume coordinating a Run",
        description="Make a Run yours: its mail and workers' reports come to you from now on."
        " A worker cannot take its own Run or one above it.",
    )
    c.add_argument("--id", required=True, type=bare_id("run"), metavar="<run_id>")
    common(c, _use, mutates=True)

    c = sub.add_parser("run-current", help="show the Run bound to you")
    common(c, _current)

    c = sub.add_parser("run-list", help="list Runs, newest first")
    c.add_argument("--limit", type=positive_int, metavar="<n>", help="default 10, at most 100")
    c.add_argument("--cursor", help="nextCursor of the page before")
    common(c, _list)

    c = sub.add_parser("run-show", help="show one Run: its Tasks in order, workers and gates")
    c.add_argument("--id", required=True, type=bare_id("run"), metavar="<run_id>")
    common(c, _show)

    c = sub.add_parser(
        "request-show",
        help="ask whether a request already took effect (after a lost answer)",
        description="Read-only: it never starts, retries or settles anything, so it is safe to"
        " run after any lost answer. completed: the change landed, and --retry-request replays"
        " the recorded outcome. pending: the first try still runs, or the daemon restarted before"
        " it recorded the outcome. absent: no record of that request from you; that is not proof"
        " that nothing happened.",
    )
    c.add_argument("--request", required=True, metavar="<request_id>")
    remote(c, "--on")
    common(c, _request_show)

    c = sub.add_parser(
        "reset",
        help="delete coordination records (one scope)",
        description="Delete orchestration records. Run it only when the user gives them up.",
    )
    c.add_argument("--all", action="store_true", help="Runs, Tasks, Dispatches, gates and mail")
    c.add_argument("--tasks", action="store_true")
    c.add_argument("--messages", action="store_true")
    common(c, _reset, mutates=True)
