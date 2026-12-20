"""`pepo sessions` and `pepo search`: your agents' past sessions (docs/11 section 3; orca's Agent
Session History and its `orca search`, tmp/orca/src/cli/specs/search.ts).

  pepo sessions [list] [--scope all|project|workspace] [--project <id>] [--worktree <id>]
                [--agent <agent>] [--sort updated|created] [--query <text>] [--limit N]
                [--json]
  pepo sessions search <query...> [--sort relevance|newest] [same filters]     (also: pepo search)
  pepo sessions show <id> [--tools] [--limit N] [--offset N] [--json]
  pepo sessions show <id> --subagent <agent id>          (a Claude Task's own transcript)
  pepo sessions subagents <id> [--json]                  (Claude Task transcripts of a session)
  pepo sessions resume <id> [--worktree <id>]
  pepo sessions delete <id> [--yes] [--json]             (to the Trash; Codex, OpenCode 2 by CLI)
  pepo sessions index [status|on|off|clear|rebuild] [--days N | --all-history]

A query may hold `repo:<name>` and `path:<text>` to narrow by project and folder, and a "quoted
phrase". Searching inside sessions is off until `pepo sessions index on`.
"""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from pepo.cli._common import call, drop_none
from pepo.contracts.p5_data import SESSION_AGENT_LABELS as AGENTS  # orca's labels
from pepo.usage import format as f


def _json(data: Any) -> int:
    print(json.dumps(data, indent=2, ensure_ascii=False))
    return 0


def _filters(a: argparse.Namespace) -> dict[str, Any]:
    scope = a.scope
    worktree = a.worktree or (os.environ.get("PEPO_WORKTREE_ID") if scope == "workspace" else None)
    if a.worktree and scope == "all":
        scope = "workspace"
    if a.project and scope == "all":
        scope = "project"
    return drop_none(
        {"scope": scope, "worktree_id": worktree, "project_id": a.project, "agent": a.agent}
    )


def session_line(s: dict[str, Any]) -> str:
    when = f.ago(s.get("updated_at") or s["modified_at"])
    where = s.get("project_label") or "-"
    return f"{s['id']}  {AGENTS.get(s['agent'], s['agent'])}  {when}  {where}  {s['title']}"


def _status_line(st: dict[str, Any]) -> str:
    if not st["enabled"]:
        return f"Search inside sessions: Off  ({st['sessions']} sessions listed)"
    window = f"last {st['history_days']} days" if st.get("history_days") else "all history"
    state = "Scanning" if st["scanning"] else f"Updated {f.ago(st.get('last_scan_at'))}"
    return (
        f"Search inside sessions: On  {st['indexed_sessions']} of {st['sessions']} sessions,"
        f" {st['indexed_messages']} messages, {window}, {st['size_bytes'] // 1024} KB  {state}"
    )


def _list(a: argparse.Namespace) -> int:
    res = call(
        "sessions.list",
        {**_filters(a), "sort": a.sort, "limit": a.limit, "refresh": not a.no_refresh,
         **drop_none({"query": a.query})},
    )  # fmt: skip
    if a.json:
        return _json(res)
    for s in res["sessions"]:
        print(session_line(s))
    more = res["total"] - len(res["sessions"])
    if more > 0:
        print(f"Show {more} more: --limit {res['total']}")
    if not res["sessions"]:
        print("No sessions found.")
    return 0


def _search(a: argparse.Namespace) -> int:
    query = " ".join(a.query)
    res = call("sessions.search", {**_filters(a), "query": query, "sort": a.sort, "limit": a.limit})
    if a.json:
        return _json(res)
    if not res["status"]["enabled"] and not res["hits"]:
        print("Search inside sessions is off. Turn it on with: pepo sessions index on")
        return 1
    for hit in res["hits"]:
        print(session_line(hit["session"]))
        if hit.get("snippet"):
            more = f"  (+{hit['matches'] - 1} more)" if hit["matches"] > 1 else ""
            print(f"    {hit['role']}: {hit['snippet']}{more}")
    if not res["hits"]:
        print("No sessions match.")
    elif res["total"] > len(res["hits"]):
        print(f"Show {res['total'] - len(res['hits'])} more: --limit {res['total']}")
    print(
        "Next: pepo sessions show <id>   pepo sessions resume <id>" if res["hits"] else "", end=""
    )
    if res["hits"]:
        print()
    return 0


def _show(a: argparse.Namespace) -> int:
    res = call(
        "sessions.show",
        drop_none(
            {
                "id": a.id,
                "tools": a.tools,
                "limit": a.limit,
                "offset": a.offset,
                "subagent": a.subagent,
            }
        ),
    )
    if a.json:
        return _json(res)
    s = res["session"]
    print(s["title"])
    meta = [AGENTS.get(s["agent"], s["agent"]), s.get("model") or "", s.get("cwd") or "",
            s.get("branch") or "", f"{f.tokens(s['total_tokens'])} tokens"]  # fmt: skip
    print("  ".join(m for m in meta if m))
    if s.get("resume_command") and not a.subagent:
        print(f"Resume: {s['resume_command']}")
    if s.get("subagents") and not a.subagent:
        print(f"Subagents: {s['subagents']}  (pepo sessions subagents {s['id']})")
    for m in res["messages"]:
        print(f"\n[{m['index']}] {m['role']}")
        print(m["text"])
    shown = a.offset + len(res["messages"])
    if shown < res["total"]:
        print(f"\nShow {res['total'] - shown} more: --offset {shown}")
    return 0


