"""worker-start. # tmp/orca/src/cli/orchestration/workers/worker-launch-handler.ts:28-150; the
argument checks are orca's server-side ones (tmp/orca/src/shared/rpc-contract/orchestration/
orchestration-worker-start-params.ts:63-91, tmp/orca/src/main/runtime/rpc/methods/orchestration/
worker/start/launch/worker-start-validation.ts:54-115, worker-launch-preferences.ts:171-182)."""

from __future__ import annotations

import argparse
import os
from typing import Any

from .flags import bare_id, common, invalid, positive_int, read_text, remote, task_deps
from .output import Failure, Fields, drop, emit
from .transport import mutate, query
from .views import accepted_dispatch, command, is_unobserved, start_failure, started_fields

NEW_WORKTREE = ("new-child", "new-top-level")
CREATION_FLAGS = ("name", "repo", "base_branch", "display_name", "comment", "setup")

# tmp/orca/src/shared/orchestration/orchestration-timing-budgets.ts:7-10: the agent gets this long
# to be ready, and the client waits longer than the daemon does, so the daemon's answer wins
READY_TIMEOUT_MS = 60_000
CLIENT_GRACE_MS = 50_000
# A new worktree may fetch and run the project's setup before the agent even starts.
NEW_WORKTREE_GRACE_MS = 60_000
MAX_TIMEOUT_MS = 24 * 60 * 60_000
RECEIPT_READ_TIMEOUT_S = 5.0


def client_timeout_s(timeout_ms: int | None, *, new_worktree: bool = False) -> float:
    extra = NEW_WORKTREE_GRACE_MS if new_worktree else 0
    return ((timeout_ms or READY_TIMEOUT_MS) + CLIENT_GRACE_MS + extra) / 1000


def _worktree_params(a: argparse.Namespace) -> Fields:
    """No --worktree: yours (`current`), except that --terminal starts in that terminal's own
    workspace and --retry-of in the retried worker's; the daemon picks those.
    # tmp/orca/src/main/runtime/rpc/methods/orchestration/worker/worker-start-method.ts:180"""
    wt = a.worktree
    if wt is None and (a.terminal or a.retry_of):
        creates = any(getattr(a, f) is not None for f in CREATION_FLAGS)
    else:
        creates = wt in NEW_WORKTREE
    if creates:
        if a.terminal:
            raise invalid("--terminal cannot combine with new-worktree creation.")
        params = drop(
            new_worktree=True if a.retry_of else None,  # else the retry runs where the first did
            worktree_name=a.name,
            base_branch=a.base_branch,
            display_name=a.display_name,
            comment=a.comment,
            setup=a.setup,
        )
        if a.repo:
            from pepo.cli.project import resolve_project

            params["project_id"] = resolve_project(a.repo.removeprefix("id:"))["id"]
        return params
    if any(getattr(a, f) is not None for f in CREATION_FLAGS):
        raise invalid(
            "Creation and setup options (--name, --repo, --base-branch, --display-name, --comment,"
            " --setup) apply only to new-child or new-top-level worktrees."
        )
    if wt is None and (a.terminal or a.retry_of):
        return {}
    if wt is None or wt == "current":
        return {"worktree_id": _current_worktree()}
    from pepo.cli.worktree import resolve_worktree

    return {"worktree_id": resolve_worktree(wt)["id"]}


def _current_worktree() -> str:
    """The caller's own. A pepo terminal has it in its environment; a chat works in its folder."""
    known = os.environ.get("PEPO_WORKTREE_ID")
    if known:
        return known
    from pepo.cli._common import call

    here = os.path.realpath(os.getcwd())
    inside = [
        w
        for w in call("worktree.list")["worktrees"]
        if here == w["path"] or here.startswith(w["path"].rstrip("/") + "/")
    ]
    if not inside:
        raise invalid(
            "--worktree current: you are not in a pepo worktree. Pass --worktree <selector>,"
            " or --worktree new-child --repo <project> for a new one."
        )
    return max(inside, key=lambda w: len(w["path"]))["id"]


