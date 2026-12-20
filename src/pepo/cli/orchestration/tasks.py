"""task-create task-list task-update.
# tmp/orca/src/cli/orchestration/tasks/task-handlers.ts:36-184, task-agent-views.ts:29-65"""

from __future__ import annotations

import argparse
from typing import Any

from pepo.contracts.status import TaskStatus

from .flags import bare_id, common, invalid, read_text, task_deps
from .output import Fields, drop, emit, escape_control, one_line, with_trailer
from .transport import mutate, query

TITLE_CHARS = 60
STATUSES = [s.value for s in TaskStatus]


def task_row(t: Fields, *, result: bool = False) -> Fields:
    """Specs and results are free text that grows with the Run; --full keeps them."""
    return drop(
        task=t["id"],
        status=t["status"],
        title=t.get("title") or one_line(t["spec"], TITLE_CHARS),
        deps=t.get("deps") or None,
        parent=t.get("parent_id"),
        result=one_line(t.get("result")) if result else None,
    )


def current_run() -> str | None:
    run = query("run-current").get("run")
    return run["id"] if run else None


def _create(a: argparse.Namespace) -> int:
    spec = read_text(a, "spec", required=True)
    if not (spec or "").strip():
        raise invalid("The spec is empty.")
    deps = task_deps(a.deps)
    run = a.run or current_run()  # orca: commands without --run use the caller's newest Run
    if run is None:
        raise invalid(
            "No Run is bound to you. Create one with"
            " `pepo orchestration run-create --objective <text>`."
        )
    params = drop(
        run_id=run, spec=spec, title=a.task_title or a.display_name, deps=deps, parent_id=a.parent
    )
    res = mutate(a, "task-create", params)
    return emit(a, _receipt(res), record=res)


def _receipt(res: Fields) -> Fields:
    return drop(task=res["id"], status=res["status"], next=res.get("next"))


def _list(a: argparse.Namespace) -> int:
    statuses = list(a.status or [])
    if a.ready:
        statuses.append(TaskStatus.READY.value)
    res = query("task-list", drop(run_id=a.run, status=statuses or None))
    tasks = res["tasks"]
    trailer = drop(next=res.get("next"))
    fields = {"tasks": [task_row(t) for t in tasks], **drop(run=res.get("run_id")), **trailer}
    full = None
    if a.full:
        if a.brief:
            tasks = [{**t, "spec": one_line(t["spec"])} for t in tasks]
            res = {**res, "tasks": tasks}
        full = with_trailer("\n".join(_whole_task(t) for t in tasks) or "No tasks.", trailer)
    return emit(a, fields, record=res, full_text=full)


def _whole_task(t: Fields) -> str:
    """# task-handlers.ts:97-112"""
    lines = [f"{t['id']} [{t['status']}] {one_line(t.get('title') or t['spec'], TITLE_CHARS)}"]
    for label, value in (("Spec", t["spec"]), ("Result", t.get("result"))):
        if value is not None:
            lines.append(f"  {label}: " + value.replace("\r\n", "\n").replace("\n", "\n    "))
    return escape_control("\n".join(lines))


def _update(a: argparse.Namespace) -> int:
    note = read_text(a, "note")
    if a.result is not None and a.status is None:
        raise invalid("--result requires --status.")
    if (a.status is not None) == (note is not None):
        raise invalid(
            "--note is for passive worker updates and cannot be combined with --status."
            if note is not None
            else "Choose --status or --note (or --note-file)."
        )
    if note is not None:
        # orca: a worker omits --id with --note. The daemon knows its active Task; the environment
        # would still name the first one after a follow-up in the same terminal.
        res = mutate(a, "task-update", drop(task_id=a.id, note=note))
        fields = {**_receipt(res), "note": note.strip()}
        return emit(a, fields, record=res)
    if not a.id:
        raise invalid("Missing --id <task_id>.")
    res = mutate(a, "task-update", drop(task_id=a.id, status=a.status, result=a.result))
    return emit(a, _receipt(res), record=res)


def register(sub: Any) -> None:
    c = sub.add_parser("task-create", help="create a Task in a Run")
    c.add_argument("--spec")
    c.add_argument("--spec-file", metavar="<path|->")
    c.add_argument("--task-title", help="a few words that name it in lists")
    c.add_argument("--display-name", help=argparse.SUPPRESS)  # orca's second title
    c.add_argument("--deps", metavar="<json_array>", help="Task ids that must succeed first")
    c.add_argument("--parent", type=bare_id("task"), metavar="<task_id>")
    c.add_argument("--run", type=bare_id("run"), metavar="<run_id>", help="default: your Run")
    common(c, _create, mutates=True)

    c = sub.add_parser(
        "task-list",
        help="list Tasks",
        description="Rows show id, status and title; --full adds each spec and result, where"
        " --brief cuts each spec to one line.",
    )
    c.add_argument("--status", action="append", choices=STATUSES)
    c.add_argument("--ready", action="store_true", help="only Tasks ready to start")
    c.add_argument("--brief", action="store_true", help="with --full: one line per spec")
    c.add_argument("--run", type=bare_id("run"), metavar="<run_id>", help="default: your Run")
    common(c, _list)

    c = sub.add_parser(
        "task-update",
        help="set a Task's status, or note a worker's progress",
        description="--note (at most 500 characters, active workers only, omit --id) records"
        " passive progress on your own Task without changing its status; coordinators update"
        " --status with --id. To cancel a Task, stop or abandon its worker, then set --status"
        " failed --result cancelled. --status ready reopens a failed Task, when the user asks.",
    )
    c.add_argument("--id", type=bare_id("task"), metavar="<task_id>")
    c.add_argument("--status", choices=STATUSES)
    c.add_argument("--result")
    c.add_argument("--note")
    c.add_argument("--note-file", metavar="<path|->")
    c.add_argument("--run", help=argparse.SUPPRESS)  # orca; a Task id already names its Run
    common(c, _update, mutates=True)
