"""`pepo connectors list|add|update|remove|set-token|test|threads|outbox` (P3 lane K).

A token is never an argument: `set-token <id> <name>` reads it with a hidden prompt, or from stdin
when stdin is not a terminal (`pbpaste | pepo connectors set-token conn_x bot_token`), so it never
shows in `ps` or the shell history. Settings take `--set key=value` (a JSON value or plain text;
`--set channels='["C123"]'`), and `--owner-id <id>` for your own account on that service.

JSON output by default; --plain for short lines.
"""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from typing import Any

from pepo.cli._common import call, drop_none, out
from pepo.contracts.connectors import CONNECTOR_KINDS, KIND_LABEL, SECRET_KEYS

GLYPH = {
    "connected": "●",
    "connecting": "◌",
    "needs_token": "!",
    "error": "x",
    "off": "-",
}


def _die(msg: str) -> SystemExit:
    print(f"pepo: {msg}", file=sys.stderr)
    return SystemExit(2)


def parse_settings(pairs: list[str] | None) -> dict[str, Any]:
    settings: dict[str, Any] = {}
    for pair in pairs or []:
        key, sep, raw = pair.partition("=")
        key = key.strip()
        if not sep or not key:
            raise _die(f"--set takes key=value, got {pair!r}")
        try:
            value: Any = json.loads(raw)
        except ValueError:
            value = raw
        settings[key] = value
    return settings


def read_secret(prompt: str) -> str:
    """Hidden prompt on a terminal, else one line from stdin. Never from argv."""
    if sys.stdin.isatty():
        value = getpass.getpass(prompt)
    else:
        value = sys.stdin.readline()
    return value.strip()


def _status_line(c: dict[str, Any], st: dict[str, Any] | None) -> str:
    state = (st or {}).get("state") or "off"
    detail = (st or {}).get("detail")
    label = c.get("label") or KIND_LABEL.get(c["kind"], c["kind"])
    line = f"{GLYPH.get(state, '?')} {c['id']}  {KIND_LABEL.get(c['kind'], c['kind'])}  {label}"
    line += f"  {state}"
    if detail:
        line += f" ({detail})"
    return line


def _list(args: argparse.Namespace) -> int:
    res = call("connectors.list", drop_none({"bot": args.bot}))
    if not args.plain:
        out(res)
        return 0
    statuses = {s["connector_id"]: s for s in res.get("statuses", [])}
    if not res.get("connectors"):
        print("no connectors; add one with `pepo connectors add --bot <name> --kind slack`")
        return 0
    for c in res["connectors"]:
        print(_status_line(c, statuses.get(c["id"])))
    return 0


def _add(args: argparse.Namespace) -> int:
    settings = parse_settings(args.set)
    if args.owner_id:
        settings["owner_id"] = args.owner_id
    res = call(
        "connectors.add",
        drop_none({"bot": args.bot, "kind": args.kind, "label": args.label, "settings": settings}),
    )
    if args.plain:
        keys = SECRET_KEYS.get(args.kind, ())
        print(f"added {res['id']} ({KIND_LABEL[args.kind]})")
        for k in keys:
            print(f"next: pepo connectors set-token {res['id']} {k}")
    else:
        out(res)
    return 0


def _update(args: argparse.Namespace) -> int:
    settings = parse_settings(args.set)
    if args.owner_id:
        settings["owner_id"] = args.owner_id
    for k in args.unset or []:
        settings[k] = None
    params: dict[str, Any] = {"connector_id": args.id}
    if args.label is not None:
        params["label"] = args.label
    if settings:
        params["settings"] = settings
    if args.enable:
        params["enabled"] = True
    if args.disable:
        params["enabled"] = False
    res = call("connectors.update", params)
    print(f"updated {res['id']}") if args.plain else out(res)
    return 0


def _remove(args: argparse.Namespace) -> int:
    call("connectors.remove", {"connector_id": args.id})
    print(f"removed {args.id}") if args.plain else out({"ok": True})
    return 0


