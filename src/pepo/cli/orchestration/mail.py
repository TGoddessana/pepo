"""send reply ask check inbox. # tmp/orca/src/cli/orchestration/messages/*.ts

Mail is printed with pepo.orchestration.text's banners, the form every agent already reads in a
chat turn; everything else is the short field text."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from pepo.contracts.status import MessagePriority, MessageType

from .flags import bare_id, common, invalid, positive_int, read_text, remote
from .output import Failure, Fields, drop, emit, escape_control, one_line, with_trailer
from .start import client_timeout_s
from .transport import READ_TIMEOUT_S, mutate, query
from .views import command, start_failure, started_fields

TYPES = [t.value for t in MessageType]
# mail that belongs to one Dispatch (tmp/orca/src/shared/rpc-contract/orchestration/
# orchestration-params.ts:16-25)
LIFECYCLE = ("worker_done", "heartbeat", "escalation", "decision_gate")

# A worker reports once, right before its turn ends (message-send-handler.ts:45,193-199).
WORKER_DONE_RETRY_S = 120.0

# tmp/orca/src/shared/orchestration/mailbox/orchestration-ask-timeout.ts:1-2
WAIT_DEFAULT_MS = 600_000
WAIT_MAX_MS = 1_800_000
WAIT_GRACE_S = 30.0

INTERRUPT_UNAVAILABLE = "unavailable; sent as normal mail"
INBOX_PREVIEW_CHARS = 200


# ------------------------------------------------------------------ send


def _payload(a: argparse.Namespace) -> Fields | None:
    """# message-payload.ts:4-60"""
    fields = drop(
        task_id=a.task_id,
        dispatch_id=a.dispatch_id,
        outcome=a.outcome,
        report_path=a.report_path,
        phase=a.phase,
    )
    if a.files_modified:
        fields["files_modified"] = [f.strip() for f in a.files_modified.split(",") if f.strip()]
    if a.payload is None:
        return fields or None
    if fields:
        raise invalid("Use either --payload or structured payload flags, not both.")
    try:
        payload = json.loads(a.payload)
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise invalid("--payload takes a JSON object.")
    return payload


def _check_send(a: argparse.Namespace, body: str | None, outcome: Any) -> None:
    """What can never be delivered is refused before anything is sent.
    # send-params.ts:70-127, message-send-handler.ts:62-112"""
    to = a.to or ""
    if a.type == "worker_done":
        if not (body or "").strip():
            raise invalid(
                "worker_done body is empty, so nothing was sent. Pass the completion summary with"
                " --body or --body-file."
            )
        if outcome not in ("succeeded", "failed"):
            raise invalid("worker_done requires --outcome succeeded or --outcome failed.")
    elif a.outcome is not None:
        raise invalid("--outcome is only valid with --type worker_done.")
    if a.type in LIFECYCLE and to.startswith("@"):
        raise invalid(
            f"{a.type} messages belong to one exact Dispatch and cannot target a group address."
        )
    worker = to.startswith("dispatch:") and len(to) > len("dispatch:")
    if a.interrupt:
        if a.delivery == "immediate":
            raise invalid("--delivery immediate cannot be combined with --interrupt.")
        if a.type in LIFECYCLE:
            raise invalid(f"--interrupt cannot be used with --type {a.type}.")
        if not worker:
            raise invalid("--interrupt requires --to dispatch:<id>.")
    if a.for_message is not None:
        if not a.for_message.strip():
            raise invalid("--for needs a message id.")
        if a.type in LIFECYCLE:
            raise invalid(f"--for cannot be used with --type {a.type}.")
        if not worker:
            raise invalid("--for requires --to dispatch:<id>.")
    if a.delivery == "immediate":
        if a.type in LIFECYCLE:
            raise invalid(f"--delivery immediate cannot be used with --type {a.type}.")
        if a.item is not None:
            raise invalid("--delivery immediate cannot be combined with --item.")
        if not worker:
            raise invalid("--delivery immediate requires --to dispatch:<id>.")


