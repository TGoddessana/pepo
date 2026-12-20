"""`pepo mcp`: MCP servers for your agents (docs/11 section 5; orca's Settings > MCP servers and
`orca mcp list`, tmp/orca/src/cli/specs/mcp.ts).

  pepo mcp list [--project <id>] [--json]
  pepo mcp add <name> [--env K=V]... [--agent <id>]... [--project <id>] -- <command> [args...]
  pepo mcp add <name> --url <https://...> [--header K=V]... [--agent <id>]... [--project <id>]
  pepo mcp edit <name|id> [--name N] [--url U | -- <command> [args...]] [--env K=V]... [--header K=V]...
  pepo mcp enable|disable <name|id> [--agent <id>]...
  pepo mcp rm <name|id>
  pepo mcp import <name|key> [--move] [--project <id>]
  pepo mcp sync
  pepo mcp catalog [--json]                         well-known servers you can add by name
  pepo mcp add <name> --catalog <id> [--site <value>] [--header K=V]...
  pepo mcp add ... --bridge                         deliver it through `pepo mcp connect`
  pepo mcp signin <name|id> [--no-browser]          pepo's own sign-in (OAuth) to an HTTP server
  pepo mcp signout <name|id>
  pepo mcp workspaces <name|id> [--all | --only <project>... | --off <project>...]
  pepo mcp connect <id|name>                        the bridge an agent runs (not for people)

A server is written into each agent's own config in that agent's format (Claude, Codex, OpenCode,
Gemini, Copilot, Pi, Grok, Cursor, Droid, Amp, Antigravity), for the agents in use on this
computer. --project writes the repo's own file instead (.mcp.json, .codex/config.toml ...).

With --bridge (and always for a server pepo signs in to) the agents' files name only
`pepo mcp connect <id>`: the command, its env, the headers and pepo's token stay with pepo.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from pepo.cli._common import call, drop_none
from pepo.usage import format as f

STATUS = {
    "written": "on",
    "off": "off",
    "missing": "not in use",
    "no-project-file": "no project file",
    "name-taken": "has its own",
    "unreadable": "config unreadable",
    "locked": "config busy",
}


def _json(data: Any) -> int:
    print(json.dumps(data, indent=2, ensure_ascii=False))
    return 0


def _pairs(values: list[str] | None, what: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in values or []:
        key, sep, value = item.partition("=")
        if not sep or not key:
            print(f"pepo: {what} takes KEY=VALUE, got {item!r}", file=sys.stderr)
            raise SystemExit(2)
        out[key] = value
    return out


def _command(a: argparse.Namespace) -> list[str]:
    """The command after `--`. Everything after the server's name lands in `a.command`
    (argparse.REMAINDER), so options typed after the name are read here: an `--env KEY=VALUE`
    must never end up as an argument of the server's command."""
    rest = list(a.command or [])
    if "--" in rest:
        cut = rest.index("--")
        late, command = rest[:cut], rest[cut + 1 :]
    elif rest and rest[0].startswith("-"):
        late, command = rest, []
    else:
        late, command = [], rest
    if late:
        parser = argparse.ArgumentParser(prog="pepo mcp", add_help=False)
        parser.add_argument("--url")
        parser.add_argument("--name")
        parser.add_argument("--project")
        parser.add_argument("--json", action="store_true")
        parser.add_argument("--bridge", action="store_true")
        parser.add_argument("--catalog")
        parser.add_argument("--site")
        for flag in ("--env", "--header", "--agent"):
            parser.add_argument(flag, action="append")
        more = parser.parse_args(late)
        for key in ("url", "name", "project", "catalog", "site"):
            if getattr(more, key) is not None:
                setattr(a, key, getattr(more, key))
        a.json = getattr(a, "json", False) or more.json
        a.bridge = getattr(a, "bridge", False) or more.bridge
        for key in ("env", "header", "agent"):
            if getattr(more, key):
                setattr(a, key, [*(getattr(a, key, None) or []), *getattr(more, key)])
    return command


def _find(state: dict[str, Any], ref: str) -> dict[str, Any]:
    found = [s for s in state["servers"] if ref in (s["id"], s["name"])]
    if len(found) != 1:
        word = "matches more than one server; use its id" if found else "is not in pepo's list"
        print(f"pepo: {ref!r} {word}", file=sys.stderr)
        raise SystemExit(2)
    return found[0]