def _resume(a: argparse.Namespace) -> int:
    res = call("sessions.resume", drop_none({"id": a.id, "worktree_id": a.worktree}))
    if a.json:
        return _json(res)
    what = f"agent {res['agent_session_id']}" if res.get("agent_session_id") else "a terminal"
    print(f"Resumed in {what} of worktree {res['worktree_id']} ({res['command']})")
    print(f"Next: pepo attach {res['terminal_id']}" if res.get("terminal_id") else "", end="")
    if res.get("terminal_id"):
        print()
    return 0


def _subagents(a: argparse.Namespace) -> int:
    res = call("sessions.subagents", {"id": a.id})
    if a.json:
        return _json(res)
    for sub in res["subagents"]:
        when = f.ago(sub.get("updated_at") or sub["modified_at"])
        kind = f"  {sub['agent_type']}" if sub.get("agent_type") else ""
        status = f"  [{sub['status']}]" if sub.get("status") else ""
        print(f"{sub['agent_id']}{kind}{status}  {when}  {sub['title']}")
    if not res["subagents"]:
        print("This session has no subagent transcripts.")
    else:
        print(f"Next: pepo sessions show {res['parent']['id']} --subagent <agent id>")
    return 0


def _delete(a: argparse.Namespace) -> int:
    if not a.yes and not a.json:
        shown = call("sessions.show", {"id": a.id, "limit": 1})["session"]
        print(f"{AGENTS.get(shown['agent'], shown['agent'])}: {shown['title']}")
        print(shown["file_path"])
        if not shown.get("can_delete"):
            print("pepo cannot delete this agent's sessions. Delete it in the agent.")
            return 1
        try:
            answer = input("Delete this session? It moves to the Trash. [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("Not deleted.")
            return 1
    res = call("sessions.delete", {"id": a.id})
    if a.json:
        _json(res)
        return 0 if res["outcome"] == "deleted" else 1
    if res["outcome"] == "deleted":
        where = "moved to the Trash" if res.get("trashed") else "deleted by the agent"
        print(f"Session {where}.")
        return 0
    print(res.get("message") or res.get("reason") or "The session was not deleted.")
    return 1


def _index(a: argparse.Namespace) -> int:
    action = a.action
    if action == "on" or (action == "status" and (a.days or a.all_history)):
        params: dict[str, Any] = {"enabled": True} if action == "on" else {}
        if a.all_history:
            params["all_history"] = True
        elif a.days:
            params["history_days"] = a.days
        st = call("sessions.set-search", params)
    elif action == "off":
        st = call("sessions.set-search", {"enabled": False})
    elif action == "clear":
        st = call("sessions.clear-index")
        if not a.json:
            print(
                "Search turned off and search data cleared. Your agent sessions are not affected."
            )
    elif action == "rebuild":
        st = call("sessions.reindex")
    else:
        st = call("sessions.status")
    if a.json:
        return _json(st)
    print(_status_line(st))
    return 0


def _add_filters(p: argparse.ArgumentParser) -> None:
    p.add_argument("--scope", choices=["all", "project", "workspace"], default="all")
    p.add_argument("--project", help="a pepo project id (scope project)")
    p.add_argument("--worktree", help="a pepo worktree id (scope workspace)")
    p.add_argument("--agent", choices=sorted(AGENTS))
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("--json", action="store_true")


def _add_list(p: argparse.ArgumentParser) -> None:
    _add_filters(p)
    p.add_argument("--sort", choices=["updated", "created"], default="updated")
    p.add_argument("--query", help="narrow by title, folder, branch; repo: and path: work too")
    p.add_argument("--no-refresh", action="store_true", help="do not look for new sessions first")
    p.set_defaults(func=_list)


def _add_search(p: argparse.ArgumentParser) -> None:
    p.add_argument("query", nargs="+", help='words, a "quoted phrase", repo:<name>, path:<text>')
    _add_filters(p)
    p.add_argument("--sort", choices=["relevance", "newest"], default="relevance")
    p.set_defaults(func=_search)


def register(subparsers: Any) -> None:
    p = subparsers.add_parser("sessions", help="your agents' past sessions: list, search, resume")
    _add_list(p)
    sub = p.add_subparsers(dest="sessions_cmd", metavar="<command>")
    _add_list(sub.add_parser("list", help="past sessions, newest first (the default)"))
    _add_search(sub.add_parser("search", help="search the full text of past sessions"))
    c = sub.add_parser("show", help="print a session's transcript")
    c.add_argument("id")
    c.add_argument("--tools", action="store_true", help="include tool calls and their output")
    c.add_argument("--limit", type=int, default=200)
    c.add_argument("--offset", type=int, default=0)
    c.add_argument("--subagent", help="read this Claude Task transcript of the session")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_show)
    c = sub.add_parser("subagents", help="a Claude session's Task transcripts")
    c.add_argument("id")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_subagents)
    c = sub.add_parser("delete", help="delete a past session (it moves to the Trash)")
    c.add_argument("id")
    c.add_argument("--yes", "-y", action="store_true", help="do not ask first")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_delete)
    c = sub.add_parser("resume", help="take a past session up again in its pepo worktree")
    c.add_argument("id")
    c.add_argument("--worktree", help="resume in this worktree instead of the session's own")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_resume)
    c = sub.add_parser("index", help="search inside sessions: status, on, off, clear, rebuild")
    c.add_argument("action", nargs="?", default="status",
                   choices=["status", "on", "off", "clear", "rebuild"])  # fmt: skip
    c.add_argument("--days", type=int, help="only sessions changed in the last N days")
    c.add_argument("--all-history", action="store_true", help="every session, however old")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_index)
    # orca's own word for it (tmp/orca/src/cli/specs/search.ts)
    _add_search(subparsers.add_parser("search", help="search the full text of past agent sessions"))
