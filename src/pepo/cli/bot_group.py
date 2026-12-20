"""`pepo bot group ...`: group rooms (create, post, stop, members, list).

orca has no CLI for rooms (they are driven from its app: tmp/orca/src/shared/bots/
bot-group-command-schemas.ts), so flags follow orca's bot CLI conventions instead:
`--name`, `--bot <name>` (repeatable), `--json` (tmp/orca/src/cli/specs/bot.ts:18,
bot-items.ts:20).
"""

from __future__ import annotations

import argparse
from typing import Any


def _bots(values: list[str] | None) -> list[str]:
    out: list[str] = []
    for v in values or []:
        out += [x.strip() for x in v.split(",") if x.strip()]
    return out


def _line(m: dict[str, Any], names: dict[str, str]) -> str:
    who = "you" if m["author"] == "owner" else m["author"]
    if m["author"] == "bot":
        who = names.get(m.get("bot_id") or "", m.get("bot_id") or "bot")
    woke = ""
    if m.get("mentions"):
        woke = "  -> " + ", ".join(names.get(b, b) for b in m["mentions"])
    return f"#{m['seq']} {who}: {m['text']}{woke}"


def _bot_names() -> dict[str, str]:
    from pepo.cli._common import call

    try:
        return {b["id"]: b["name"] for b in call("bot.list", {}).get("bots", [])}
    except SystemExit:
        return {}


def _create(a: argparse.Namespace) -> int:
    from pepo.cli._common import call, drop_none, out

    params = drop_none(
        {
            "name": a.name,
            "bots": _bots(a.bot),
            "reply_mode": a.reply_mode,
            "default_bot": a.default_bot,
        }
    )
    res = call("bot.group.create", params)
    if a.json:
        out(res)
    else:
        print(f"{res['id']}  {res['name']}  reply: {res['reply_mode']}")
    return 0


def _post(a: argparse.Namespace) -> int:
    from pepo.cli._common import call, out

    text = a.text if a.text is not None else " ".join(a.words)
    res = call("bot.group.post", {"group_id": a.group, "text": text})
    if a.json:
        out(res)
    else:
        names = _bot_names()
        woke = ", ".join(names.get(b, b) for b in res["woke"]) or "nobody"
        print(f"posted #{res['message']['seq']}; woke: {woke}")
    return 0


def _stop(a: argparse.Namespace) -> int:
    from pepo.cli._common import call

    params = {"group_id": a.group}
    if a.bot:
        params["bot"] = a.bot
    call("bot.group.stop", params)
    print(f"stopped {a.bot}" if a.bot else "stopped")
    return 0


def _members(a: argparse.Namespace) -> int:
    from pepo.cli._common import call, out

    res = call(
        "bot.group.members",
        {"group_id": a.group, "add": _bots(a.add), "remove": _bots(a.remove)},
    )
    if a.json:
        out(res)
        return 0
    names = _bot_names()
    g = res["group"]
    print(f"{g['name']}  reply: {g['reply_mode']}")
    for m in g["members"]:
        print(f"  {names.get(m['bot_id'], m['bot_id'])}  {m['turn']}")
    if a.messages:
        for m in res["messages"]:
            print(_line(m, names))
    return 0


def _list(a: argparse.Namespace) -> int:
    from pepo.cli._common import call, out

    res = call("bot.group.list", {})
    if a.json:
        out(res)
        return 0
    for g in res["groups"]:
        print(f"{g['id']}  {g['name']}  {len(g['members'])} bots  reply: {g['reply_mode']}")
    return 0


def register_bot(bsub: Any) -> None:
    p = bsub.add_parser("group", help="group rooms: several bots in one conversation")
    sub = p.add_subparsers(dest="group_cmd", metavar="<action>", required=True)

    c = sub.add_parser("create", help="create a room")
    c.add_argument("--name", required=True)
    c.add_argument("--bot", action="append", required=True, help="member bot (repeat or a,b)")
    c.add_argument(
        "--reply-mode",
        choices=["mentions", "bot", "all"],
        help="who answers a post with no @mention (default: mentions = nobody)",
    )
    c.add_argument("--default-bot", help="the bot that answers in reply mode `bot`")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_create)

    c = sub.add_parser("post", help="post to a room as its owner (@Name wakes that bot)")
    c.add_argument("--group", required=True, help="group id or name")
    c.add_argument("--text")
    c.add_argument("words", nargs="*", help="message text when --text is not given")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_post)

    c = sub.add_parser("stop", help="stop the room: ends mention chains, interrupts turns")
    c.add_argument("--group", required=True, help="group id or name")
    c.add_argument("--bot", help="stop only this member's turn")
    c.set_defaults(func=_stop)

    c = sub.add_parser("members", help="show or change a room's members")
    c.add_argument("--group", required=True, help="group id or name")
    c.add_argument("--add", action="append", help="bot to add (repeat or a,b)")
    c.add_argument("--remove", action="append", help="bot to remove (repeat or a,b)")
    c.add_argument("--messages", action="store_true", help="also print the latest messages")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_members)

    c = sub.add_parser("list", help="list rooms")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_list)
