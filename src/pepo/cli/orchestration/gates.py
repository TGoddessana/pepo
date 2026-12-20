"""gate-create gate-resolve gate-list: a decision a Task waits for before it starts.
# tmp/orca/src/cli/orchestration/gates/gate-handlers.ts:14-98"""

from __future__ import annotations

import argparse
from typing import Any

from .flags import bare_id, common, invalid, json_list
from .output import Fields, drop, emit
from .transport import mutate, query


def gate_row(g: Fields) -> Fields:
    """Rows also carry resolutions and times, which no next command takes; --full has them."""
    return drop(
        gate=g["id"],
        task=g.get("task_id"),
        status=g["status"],
        question=g["question"],
        options=g.get("options") or None,
        # an open `ask` of a working worker: `reply` answers it, not gate-resolve
        kind="ask" if g.get("kind") == "ask" else None,
    )


def _receipt(g: Fields) -> Fields:
    # it does not repeat the question and options the caller just sent
    return drop(
        gate=g["id"],
        task=g.get("task_id"),
        status=g["status"],
        taskStatus=g.get("task_status"),
        next=g.get("next"),
    )


def _create(a: argparse.Namespace) -> int:
    if not a.question.strip():
        raise invalid("--question is empty.")
    options = json_list(a.options, "--options", "choices", '["Stripe", "Toss"]')
    res = mutate(
        a, "gate-create", drop(task_id=a.task, question=a.question, options=options or None)
    )
    return emit(a, _receipt(res), record=res)


def _resolve(a: argparse.Namespace) -> int:
    if not a.resolution.strip():
        raise invalid("--resolution is empty.")
    res = mutate(a, "gate-resolve", {"gate_id": a.id, "resolution": a.resolution})
    return emit(a, _receipt(res), record=res)


def _list(a: argparse.Namespace) -> int:
    res = query("gate-list", drop(task_id=a.task, status=a.status, run_id=a.run))
    fields = {
        "gates": [gate_row(g) for g in res["gates"]],
        **drop(run=res.get("run_id"), next=res.get("next")),
    }
    return emit(a, fields, record=res)


def register(sub: Any) -> None:
    c = sub.add_parser(
        "gate-create",
        help="block a Task that has not started until a decision is made",
        description="Block a Task until its question is decided. It is refused while a worker"
        " works on the Task; that worker uses ask.",
    )
    c.add_argument("--task", required=True, type=bare_id("task"), metavar="<task_id>")
    c.add_argument("--question", required=True)
    c.add_argument("--options", metavar="<json_array>", help="the choices")
    common(c, _create, mutates=True)

    c = sub.add_parser(
        "gate-resolve",
        help="record the decision and unblock the Task",
        description="Record the decision. The first resolution wins. The Task becomes ready, or"
        " pending while a Task it depends on is not done.",
    )
    c.add_argument("--id", required=True, metavar="<gate_id>")
    c.add_argument("--resolution", required=True)
    common(c, _resolve, mutates=True)

    c = sub.add_parser("gate-list", help="list decision gates")
    c.add_argument("--task", type=bare_id("task"), metavar="<task_id>")
    c.add_argument("--status", choices=["pending", "resolved", "timeout"])
    c.add_argument("--run", type=bare_id("run"), metavar="<run_id>", help="default: your Run")
    common(c, _list)
