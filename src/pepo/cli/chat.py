"""`pepo chat ...`: structured chat sessions from the shell (mainly for debugging; the TUI is the
real front end). orca has no `orca chat` command, so these names are pepo's own."""

from __future__ import annotations

import argparse
import os
from typing import Any

PERMISSION_MODES = ["default", "acceptEdits", "plan", "bypassPermissions", "dontAsk", "auto"]


def _line(ev: dict[str, Any]) -> str:
    k, d = ev["kind"], ev.get("data") or {}
    if k in ("user_message", "assistant_text", "thinking", "system"):
        who = d.get("author") or ""
        body = " ".join(str(d.get("text", "")).split())
        return f"{k}{' ' + who if who else ''}: {body}"
    if k == "tool_use":
        return f"tool_use {d.get('name')}: {d.get('summary', '')}"
    if k == "tool_result":
        err = " (error)" if d.get("is_error") else ""
        first = (str(d.get("text", "")).splitlines() or [""])[0]
        return f"tool_result{err}: {first}"
    if k == "permission_request":
        return f"permission_request {d.get('request_id')} {d.get('tool_name')}: {d.get('summary')}"
    if k == "question":
        qs = "; ".join(q.get("text", "") for q in d.get("questions", []))
        return f"question {d.get('request_id')}: {qs}"
    if k == "turn_finished":
        extra = f" {d['error']}" if d.get("error") else ""
        return f"turn_finished {d.get('outcome')} {d.get('duration_ms')}ms{extra}"
    return f"{k} {d}" if d else k


def _start(a: argparse.Namespace) -> int:
    from pepo.cli._common import call, drop_none, out

    res = call(
        "chat.start",
        drop_none(
            {
                "cwd": os.path.abspath(a.cwd or os.getcwd()),
                "agent": a.agent,
                "title": a.title,
                "model": a.model,
                "permission_mode": a.permission_mode,
                "system_prompt": a.system_prompt,
                "prompt": a.prompt,
                "resume": a.resume,
            }
        ),
    )
    if a.json:
        out(res)
    else:
        print(res["id"])
    return 0


def _send(a: argparse.Namespace) -> int:
    from pepo.cli._common import call, drop_none

    call("chat.send", drop_none({"chat_id": a.chat_id, "text": a.text, "author": a.author}))
    return 0


def _history(a: argparse.Namespace) -> int:
    from pepo.cli._common import call, out

    res = call("chat.history", {"chat_id": a.chat_id, "after_seq": a.after, "limit": a.limit})
    if a.json:
        out(res)
        return 0
    chat = res["chat"]
    print(
        f"{chat['id']}  {chat['agent']}  {chat['status']}  {chat['permission_mode']}  {chat['cwd']}"
    )
    for ev in res["events"]:
        if ev["kind"] != "status":
            print(f"{ev['seq']:>4}  {_line(ev)}")
    return 0


def _interrupt(a: argparse.Namespace) -> int:
    from pepo.cli._common import call

    call("chat.interrupt", {"chat_id": a.chat_id})
    return 0


def _respond(a: argparse.Namespace) -> int:
    from pepo.cli._common import call, drop_none

    decision = drop_none({"decision": a.decision, "message": a.message})
    call(
        "chat.permission.respond",
        {"chat_id": a.chat_id, "request_id": a.request_id, "decision": decision},
    )
    return 0


def register(subparsers: Any) -> None:
    p = subparsers.add_parser(
        "chat", help="structured chat sessions (Claude, Codex and ACP agents)"
    )
    sub = p.add_subparsers(dest="chat_cmd", metavar="<action>", required=True)

    c = sub.add_parser("start", help="start a chat session")
    c.add_argument("--cwd", help="folder the agent works in (default: here)")
    c.add_argument(
        "--agent",
        default="claude",
        help="an agent that has a chat: claude (default), codex, or an ACP agent's id from"
        " `pepo agent catalog`",
    )
    c.add_argument("--title")
    c.add_argument("--model")
    c.add_argument("--permission-mode", choices=PERMISSION_MODES, default="default")
    c.add_argument("--system-prompt", help="appended to the agent's own system prompt")
    c.add_argument("--resume", help="provider session id to resume")
    c.add_argument("--json", action="store_true")
    c.add_argument("prompt", nargs="?", help="first message")
    c.set_defaults(func=_start)

    c = sub.add_parser("send", help="send a message (queued while a turn runs)")
    c.add_argument("chat_id")
    c.add_argument("text")
    c.add_argument("--author")
    c.set_defaults(func=_send)

    c = sub.add_parser("history", help="print a chat's events")
    c.add_argument("chat_id")
    c.add_argument("--after", type=int, default=0, help="only events after this seq")
    c.add_argument("--limit", type=int, default=500)
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_history)

    c = sub.add_parser("interrupt", help="stop the running turn and cancel open cards")
    c.add_argument("chat_id")
    c.set_defaults(func=_interrupt)

    c = sub.add_parser("respond", help="answer a permission request")
    c.add_argument("chat_id")
    c.add_argument("request_id")
    c.add_argument("decision", choices=["allow_once", "allow_session", "deny"])
    c.add_argument("--message", help="deny: tell the agent why")
    c.set_defaults(func=_respond)