def _params(a: argparse.Namespace) -> Fields:
    spec = read_text(a, "spec")
    if a.task and spec is not None:
        raise invalid("--task and --spec are mutually exclusive.")
    if a.retry_of and spec is not None:
        raise invalid(
            "--retry-of needs --task <task_id> naming the failed Task; --spec creates a new one."
        )
    if not a.task and not (spec or "").strip():
        raise invalid("Missing --task or --spec (or --spec-file).")
    if a.terminal and a.agent:
        raise invalid(
            "--terminal continues the agent already running there, in its current conversation."
            " To start fresh, use --worktree or --agent without --terminal."
        )
    if a.terminal and (a.model or a.effort):
        raise invalid("--model and --effort cannot be applied when reusing an existing terminal.")
    if a.terminal and a.surface:
        raise invalid("--surface cannot be applied when reusing an existing terminal.")
    if a.effort and not a.model:
        raise invalid("--effort requires --model.")
    if a.for_message is not None and not a.for_message.strip():
        raise invalid("--for needs a message id.")
    if a.timeout_ms and a.timeout_ms > MAX_TIMEOUT_MS:
        raise invalid(f"--timeout-ms must be at most {MAX_TIMEOUT_MS}.")
    agent = a.agent
    if agent is None and not a.terminal and not a.retry_of:
        agent = os.environ.get("PEPO_DEFAULT_AGENT") or None
    return drop(
        task_id=a.task,
        spec=spec if not a.task else None,
        title=a.task_title,
        deps=task_deps(a.deps),
        parent_id=a.parent,
        run_id=a.run,
        agent=agent,
        mode=a.surface,  # None: the daemon decides (a bot's worker is a chat)
        model=a.model,
        effort=a.effort,
        terminal_id=a.terminal,
        retry_of=a.retry_of,
        keep_open=True if a.keep_open else None,
        item=a.item,
        for_message=a.for_message,
        timeout_ms=a.timeout_ms,
        **_worktree_params(a),
    )


def _start(a: argparse.Namespace) -> int:
    params = _params(a)
    timeout = client_timeout_s(a.timeout_ms, new_worktree="worktree_id" not in params)
    try:
        res = mutate(a, "worker-start", params, timeout=timeout)
    except Failure as f:
        res = _reconcile(a, f)
    failure = start_failure(res)
    kept = _not_kept_open(a, res) if failure is None or failure.exit_code == 0 else None
    code = emit(a, started_fields(res), record=res, failure=failure)
    if kept is not None:
        # the worker runs either way, so this never says to start it again
        kept.report(as_json=False)
        return kept.exit_code
    # --full exits 1 for anything but ready (tmp/orca/src/cli/specs/orchestration-worker-specs.ts:59)
    return 1 if a.full and is_unobserved(res) else code


def _reconcile(a: argparse.Namespace, f: Failure) -> Fields:
    """The answer was lost: ask once, quickly, whether the start landed. A recorded outcome is
    printed as if it had arrived; otherwise the recovery text, with the Dispatch when the daemon
    already knows it. # tmp/orca/src/cli/orchestration/workers/worker-start-timeout.ts:12-94"""
    if f.code != "outcome_unknown" or a.retry_request or not f.data:
        raise f
    request_id = f.data["requestId"]
    try:
        shown = query("request-show", {"request_id": request_id}, RECEIPT_READ_TIMEOUT_S)
    except Failure:
        raise f from None
    receipt = shown.get("receipt")
    if shown.get("method") != "orchestration.worker-start":
        raise f
    if shown.get("state") == "completed" and isinstance(receipt, dict):
        if isinstance(receipt.get("dispatch"), dict) and receipt["dispatch"].get("id"):
            return receipt
    dispatch_id = accepted_dispatch(receipt) if shown.get("state") == "pending" else None
    if dispatch_id is None:
        raise f
    step = (
        f"Run `{command('worker-show', '--dispatch', dispatch_id)}` to check this worker's launch."
    )
    raise Failure(
        f.code,
        f"pepo accepted worker {dispatch_id}. Its launch outcome is still unconfirmed.",
        exit_code=f.exit_code,
        detail=[step, "Do not start this Task again."],
        data={
            **f.data,
            "dispatch": dispatch_id,
            "recovery": {
                **f.data["recovery"],
                "dispatch": dispatch_id,
                "disposition": "in_progress",
                "queryCommand": command("worker-show", "--dispatch", dispatch_id),
            },
            "nextSteps": [step],
        },
    )


