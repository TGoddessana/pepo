"""`pepo agent ...`: launch, list and stop agents; the catalog, and status hooks (v2.12, docs/10).

pepo agent catalog [--installed] [--json]   every agent pepo can start, and what is installed
pepo agent show <agent> [--json]            one agent: command, chat, permissions, hooks
pepo agent hooks [--json]                   where each agent's status hooks stand
pepo agent hooks install <agent>            keep pepo's hooks in that agent's own config
pepo agent hooks remove <agent>             take them out again
pepo agent models <agent> [--refresh]       the models an ACP agent offers (v2.14)
pepo agent teams [--json]                   Claude Code Agent Teams and their tabs (v2.14)
"""

from __future__ import annotations

import argparse
from typing import Any


def _launch(a: argparse.Namespace) -> int:
    from pepo.cli._common import call, drop_none, out

    params = drop_none(
        {
            "worktree_id": a.worktree,
            "agent": a.agent,
            "prompt": a.prompt,
            "mode": a.mode,
            "model": a.model,
            "permission_mode": a.permission_mode,
        }
    )
    res = call("agent.launch", params)
    if a.json:
        out(res)
    else:
        print(f"{res['id']}  terminal {res['terminal_id']}")
        print(f"attach with: pepo attach {res['terminal_id']}")
    return 0


def _list(a: argparse.Namespace) -> int:
    from pepo.cli._common import call, drop_none, out

    res = call("agent.list", drop_none({"worktree_id": a.worktree, "include_ended": a.all}))
    if a.json:
        out(res)
        return 0
    for s in res["agents"]:
        ended = "  ended" if s["ended_at"] else ""
        text = f"  {s['last_text']}" if s["last_text"] else ""
        print(f"{s['id']}  {s['agent']}  {s['list_status']}{ended}  {s['terminal_id']}{text}")
    return 0


def _stop(a: argparse.Namespace) -> int:
    from pepo.cli._common import call

    call("agent.stop", {"agent_session_id": a.agent_session_id})
    return 0


CHAT_WORDS = {"claude": "Agent SDK", "codex": "app-server", "acp": "ACP"}
PROMPT_WORDS = {
    "argv": "on the command line",
    "flag-prompt": "--prompt",
    "flag-prompt-interactive": "--prompt-interactive",
    "flag-interactive": "-i",
    "hermes-query": "chat --query",
    "stdin-after-start": "typed in after start",
}


def _installed(a: dict[str, Any]) -> str:
    if a.get("disabled"):
        return "off"
    if not a.get("path"):
        return "not installed"
    return a.get("version") or "installed"


def _hooks_word(a: dict[str, Any]) -> str:
    if a.get("hooks") == "per-run":
        return "per run"
    if a.get("hooks") == "managed":
        return {"installed": "installed", "partial": "partial", "error": "error"}.get(
            a.get("hooks_state") or "", "can install"
        )
    return "-"


def _catalog(a: argparse.Namespace) -> int:
    from pepo.cli._common import call, out

    agents = call("agent.detect")["agents"]
    if a.installed:
        agents = [x for x in agents if x.get("path")]
    if a.json:
        out({"agents": agents})
        return 0
    rows = [("ID", "NAME", "INSTALLED", "CHAT", "STATUS HOOKS", "PERMISSIONS")]
    for x in agents:
        rows.append(
            (
                x["id"],
                x["name"],
                _installed(x),
                CHAT_WORDS.get(x.get("chat_kind") or "", "-"),
                _hooks_word(x),
                ", ".join(p for p in x.get("permissions", []) if p != "own") or "-",
            )
        )
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip())
    found = sum(1 for x in agents if x.get("path"))
    print(f"\n{found} of {len(agents)} installed. Details: pepo agent show <id>")
    return 0


def _show(a: argparse.Namespace) -> int:
    from pepo.cli._common import call, out

    agents = {x["id"]: x for x in call("agent.detect")["agents"]}
    x = agents.get(a.agent)
    if x is None:
        import sys

        print(f"pepo: unknown agent: {a.agent} (pepo agent catalog lists them)", file=sys.stderr)
        return 2
    if a.json:
        out(x)
        return 0
    chat = CHAT_WORDS.get(x.get("chat_kind") or "")
    lines = [
        ("Agent", f"{x['name']} ({x['id']})"),
        ("Command", x["command"]),
        ("Installed", f"{_installed(x)}" + (f"  {x['path']}" if x.get("path") else "")),
        ("Chat", f"yes, through {chat}" if chat else "no: terminal only"),
        ("First prompt", PROMPT_WORDS.get(x.get("prompt_mode") or "", x.get("prompt_mode"))),
        ("Permissions", ", ".join(x.get("permissions") or ["own"])),
        ("Resume", "yes" if x.get("resume") else "no"),
        ("Status hooks", _hooks_word(x)),
    ]
    if x.get("min_chat_version"):
        lines.append(("Chat needs", f"version {x['min_chat_version']} or newer"))
    if x.get("login"):
        lines.append(("Sign in", " ".join(x["login"])))
    for k, v in lines:
        print(f"{k + ':':<14}{v}")
    return 0