def server_lines(state: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for s in state["servers"]:
        where = "project" if s["scope"] == "project" else "user"
        head = f"{s['name']}  {s['detail']}  [{where}]" + ("" if s["enabled"] else "  off")
        lines.append(head)
        on = [a for a, st in s["status"].items() if st == "written"]
        lines.append(f"  on: {', '.join(on) or 'no agent'}")
        notes = [f"{a}: {STATUS.get(st, st)}" for a, st in s["status"].items()
                 if st not in ("written", "missing") and (s["enabled"] or st != "off")]  # fmt: skip
        if notes:
            lines.append(f"  {'; '.join(notes)}")
        secrets = [*s["env_keys"], *s["header_keys"]]
        if secrets:
            lines.append(f"  keys: {', '.join(secrets)}")
        if s.get("bridge"):
            lines.append("  through pepo (pepo mcp connect): its values stay out of agent files")
        if s.get("sign_in"):
            word = {"signed-in": "Signed in", "signed-out": "Not signed in",
                    "signing-in": "Signing in"}.get(s["sign_in"], s["sign_in"])  # fmt: skip
            hint = "" if s["sign_in"] == "signed-in" else f"  (pepo mcp signin {s['name']})"
            lines.append(f"  pepo's sign-in: {word}{hint}")
        ws = s.get("workspaces") or {}
        if ws.get("on") or ws.get("off") or ws.get("later") is False:
            if ws.get("later"):
                lines.append(f"  workspaces: all but {', '.join(ws['off'])}")
            else:
                lines.append(f"  workspaces: only {', '.join(ws['on']) or 'none'}")
    return lines


def _list(a: argparse.Namespace) -> int:
    state = call("mcp.list", drop_none({"project_id": a.project}))
    if a.json:
        return _json(state)
    lines = server_lines(state)
    if lines:
        print("\n".join(lines))
    else:
        print("No MCP servers in pepo's list yet. Add one: pepo mcp add <name> -- <command>")
    if state["discovered"]:
        print("\nIn your agents' own configs")
        rows = [
            [d["name"], d["detail"], ", ".join(d["agents"]),
             ("only in " + ", ".join(d["project_names"])) if d.get("project_names") else "",
             "" if d["importable"] else "stays in its agent", d["key"]]
            for d in state["discovered"]
        ]  # fmt: skip
        print(f.table(rows))
        print(
            "Next: pepo mcp import <name>   (--move also takes it out of the agents' own configs)"
        )
    return 0


def _add(a: argparse.Namespace) -> int:
    command = _command(a)
    params = drop_none(
        {
            "name": a.name,
            "command": command[0] if command else None,
            "args": command[1:],
            "env": _pairs(a.env, "--env"),
            "url": a.url,
            "headers": _pairs(a.header, "--header"),
            "scope": "project" if a.project else "user",
            "project_id": a.project,
            "agents": a.agent,
            "bridge": True if getattr(a, "bridge", False) else None,
            "catalog": getattr(a, "catalog", None),
            "variable": getattr(a, "site", None),
        }
    )
    state = call("mcp.add", params)
    if a.json:
        return _json(state)
    server = next(s for s in state["servers"] if s["name"] == a.name)
    print("\n".join(server_lines({"servers": [server]})))
    if server.get("sign_in") == "signed-out":
        print(f"Next: pepo mcp signin {server['name']}")
    return 0


def _catalog(a: argparse.Namespace) -> int:
    res = call("mcp.catalog")
    if a.json:
        return _json(res)
    for category in res["categories"]:
        rows = [e for e in res["entries"] if e["category"] == category]
        if not rows:
            continue
        print(category.capitalize())
        table = []
        for e in rows:
            how = "sign in with pepo" if e["sign_in"] == "browser" else (
                f"needs --header {e['header_keys'][0]}=..." if e["header_keys"] else "no sign-in"
            )  # fmt: skip
            if e.get("variable"):
                how += f"; --site <{e['variable']['label']}>"
            table.append([f"  {e['id']}", e["name"], e["line"], how, "added" if e["added"] else ""])
        print(f.table(table))
    print("Next: pepo mcp add <name> --catalog <id>")
    return 0


def _signin(a: argparse.Namespace) -> int:
    server = _find(call("mcp.list"), a.server)
    res = call("mcp.sign-in", {"id": server["id"]})
    if a.json:
        return _json(res)
    print(f"Sign in to {res['name']} in your browser:")
    print(res["url"])
    if not a.no_browser:
        import webbrowser

        try:
            webbrowser.open(res["url"])
        except Exception:  # no browser here: the address above is enough
            pass
    print("Waiting for the sign-in to finish (Ctrl+C stops waiting; the sign-in can still end)...")
    import time

    deadline = time.time() + res["expires_in_s"]
    try:
        while time.time() < deadline:
            time.sleep(1)
            now = _find(call("mcp.list"), server["id"])
            if now.get("sign_in") == "signed-in":
                print(f"Signed in. {res['name']} is ready for your agents.")
                return 0
            if now.get("sign_in") == "signed-out":
                print("The sign-in did not finish.")
                return 1
    except KeyboardInterrupt:
        call("mcp.sign-in-cancel", {"id": server["id"]})
        print("\nStopped.")
        return 130
    print("The sign-in was not finished in time.")
    return 1


def _signout(a: argparse.Namespace) -> int:
    server = _find(call("mcp.list"), a.server)
    call("mcp.sign-out", {"id": server["id"]})
    print(f"pepo signed out of {server['name']}.")
    return 0


def _workspaces(a: argparse.Namespace) -> int:
    server = _find(call("mcp.list"), a.server)
    if a.all or a.only is not None or a.off is not None:
        if a.all:
            ws = {"later": True, "on": [], "off": []}
        elif a.only is not None:
            ws = {"later": False, "on": a.only, "off": []}
        else:
            ws = {"later": True, "on": [], "off": a.off}
        params = {"id": server["id"], "workspaces": ws}
        if not server.get("bridge"):
            params["bridge"] = True  # only the bridge can tell one workspace from another
        state = call("mcp.update", params)
        server = _find(state, server["id"])
    if a.json:
        return _json(server)
    print("\n".join(server_lines({"servers": [server]})))
    return 0


def _connect(a: argparse.Namespace) -> int:
    """The bridge (pepo.mcp.bridge). stdout is the MCP protocol: nothing else is printed."""
    import os

    from pepo.client import SyncClient
    from pepo.mcp import bridge

    params = drop_none(
        {"server": a.server, "worktree_id": os.environ.get("PEPO_WORKTREE_ID"), "agent": a.agent}
    )

    def connect() -> dict[str, Any]:
        with SyncClient() as c:
            return c.call("mcp.connect", params)

    return bridge.run(connect)


def _edit(a: argparse.Namespace) -> int:
    command = _command(a)
    state = call("mcp.list", drop_none({"project_id": a.project}))
    server = _find(state, a.server)
    params: dict[str, Any] = {"id": server["id"]}
    if a.name:
        params["name"] = a.name
    if a.url:
        params["url"] = a.url
    if command:
        params["command"], params["args"] = command[0], command[1:]
    if a.env is not None:
        params["env"] = _pairs(a.env, "--env")
    if a.header is not None:
        params["headers"] = _pairs(a.header, "--header")
    state = call("mcp.update", params)
    if a.json:
        return _json(state)
    print(
        "\n".join(
            server_lines({"servers": [s for s in state["servers"] if s["id"] == server["id"]]})
        )
    )
    return 0


def _toggle(a: argparse.Namespace) -> int:
    on = a.mcp_cmd == "enable"
    state = call("mcp.list", {})
    server = _find(state, a.server)
    params: dict[str, Any] = {"id": server["id"]}
    if a.agent:
        off = set(server["agents_off"])
        off = off - set(a.agent) if on else off | set(a.agent)
        params["agents_off"] = sorted(off)
    else:
        params["enabled"] = on
    state = call("mcp.update", params)
    print(
        "\n".join(
            server_lines({"servers": [s for s in state["servers"] if s["id"] == server["id"]]})
        )
    )
    return 0


def _rm(a: argparse.Namespace) -> int:
    server = _find(call("mcp.list", {}), a.server)
    call("mcp.remove", {"id": server["id"]})
    print(f"Removed {server['name']} from pepo's list and from the agents' configs.")
    return 0


def _import(a: argparse.Namespace) -> int:
    state = call("mcp.list", drop_none({"project_id": a.project}))
    found = [d for d in state["discovered"] if a.server in (d["key"], d["name"])]
    if len(found) != 1:
        word = (
            "is in several configs with different settings; use its key"
            if found
            else "was not found"
        )
        print(f"pepo: {a.server!r} {word}", file=sys.stderr)
        return 2
    state = call(
        "mcp.import",
        drop_none(
            {"key": found[0]["key"], "mode": "move" if a.move else "copy", "project_id": a.project}
        ),
    )
    server = next(s for s in state["servers"] if s["name"] == found[0]["name"])
    print("\n".join(server_lines({"servers": [server]})))
    return 0


def _sync(a: argparse.Namespace) -> int:
    state = call("mcp.sync", {})
    lines = server_lines(state)
    print("\n".join(lines) if lines else "Nothing to sync: pepo's list is empty.")
    return 0


def register(subparsers: Any) -> None:
    p = subparsers.add_parser("mcp", help="MCP servers for your agents")
    p.set_defaults(func=_list, project=None, json=False)
    sub = p.add_subparsers(dest="mcp_cmd", metavar="<command>")
    c = sub.add_parser("list", help="pepo's servers and the ones your agents already have")
    c.add_argument("--project", help="also look in this pepo project's own files")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_list)
    c = sub.add_parser("add", help="add a server: a command after --, or --url")
    c.add_argument("name")
    c.add_argument("--url", help="a streamable HTTP server")
    c.add_argument("--env", action="append", metavar="KEY=VALUE")
    c.add_argument("--header", action="append", metavar="KEY=VALUE")
    c.add_argument("--agent", action="append", help="only for these agents (default: every agent)")
    c.add_argument(
        "--project", help="write this pepo project's own file instead of your user config"
    )
    c.add_argument("--json", action="store_true")
    c.add_argument("--bridge", action="store_true", help="deliver through `pepo mcp connect`")
    c.add_argument("--catalog", metavar="ID", help="add a server from `pepo mcp catalog`")
    c.add_argument("--site", help="the catalog entry's site or host, when it has one")
    c.add_argument("command", nargs=argparse.REMAINDER, help="-- <command> [args...]")
    c.set_defaults(func=_add)
    c = sub.add_parser("edit", help="change a server's name, command, URL, env or headers")
    c.add_argument("server")
    c.add_argument("--name")
    c.add_argument("--url")
    c.add_argument("--env", action="append", metavar="KEY=VALUE", help="replaces every env value")
    c.add_argument("--header", action="append", metavar="KEY=VALUE")
    c.add_argument("--agent", action="append", help=argparse.SUPPRESS)
    c.add_argument("--project")
    c.add_argument("--json", action="store_true")
    c.add_argument("command", nargs=argparse.REMAINDER, help="-- <command> [args...]")
    c.set_defaults(func=_edit)
    for name in ("enable", "disable"):
        c = sub.add_parser(name, help=f"{name} a server, for every agent or the ones named")
        c.add_argument("server")
        c.add_argument("--agent", action="append")
        c.set_defaults(func=_toggle)
    c = sub.add_parser("rm", aliases=["remove"], help="remove a server everywhere pepo wrote it")
    c.add_argument("server")
    c.set_defaults(func=_rm)
    c = sub.add_parser("import", help="take a server an agent already has into pepo's list")
    c.add_argument("server", help="its name, or its key from `pepo mcp list`")
    c.add_argument(
        "--move", action="store_true", help="also take it out of the agents' own configs"
    )
    c.add_argument("--project")
    c.set_defaults(func=_import)
    c = sub.add_parser("catalog", help="well-known servers you can add by name")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_catalog)
    c = sub.add_parser("signin", help="pepo's own sign-in (OAuth) to an HTTP server")
    c.add_argument("server")
    c.add_argument("--no-browser", action="store_true", help="only print the address")
    c.add_argument("--json", action="store_true", help="print the address and do not wait")
    c.set_defaults(func=_signin)
    c = sub.add_parser("signout", help="sign pepo out of a server")
    c.add_argument("server")
    c.set_defaults(func=_signout)
    c = sub.add_parser("workspaces", help="the projects a server is on in")
    c.add_argument("server")
    g = c.add_mutually_exclusive_group()
    g.add_argument("--all", action="store_true", help="on in every project")
    g.add_argument("--only", nargs="+", metavar="PROJECT", help="on in these projects only")
    g.add_argument("--off", nargs="+", metavar="PROJECT", help="on everywhere but these")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_workspaces)
    c = sub.add_parser("connect", help="the bridge an agent runs to reach a server pepo holds")
    c.add_argument("server")
    c.add_argument("--agent", help=argparse.SUPPRESS)
    c.set_defaults(func=_connect)
    c = sub.add_parser("sync", help="write pepo's list into the agents' configs again")
    c.set_defaults(func=_sync)