def _send(a: argparse.Namespace) -> int:
    body = read_text(a, "body")
    payload = _payload(a)
    _check_send(a, body, (payload or {}).get("outcome"))
    params = drop(
        to=a.to or "coordinator",
        subject=a.subject,
        body=body or "",
        type=a.type,
        priority=a.priority,
        run_id=a.run,
        thread_id=a.thread_id,
        payload=payload,
        interrupt=True if a.interrupt else None,
        delivery=a.delivery,
        chat=a.chat,
        item=a.item,
        files=[os.path.abspath(os.path.expanduser(f)) for f in a.file or []] or None,
        for_message=a.for_message,
    )
    res = mutate(
        a,
        "send",
        params,
        # a send to a finished worker starts its follow-up, which waits as worker-start does
        # (tmp/orca/src/cli/runtime/client.ts:208-211)
        timeout=client_timeout_s(None),
        retry_for_s=WORKER_DONE_RETRY_S if a.type == "worker_done" else 0,
    )
    if a.interrupt and not res.get("interrupt"):
        res = {**res, "interrupt": INTERRUPT_UNAVAILABLE}
    follow_up = res.get("follow_up")
    if follow_up:
        merged = {
            **follow_up,
            "warnings": [*(follow_up.get("warnings") or []), *(res.get("warnings") or [])],
            "next": res.get("next") or follow_up.get("next"),
        }
        fields = {**started_fields(merged), **drop(interrupt=res.get("interrupt"))}
        return emit(a, fields, record=res, failure=start_failure(merged))
    return emit(a, _sent_fields(a.to, res), record=res)


def _sent_fields(to: str | None, res: Fields) -> Fields:
    """The message repeats what the caller just sent; only its id is new."""
    m, group = res.get("message"), res.get("messages") or []
    sent: Fields
    if m is not None:
        sent = {"message": m["id"], "to": to or m["to_handle"]}
    else:
        sent = {"messages": [x["id"] for x in group], "to": to, "recipients": len(group)}
    return {
        **drop(**sent),
        **drop(
            warnings=res.get("warnings") or None,
            interrupt=res.get("interrupt"),
            next=res.get("next"),
        ),
    }


def _reply(a: argparse.Namespace) -> int:
    body = read_text(a, "body", required=True)
    if not (body or "").strip():
        raise invalid("The reply's body is empty.")
    params = drop(message_id=a.id, body=body, type=a.type)
    res = mutate(a, "reply", params, timeout=client_timeout_s(None))
    return emit(a, _sent_fields(None, res), record=res)


# ------------------------------------------------------------------ ask


def _ask(a: argparse.Namespace) -> int:
    """# question-handler.ts:38-120, ask-agent-view.ts:38-126"""
    if (a.question is None) == (a.resume is None):
        raise invalid("Choose exactly one of --question or --resume.")
    if a.question is not None and not a.question.strip():
        raise invalid("--question is empty.")
    if a.resume and a.options:
        raise invalid("--options is only valid when creating a new question.")
    wait_ms = _wait_ms(a.timeout_ms)
    # a new question returns at once; --wait and --resume block until the answer
    wait_s = math.ceil(wait_ms / 1000) if a.wait or a.resume else 0
    params = drop(
        question=a.question,
        resume=a.resume,
        options=[o.strip() for o in (a.options or "").split(",") if o.strip()] or None,
    )
    params["timeout_s"] = wait_s
    # a finished worker's question waits in the daemon even without --wait (orca: ask-methods.ts:194)
    res = mutate(a, "ask", params, timeout=math.ceil(wait_ms / 1000) + WAIT_GRACE_S)
    message = res.get("message_id") or a.resume
    timed_out = bool(res.get("timed_out"))
    answer = res.get("answer")
    nxt = res.get("next")
    failure = None
    if timed_out:
        waited = (wait_s or math.ceil(wait_ms / 1000)) * 1000
        resume = (
            command("ask", "--resume", message, "--timeout-ms", str(waited)) if message else None
        )
        nxt = f"Resume waiting; do not ask again: {resume}" if resume else nxt
        failure = Failure(
            "ask_timeout",
            f"ask timeout after {waited}ms; question {message or '(unknown id)'} is still pending."
            + ("" if resume else " Its answer comes as mail; do not ask again."),
            exit_code=1,
        )
    fields = drop(
        answer=answer,
        message=message,
        pending=True if answer is None and not timed_out else None,
        timedOut=True if timed_out else None,
        next=nxt,
    )
    if answer is not None:
        text = escape_control(answer)
    else:
        name = f"Question {message}" if message else "Question"
        status = f"{name} is still pending." if timed_out else f"{name} sent."
        text = with_trailer(status, drop(next=nxt))
    return emit(a, fields, record=res, text=text, full_text=text, failure=failure)