def _hook_line(h: dict[str, Any]) -> str:
    state = "per run" if h["mode"] == "per-run" else h["state"].replace("_", " ")
    kept = "  kept" if h.get("kept") else ""
    where = f"  {h['config_path']}" if h.get("config_path") else ""
    detail = f"\n    {h['detail']}" if h.get("detail") else ""
    return f"{h['agent']:<14}{state:<15}{len(h.get('events') or []):>2} events{kept}{where}{detail}"


def _hooks(a: argparse.Namespace) -> int:
    from pepo.cli._common import call, out

    action = a.hooks_cmd or "status"
    if action == "status":
        res = call("agent.hooks.status")
        if a.json:
            out(res)
            return 0
        for h in res["hooks"]:
            print(_hook_line(h))
        print(
            "\nper run: the hook rides on each start, nothing is installed."
            " Others: pepo agent hooks install <agent>"
        )
        return 0
    res = call(f"agent.hooks.{action}", {"agent": a.agent})
    if a.json:
        out(res)
    else:
        print(_hook_line(res))
    return 1 if res["state"] == "error" else 0


def _models(a: argparse.Namespace) -> int:
    from pepo.cli._common import call, out

    res = call("agent.models", {"agent": a.agent, "refresh": a.refresh})
    if a.json:
        out(res)
        return 0
    if not res["models"]:
        print(res.get("detail") or "no models listed")
        return 1
    width = max(len(m["id"]) for m in res["models"])
    for m in res["models"]:
        mark = "*" if m.get("current") else " "
        name = m["name"] if m["name"] != m["id"] else ""
        text = "  ".join(x for x in (name, m.get("description") or "") if x)
        print(f"{mark} {m['id']:<{width}}  {text}".rstrip())
    print("\n* the one a new chat starts with. Use an id with --model.")
    return 0


def _teams(a: argparse.Namespace) -> int:
    from pepo.cli._common import call, out

    res = call("agent.teams.list")
    if a.json:
        out(res)
        return 0
    if not res["teams"]:
        print("no Claude Code Agent Teams are running (start one: --agent claude-agent-teams)")
        return 0
    for t in res["teams"]:
        print(f"{t['id']}  worktree {t['worktree_id']}")
        for pane in t["panes"]:
            who = "lead" if pane.get("leader") else "teammate"
            print(f"  {pane['pane']:<4}{who:<10}terminal {pane['terminal_id']}")
    return 0


def register(subparsers: Any) -> None:
    p = subparsers.add_parser("agent", help="coding agents: start, list, catalog, status hooks")
    sub = p.add_subparsers(dest="agent_cmd", metavar="<action>", required=True)

    c = sub.add_parser("launch", help="start an agent in a worktree")
    c.add_argument("--worktree", required=True, help="worktree id")
    c.add_argument("--agent", default="claude", help="an id of `pepo agent catalog`")
    c.add_argument("--mode", choices=["terminal", "chat"], default=None)
    c.add_argument("--model")
    c.add_argument(
        "--permission-mode",
        choices=["default", "acceptEdits", "plan", "bypassPermissions", "dontAsk", "auto"],
    )
    c.add_argument("--json", action="store_true")
    c.add_argument("prompt", nargs="?")
    c.set_defaults(func=_launch)

    c = sub.add_parser("list", help="list agent sessions")
    c.add_argument("--worktree")
    c.add_argument("--all", action="store_true", help="include ended sessions")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_list)

    c = sub.add_parser("stop", help="stop an agent (hangs up its terminal)")
    c.add_argument("agent_session_id")
    c.set_defaults(func=_stop)

    c = sub.add_parser("catalog", help="every agent pepo can start, and what is installed")
    c.add_argument("--installed", action="store_true", help="only the agents on this computer")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_catalog)

    c = sub.add_parser("show", help="one agent: command, chat, permissions, hooks")
    c.add_argument("agent")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_show)

    c = sub.add_parser("models", help="the models an ACP agent offers")
    c.add_argument("agent")
    c.add_argument("--refresh", action="store_true", help="ask the agent again")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_models)

    c = sub.add_parser("teams", help="Claude Code Agent Teams and their terminal tabs")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_teams)

    h = sub.add_parser("hooks", help="status hooks: where they stand, install, remove")
    h.add_argument("--json", action="store_true")
    h.set_defaults(func=_hooks, hooks_cmd=None)
    hsub = h.add_subparsers(dest="hooks_cmd", metavar="<action>")
    for name, text in (
        ("status", "where each agent's status hooks stand"),
        ("install", "keep pepo's hooks in the agent's own config"),
        ("remove", "take pepo's hooks out of the agent's own config"),
    ):
        hc = hsub.add_parser(name, help=text)
        if name != "status":
            hc.add_argument("agent")
        hc.add_argument("--json", action="store_true")
        hc.set_defaults(func=_hooks)