def _not_kept_open(a: argparse.Namespace, res: Fields) -> Failure | None:
    """# worker-launch-handler.ts:128-146"""
    d = res["dispatch"]
    if not a.keep_open or d.get("keep_open"):
        return None
    keep = command("worker-keep-open", "--dispatch", d["id"])
    return Failure(
        "not_kept_open", f"{d['id']} started but was not kept open. Run `{keep}`.", exit_code=1
    )


def register(sub: Any) -> None:
    c = sub.add_parser(
        "worker-start",
        help="start one supervised worker agent",
        description="Start one worker on a Task. With --spec and no Run bound to you, a new Run is"
        " made and named after the Task's title. Finished workers close on their own unless"
        " started with --keep-open; one started in a new worktree is kept open unless a bot"
        " started it.",
    )
    c.add_argument("--task", type=bare_id("task"), metavar="<task_id>", help="an existing Task")
    c.add_argument("--spec", help="the work, in full; makes a new Task")
    c.add_argument("--spec-file", metavar="<path|->")
    c.add_argument("--task-title", help="a few words that name the worker in lists")
    c.add_argument("--deps", metavar="<json_array>", help="Task ids the new Task depends on")
    c.add_argument("--parent", type=bare_id("task"), metavar="<task_id>")
    c.add_argument("--run", type=bare_id("run"), metavar="<run_id>", help="default: your Run")
    c.add_argument("--agent", help="claude | codex | fake (default: claude)")
    c.add_argument("--model", help="model for the worker agent")
    c.add_argument("--effort", metavar="<level>", help="needs --model")
    c.add_argument(
        "--surface",
        choices=["terminal", "chat"],
        help="default: a chat when a bot starts it, else a terminal",
    )
    c.add_argument(
        "--terminal",
        type=bare_id("terminal"),
        metavar="<terminal_id>",
        help="give the Task to the agent already open there; pepo never closes that terminal",
    )
    c.add_argument(
        "--worktree",
        metavar="current|new-child|new-top-level|<selector>",
        help="default: current (yours); with --terminal or --retry-of, where that agent works",
    )
    c.add_argument("--name", help="new worktree: its name (default: a sea creature)")
    c.add_argument("--repo", metavar="<project>", help="new worktree: its project (default: yours)")
    c.add_argument("--base-branch", metavar="<ref>", help="new worktree: what it starts from")
    c.add_argument("--display-name", help="new worktree: its name in lists")
    c.add_argument("--comment", help="new worktree: a memo shown with it")
    c.add_argument("--setup", choices=["run", "skip", "inherit"], help="new worktree: setup hook")
    c.add_argument(
        "--retry-of",
        type=bare_id("dispatch"),
        metavar="<dispatch_id>",
        help="with --task: the newest failed try; its failure count carries on",
    )
    c.add_argument("--keep-open", action="store_true", help="do not close it after it reports")
    c.add_argument("--item", type=positive_int, metavar="<n>", help="link it to this bot item")
    c.add_argument(
        "--for", dest="for_message", metavar="<message_id>", help="the question it is to answer"
    )
    c.add_argument(
        "--timeout-ms",
        type=positive_int,
        metavar="<n>",
        help="how long its agent may take to start",
    )
    remote(c, "--on")
    common(c, _start, mutates=True)