def _wait_ms(given: int | None) -> int:
    if given is not None and given > WAIT_MAX_MS:
        raise invalid(
            f"--timeout-ms must be at most {WAIT_MAX_MS} (30 minutes) per wait. For a longer wait,"
            " run the command again after a timeout."
        )
    return given or WAIT_DEFAULT_MS


# ------------------------------------------------------------------ check, inbox


def _keepalive_interval_s() -> float:
    """PEPO_KEEPALIVE_INTERVAL_MS overrides the 15 s (tests). # check-keepalive.ts:1-14"""
    try:
        ms = float(os.environ.get("PEPO_KEEPALIVE_INTERVAL_MS") or 15_000)
    except ValueError:
        ms = 15_000
    return (ms if ms > 0 else 15_000) / 1000


@contextmanager
def keepalive(deadline_ms: int) -> Iterator[None]:
    """One JSON line to stderr every 15 s, so the caller can tell that the wait is alive.
    # check-keepalive.ts:16-32"""
    started = time.monotonic()
    done = threading.Event()
    interval = _keepalive_interval_s()

    def beat() -> None:
        while not done.wait(interval):
            elapsed = int((time.monotonic() - started) * 1000)
            line = {"_keepalive": True, "elapsedMs": elapsed, "deadlineMs": deadline_ms}
            print(json.dumps(line), file=sys.stderr, flush=True)

    t = threading.Thread(target=beat, daemon=True)
    t.start()
    try:
        yield
    finally:
        done.set()
        t.join(timeout=1)


def _check(a: argparse.Namespace) -> int:
    if sum((a.unread, a.peek, a.all)) > 1:
        raise invalid("Choose at most one message read mode: --unread, --peek, or --all.")
    types = [t.strip() for t in (a.types or "").split(",") if t.strip()]
    unknown = [t for t in types if t not in TYPES]
    if unknown:
        raise invalid(f"unknown --types {', '.join(unknown)}; use {', '.join(TYPES)}.")
    wait_ms = _wait_ms(a.timeout_ms)
    params = drop(
        peek=True if a.peek else None,
        all=True if a.all else None,
        types=types or None,
        wait=True if a.wait else None,
        timeout_ms=wait_ms if a.wait else None,
    )
    if a.wait:
        with keepalive(wait_ms):
            res = mutate(a, "check", params, timeout=wait_ms / 1000 + WAIT_GRACE_S)
    else:
        res = mutate(a, "check", params, timeout=READ_TIMEOUT_S)
    messages = res["messages"]
    trailer = drop(next=res.get("next"))
    timed_out = bool(res.get("timed_out"))
    fields = {
        "messages": [_message_view(m, mailbox=a.all) for m in messages],
        **drop(timedOut=True if timed_out else None),
        **trailer,
    }
    if messages:
        text = _banners(messages)
    else:
        text = "Wait timed out; no messages were consumed." if timed_out else "No messages."
    text = with_trailer(text, trailer)
    return emit(a, fields, record=res, text=text, full_text=text)


def _banners(messages: list[Fields]) -> str:
    from pepo.contracts.models import Message
    from pepo.orchestration.text import format_messages_for_injection

    return escape_control(
        format_messages_for_injection([Message.model_validate(m) for m in messages])
    )


def _message_view(m: Fields, *, mailbox: bool = False) -> Fields:
    """A message as an agent acts on it. The payload stays nested: what a sender wrote must not
    stand in for pepo's own fields. # message-agent-views.ts:44-78"""
    return drop(
        id=m["id"],
        type=m["type"],
        **{"from": m["from_handle"]},
        fromWorktree=m.get("from_worktree_name"),
        to=m["to_handle"] if mailbox else None,
        subject=m["subject"],
        body=m.get("body") or None,
        priority=m["priority"] if m.get("priority") not in (None, "normal") else None,
        handled=bool(m.get("read")) if mailbox else None,
        payload=m.get("payload") or None,
    )


