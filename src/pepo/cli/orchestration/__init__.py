"""`pepo orchestration ...` (orca: `orca orchestration ...`): the 31 commands of docs/07 section 3.

Command and flag names follow orca's CLI specs, so skill and preamble text written for orca keeps
working with "orca" replaced by "pepo" (tmp/orca/src/cli/specs/orchestration.ts,
orchestration-send-flags.ts, orchestration-worker-specs.ts, orchestration-gate-specs.ts). One
module per command group:

  runs.py         run-create run-use run-current run-list run-show request-show reset
  tasks.py        task-create task-list task-update
  start.py        worker-start
  workers.py      worker-list worker-show worker-read worker-stop worker-keep-open worker-release
                  worker-abandon approve deny
  mail.py         send reply ask check inbox
  gates.py        gate-create gate-resolve gate-list
  dispatches.py   dispatch dispatch-show brief

Shared: flags.py (common flags, input files, refusals), output.py (what agents read) and
transport.py (the call, request ids, a lost answer).

Output is for agents first: short `name=value` pairs, one row per line, `Next: <command>` last;
--json prints the same fields as {"ok": ..., "result": ...}; --full prints the whole record. `next`
and `warnings` come from the daemon. Exit codes: 0 done, 1 the work failed or its outcome is
unknown, 2 refused, 3 the daemon is not running.

Left out on purpose (docs/07 section 3): coordinator-start / coordinator-stop (they do nothing in
orca either) and worker-retain (the old name of worker-keep-open).
"""

from __future__ import annotations

from typing import Any

from .flags import CommandParser, hide_choice

HIDDEN = ("approve",)  # told only by mail, and only when the user's setting allows it


def register(subparsers: Any) -> None:
    from . import dispatches, gates, mail, runs, start, tasks, workers

    p = subparsers.add_parser("orchestration", help="workers, tasks and agent mail")
    sub = p.add_subparsers(
        dest="orch_cmd", metavar="<command>", required=True, parser_class=CommandParser
    )
    for module in (runs, tasks, start, workers, mail, gates, dispatches):
        module.register(sub)
    for name in HIDDEN:
        hide_choice(p, name)
