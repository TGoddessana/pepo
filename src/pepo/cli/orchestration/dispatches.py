"""dispatch dispatch-show brief.
# tmp/orca/src/cli/orchestration/dispatches/dispatch-handlers.ts:13-87"""

from __future__ import annotations

import argparse
from typing import Any

from .flags import bare_id, common, invalid
from .output import Fields, drop, emit, escape_control, fields_text, with_trailer
from .transport import ACT_TIMEOUT_S, mutate, query


def _attempt(d: Fields) -> Fields:
    return drop(
        dispatch=d["id"],
        task=d["task_id"],
        status=d["status"],
        state=d.get("worker_state"),
        worker=d.get("assignee_handle"),
        failures=d.get("failure_count") or None,
        retryOf=d.get("retry_of"),
        followUpOf=d.get("follow_up_of"),
        lastError=d.get("last_error"),
    )


def _dispatch(a: argparse.Namespace) -> int:
    if not a.to and not a.dry_run:
        raise invalid("Missing --to <handle> (only --dry-run works without it).")
    params = drop(
        task_id=a.task,
        to=a.to,
        run_id=a.run,
        inject=a.inject or None,
        dry_run=a.dry_run or None,
        return_preamble=a.return_preamble or None,
    )
    res = mutate(a, "dispatch", params, timeout=ACT_TIMEOUT_S)
    d, preamble = res.get("dispatch"), res.get("preamble")
    fields = drop(
        **(_attempt(d) if d else {"task": a.task}),
        dryRun=res.get("dry_run") or None,
        injected=res.get("injected") if d else None,
        preamble=preamble,
        warnings=res.get("warnings") or None,
        next=res.get("next"),
    )
    if res.get("dry_run"):
        text = escape_control(preamble or "")
    else:
        head = {k: v for k, v in fields.items() if k not in ("preamble", "warnings", "next")}
        text = fields_text(head)
        if preamble:
            text += f"\n\n--- Preamble ---\n{escape_control(preamble)}"
    return emit(a, fields, record=res, text=with_trailer(text, fields))


def _show(a: argparse.Namespace) -> int:
    res = query("dispatch-show", drop(task_id=a.task, preamble=a.preamble or None))
    d, preamble = res.get("dispatch"), res.get("preamble")
    fields: Fields = {**(_attempt(d) if d else {"dispatch": None, "task": a.task})}
    attempts = res.get("attempts") or []
    if len(attempts) > 1:
        fields["attempts"] = [_attempt(x) for x in attempts]
    fields |= drop(preamble=preamble, next=res.get("next"))
    if preamble and a.preamble:
        text = escape_control(preamble)
    elif d is None:
        text = with_trailer("No dispatch context found.", fields)
    elif len(attempts) > 1:  # oldest first; the newest is the one the head would repeat
        text = fields_text({"attempts": fields["attempts"], **drop(next=res.get("next"))})
    else:
        text = fields_text({k: v for k, v in fields.items() if k != "preamble"})
    return emit(a, fields, record=res, text=text)


def _brief(a: argparse.Namespace) -> int:
    res = query("brief", {"dispatch_id": a.dispatch})
    fields = {"dispatch": res["dispatch_id"], "task": res["task_id"], "preamble": res["text"]}
    text = escape_control(res["text"])
    return emit(a, fields, record=res, text=text, full_text=text)


def register(sub: Any) -> None:
    c = sub.add_parser(
        "dispatch",
        help="give a Task to an agent that is already open",
        description="Record a Task as given to an open agent terminal. The worker is"
        " unsupervised: pepo never closes or stops its process. Use worker-start for a worker pepo"
        " looks after.",
    )
    c.add_argument("--task", required=True, type=bare_id("task"), metavar="<task_id>")
    c.add_argument("--to", metavar="<handle>", help="terminal:<id>")
    c.add_argument("--run", type=bare_id("run"), metavar="<run_id>")
    c.add_argument("--inject", action="store_true", help="type the brief into it now")
    c.add_argument("--dry-run", action="store_true", help="print the brief; change nothing")
    c.add_argument("--return-preamble", action="store_true", help="also print the brief")
    common(c, _dispatch, mutates=True)

    c = sub.add_parser("dispatch-show", help="show a Task's attempts")
    c.add_argument("--task", required=True, type=bare_id("task"), metavar="<task_id>")
    c.add_argument("--preamble", action="store_true", help="print the newest attempt's brief")
    common(c, _show)

    c = sub.add_parser("brief", help="print the whole brief a worker got (preamble and Task)")
    c.add_argument("--dispatch", required=True, type=bare_id("dispatch"), metavar="<dispatch_id>")
    common(c, _brief)