def _inbox(a: argparse.Namespace) -> int:
    params = drop(unread_only=a.unread, handle=a.terminal, run_id=a.run, limit=a.limit)
    res = query("inbox", params)
    # the newest ones, also from a daemon that has no limit of its own
    messages = res["messages"][-a.limit :]
    trailer = drop(next=res.get("next"))
    fields = {"messages": [_preview(m) for m in messages], **trailer}
    rows = "\n".join(_inbox_row(m) for m in messages) or "No messages."
    whole = _banners(messages) if messages else rows
    return emit(
        a,
        fields,
        record={**res, "messages": messages},
        text=with_trailer(rows, trailer),
        full_text=with_trailer(whole, trailer),
    )


def _preview_body(body: str) -> str:
    if len(body) <= INBOX_PREVIEW_CHARS:
        return body
    return f"{body[:INBOX_PREVIEW_CHARS]}… (truncated; --full)"


def _preview(m: Fields) -> Fields:
    """inbox is history, not delivery: rows preview the body and keep only the payload's ids.
    # message-inbox-handlers.ts:116-145"""
    view = _message_view(m, mailbox=True)
    if "body" in view:
        view["body"] = _preview_body(view["body"])
    ids = {
        k: v
        for k, v in (view.pop("payload", None) or {}).items()
        if k.endswith("_id") and isinstance(v, str) and len(v) <= 64
    }
    return {**view, "payload": ids} if ids else view


def _inbox_row(m: Fields) -> str:
    """`*` marks mail no check has handled."""
    v = _preview(m)
    sender = v["from"] + (f" [{v['fromWorktree']}]" if "fromWorktree" in v else "")
    head = f"{' ' if v['handled'] else '*'} {v['id']}  {v['type']:<12} {sender} -> {v['to']}"
    head += "".join(f" {k}={x}" for k, x in v.get("payload", {}).items())
    body = one_line(v.get("body"), INBOX_PREVIEW_CHARS + len("… (truncated; --full)"))
    line = f"    {v['subject']}" + (f"  · {body}" if body else "")
    return f"{escape_control(head, line_breaks=True)}\n{escape_control(line, line_breaks=True)}"


# ------------------------------------------------------------------ flags