def _set_token(args: argparse.Namespace) -> int:
    value = read_secret(f"{args.key} for {args.id} (hidden): ")
    if not value:
        raise _die("no token given")
    res = call("connectors.set-token", {"connector_id": args.id, "key": args.key, "value": value})
    del value
    if args.plain:
        print(_status_line({"id": args.id, "kind": res["kind"]}, res))
    else:
        out(res)
    return 0


def _test(args: argparse.Namespace) -> int:
    res = call("connectors.test", {"connector_id": args.id})
    if args.plain:
        print(_status_line({"id": args.id, "kind": res["kind"]}, res))
    else:
        out(res)
    return 0 if res.get("state") == "connected" else 1


def _threads(args: argparse.Namespace) -> int:
    res = call("connectors.threads", drop_none({"bot": args.bot, "limit": args.limit}))
    if not args.plain:
        out(res)
        return 0
    for t in res.get("threads", []):
        place = t["place"]
        where = place.get("label") or place.get("channel")
        print(f"{t['bot_chat_id']}  {KIND_LABEL.get(place['kind'], place['kind'])}  {where}")
    return 0


def _outbox(args: argparse.Namespace) -> int:
    res = call("connectors.outbox", {})
    if not args.plain:
        out(res)
        return 0
    entries = res.get("entries", [])
    if not entries:
        print("outbox empty")
    for e in entries:
        where = e["place"].get("label") or e["place"].get("channel")
        err = f"  last error: {e['last_error']}" if e.get("last_error") else ""
        print(f"{e['id']}  {e['origin']}  {where}  tries {e['attempts']}{err}")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "connectors", help="Slack, Telegram, Discord, GitHub and Linear for your bots"
    )
    csub = p.add_subparsers(dest="connectors_command", metavar="<connectors command>")
    p.set_defaults(func=lambda args: (p.print_help(), 0)[1])

    def plain(q: argparse.ArgumentParser) -> None:
        q.add_argument("--plain", action="store_true", help="short lines instead of JSON")

    q = csub.add_parser("list", help="connectors and their live state")
    q.add_argument("--bot")
    plain(q)
    q.set_defaults(func=_list)

    q = csub.add_parser("add", help="connect a bot to a service (then set its tokens)")
    q.add_argument("--bot", required=True)
    q.add_argument("--kind", required=True, choices=list(CONNECTOR_KINDS))
    q.add_argument("--label")
    q.add_argument("--owner-id", help="your own account id on that service (counts as you)")
    q.add_argument("--set", action="append", metavar="KEY=VALUE", help="a setting (repeatable)")
    plain(q)
    q.set_defaults(func=_add)

    q = csub.add_parser("update", help="change a connector's label, settings or on/off")
    q.add_argument("id")
    q.add_argument("--label")
    q.add_argument("--owner-id")
    q.add_argument("--set", action="append", metavar="KEY=VALUE")
    q.add_argument("--unset", action="append", metavar="KEY")
    g = q.add_mutually_exclusive_group()
    g.add_argument("--enable", action="store_true")
    g.add_argument("--disable", action="store_true")
    plain(q)
    q.set_defaults(func=_update)

    q = csub.add_parser("remove", help="remove a connector and its tokens")
    q.add_argument("id")
    plain(q)
    q.set_defaults(func=_remove)

    q = csub.add_parser(
        "set-token",
        help="store a token (hidden prompt, or stdin when piped; never an argument)",
    )
    q.add_argument("id")
    q.add_argument("key", help="token name, e.g. bot_token or app_token")
    plain(q)
    q.set_defaults(func=_set_token)

    q = csub.add_parser("test", help="one live call that proves the tokens work")
    q.add_argument("id")
    plain(q)
    q.set_defaults(func=_test)

    q = csub.add_parser("threads", help="threads linked to bot chats")
    q.add_argument("--bot")
    q.add_argument("--limit", type=int)
    plain(q)
    q.set_defaults(func=_threads)

    q = csub.add_parser("outbox", help="posts waiting to go out")
    plain(q)
    q.set_defaults(func=_outbox)