def register(sub: Any) -> None:
    c = sub.add_parser(
        "send",
        help="send mail to an agent, or more work to a finished worker",
        description="Without --to, a worker's mail goes to its coordinator. --to dispatch:<id>"
        " reaches a worker in any state: a finished one takes it as a new Task. Groups (@all,"
        " @idle, @<agent>, @worktree:<id>) reach the workers of your own Run. worker_done needs"
        " --outcome: failed means only that the worker could not finish; finished work is"
        " succeeded even when results are bad.",
    )
    c.add_argument(
        "--to",
        metavar="<handle>",
        help="dispatch:<id> | run:<id> | terminal:<id> | chat:<id> | bot:<name> | @<group>",
    )
    c.add_argument("--subject", required=True)
    c.add_argument("--body")
    c.add_argument("--body-file", metavar="<path|->")
    c.add_argument("--type", default="status", choices=TYPES)
    c.add_argument("--priority", default="normal", choices=[p.value for p in MessagePriority])
    c.add_argument(
        "--interrupt",
        action="store_true",
        help="stop the worker's current turn so this is its next input",
    )
    c.add_argument(
        "--delivery",
        choices=["queue", "immediate"],
        help="immediate: refuse a busy or finished worker instead of waiting (default: queue)",
    )
    c.add_argument(
        "--chat", metavar="<id|new>", help="with bot:<name>: the chat it lands in (default: Home)"
    )
    c.add_argument(
        "--item",
        type=positive_int,
        metavar="<n>",
        help="with bot:<name>: the item it is about; with dispatch:<id>: its follow-up's item",
    )
    c.add_argument("--file", action="append", metavar="<path>", help="attach a file (repeatable)")
    c.add_argument(
        "--for",
        dest="for_message",
        metavar="<message_id>",
        help="with dispatch:<id>: the question the worker is to answer",
    )
    c.add_argument("--run", type=bare_id("run"), metavar="<run_id>")
    c.add_argument("--thread-id", metavar="<message_id>")
    c.add_argument("--payload", metavar="<json>")
    c.add_argument("--task-id", metavar="<task_id>")
    c.add_argument("--dispatch-id", metavar="<dispatch_id>")
    c.add_argument("--outcome", choices=["succeeded", "failed"], help="with --type worker_done")
    c.add_argument("--files-modified", metavar="<csv>")
    c.add_argument("--report-path", metavar="<path>")
    c.add_argument("--phase")
    remote(c, "--on", "--on-client")
    common(c, _send, mutates=True)

    c = sub.add_parser("reply", help="reply to a message")
    c.add_argument("--id", required=True, metavar="<message_id>")
    c.add_argument("--body")
    c.add_argument("--body-file", metavar="<path|->")
    c.add_argument("--type", choices=TYPES)
    c.add_argument("--run", help=argparse.SUPPRESS)  # orca; the message already names its Run
    remote(c, "--on")
    common(c, _reply, mutates=True)

    c = sub.add_parser(
        "ask",
        help="ask your coordinator; pepo wakes you with the answer",
        description="A new question returns at once: end your turn, and pepo wakes you with the"
        " answer. --wait and --resume block until the answer instead; a timeout leaves the"
        " question pending.",
    )
    c.add_argument("--question")
    c.add_argument("--resume", metavar="<message_id>", help="wait again on this open question")
    c.add_argument("--options", metavar="<csv>", help="the choices, separated by commas")
    c.add_argument("--wait", action="store_true", help="block until the answer")
    c.add_argument(
        "--timeout-ms", type=positive_int, metavar="<n>", help="default 600000, at most 1800000"
    )
    c.add_argument("--to", help=argparse.SUPPRESS)  # orca; a worker has one coordinator
    c.add_argument("--run", help=argparse.SUPPRESS)
    common(c, _ask, mutates=True)

    c = sub.add_parser(
        "check",
        help="read your new mail and mark it handled",
        description="Prints your unread mail, oldest first, and marks it handled. A script that"
        " only watches must use --peek, or it takes mail the agent never sees. --types wakes"
        " --wait and filters --peek and --all; a plain check always returns all new mail.",
    )
    c.add_argument("--peek", action="store_true", help="show new mail without marking it")
    c.add_argument("--all", action="store_true", help="show recent mail, read or not")
    c.add_argument("--unread", action="store_true", help=argparse.SUPPRESS)  # orca: the default
    c.add_argument("--types", metavar="<type,...>")
    c.add_argument(
        "--wait",
        action="store_true",
        help="block until a message comes; a JSON line goes to stderr every 15 s meanwhile",
    )
    c.add_argument(
        "--timeout-ms", type=positive_int, metavar="<n>", help="default 600000, at most 1800000"
    )
    # orca: pepo knows the caller, marks what it returns, and prints mail one way
    for flag in ("--terminal", "--run", "--ack"):
        c.add_argument(flag, help=argparse.SUPPRESS)
    c.add_argument("--format", action="store_true", help=argparse.SUPPRESS)
    common(c, _check, mutates=True)

    c = sub.add_parser(
        "inbox",
        help="show past mail, also what check already handled",
        description="Rows preview each body; --full prints whole messages. run:<id> is a Run's"
        " coordinator mailbox and dispatch:<id> a worker's, also after it closed.",
    )
    c.add_argument(
        "--terminal",
        metavar="<mailbox>",
        help="run:<id> | dispatch:<id> | terminal:<id> | chat:<id>",
    )
    c.add_argument("--run", type=bare_id("run"), metavar="<run_id>", help="all mail in that Run")
    c.add_argument("--limit", type=positive_int, default=50, metavar="<n>", help="default 50")
    c.add_argument("--unread", action="store_true", help="only mail no check has handled")
    common(c, _inbox)
