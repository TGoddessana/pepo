"""`pepo bot suggest|suggestions|access|members|look-around|tidy-up|templates` (v2.3, lane N).

`pepo bot suggest --title --why --ask [--link]` is orca's command, run from a Look around chat
(tmp/orca/src/main/bots/bot-look-around-prompt.ts:87). The rest is pepo's: orca does them in its
UI. Run from a bot's chat, `--bot` defaults to that bot. JSON output by default; --plain for a
short human-readable form.
"""

from __future__ import annotations

import argparse
from typing import Any

from pepo.cli._common import call, drop_none, out
from pepo.cli.bot_core import _bot_ref, _common, _die, _in_bot_chat

MEMBER_KINDS = ["slack", "telegram", "discord", "github", "linear", "local"]
EVERY = ["every-4h", "every-2h", "twice-daily", "mornings"]


def _when(ms: int | None) -> str:
    if not ms:
        return "never"
    from datetime import datetime

    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


# ------------------------------------------------------------------ suggestions


def _suggest(args: argparse.Namespace) -> int:
    params: dict[str, Any] = drop_none(
        {"title": args.title, "ask": args.ask, "why": args.why, "link": args.link}
    )
    if args.bot:
        params["bot"] = args.bot
    elif not _in_bot_chat():
        raise _die("which bot? pass --bot <name>")
    s = call("bot.suggest", params)
    print(f"suggested: {s['title']} ({s['id']})") if args.plain else out(s)
    return 0


def _plain_suggestion(s: dict[str, Any]) -> str:
    line = f"{s['id']}  {s['status']}  {s['title']}"
    if s.get("why"):
        line += f"\n    why: {s['why']}"
    line += f"\n    ask: {s['ask']}"
    if s.get("link"):
        line += f"\n    {s['link']}"
    return line


def _suggestions(args: argparse.Namespace) -> int:
    params = drop_none(
        {
            "bot": _bot_ref(args, required=False),
            "status": None if args.status == "all" else args.status,
            "limit": args.limit,
        }
    )
    if args.status == "all":
        params["status"] = None
    res = call("bot.suggestion.list", params)
    if args.plain:
        if not res["suggestions"]:
            print("no suggestions")
        for s in res["suggestions"]:
            print(_plain_suggestion(s))
    else:
        out(res)
    return 0


def _suggestion_do(args: argparse.Namespace, what: str) -> int:
    s = call(f"bot.suggestion.{what}", {"id": args.id})
    word = "started" if what == "start" else "dismissed"
    print(f"{word}: {s['title']}") if args.plain else out(s)
    return 0


# ------------------------------------------------------------------ access


def _plain_request(r: dict[str, Any]) -> str:
    p = r["person"]
    who = p.get("name") or p["id"]
    where = r["place"].get("label") or r["place"]["channel"]
    times = f" ({r['count']} times)" if r.get("count", 1) > 1 else ""
    return (
        f"{r['id']}  {r['status']}  {who} ({p['kind']}:{p['id']}) in {where}{times}\n"
        f"    {r['text']}"
    )


def _access_list(args: argparse.Namespace) -> int:
    params = drop_none({"bot": _bot_ref(args, required=False)})
    params["status"] = None if args.status == "all" else args.status
    res = call("bot.access.list", params)
    if args.plain:
        if not res["requests"]:
            print("no access requests")
        for r in res["requests"]:
            print(_plain_request(r))
    else:
        out(res)
    return 0


def _access_decide(args: argparse.Namespace, what: str) -> int:
    params: dict[str, Any] = {"request_id": args.id}
    if what == "approve":
        params["deliver"] = not args.no_deliver
    r = call(f"bot.access.{what}", params)
    print(_plain_request(r)) if args.plain else out(r)
    return 0


# ------------------------------------------------------------------ members


def _members(args: argparse.Namespace) -> int:
    bot = call("bot.get", {"bot": _bot_ref(args)})["bot"]
    members = bot.get("members") or []
    if args.plain:
        if not members:
            print(f"only the owner can ask {bot['name']}")
        for m in members:
            print(f"{m['kind']}:{m['id']}" + (f"  {m['name']}" if m.get("name") else ""))
    else:
        out({"bot": bot["id"], "members": members})
    return 0


def _parse_member(text: str) -> tuple[str, str]:
    kind, sep, ref = text.partition(":")
    if not sep or kind not in MEMBER_KINDS or not ref:
        raise _die(f"a member is <kind>:<id>, kind one of {', '.join(MEMBER_KINDS)}")
    return kind, ref


def _members_change(args: argparse.Namespace, add: bool) -> int:
    bot = call("bot.get", {"bot": _bot_ref(args)})["bot"]
    members = list(bot.get("members") or [])
    kind, ref = _parse_member(args.member)
    rest = [m for m in members if not (m["kind"] == kind and m["id"] == ref)]
    if add:
        rest.append(drop_none({"kind": kind, "id": ref, "name": args.name}))
    elif len(rest) == len(members):
        raise _die(f"{kind}:{ref} is not one of {bot['name']}'s people")
    res = call("bot.update", {"bot": bot["id"], "members": rest})
    if args.plain:
        print(f"{'added' if add else 'removed'} {kind}:{ref} ({len(res['members'])} people)")
    else:
        out(res)
    return 0


# ------------------------------------------------------------------ look around / tidy up


def _look_show(args: argparse.Namespace) -> int:
    bot = call("bot.get", {"bot": _bot_ref(args)})["bot"]
    la = bot.get("look_around") or {}
    if args.plain:
        state = "on" if la.get("on", True) else "off"
        days = "weekdays" if la.get("weekdays_only", True) else "every day"
        print(f"{bot['name']}: look around {state}, {la.get('every', 'every-4h')}, {days}")
        if la.get("focus"):
            print(f"    focus: {la['focus']}")
        print(f"    last look: {_when(la.get('last_at'))}")
    else:
        out({"bot": bot["id"], "look_around": la})
    return 0


def _look_set(args: argparse.Namespace) -> int:
    patch = drop_none(
        {
            "on": args.on,
            "every": args.every,
            "weekdays_only": args.weekdays_only,
            "focus": args.focus,
        }
    )
    if not patch:
        raise _die("nothing to change: pass --on/--off, --every, --weekdays/--every-day or --focus")
    bot = call("bot.update", {"bot": _bot_ref(args), "look_around": patch})
    if args.plain:
        print(f"{bot['name']}: look around {'on' if bot['look_around']['on'] else 'off'}")
    else:
        out(bot)
    return 0


def _run(args: argparse.Namespace, method: str, word: str) -> int:
    ref = _bot_ref(args)
    call(method, {"bot": ref})
    print(f"{word} started") if args.plain else out({"ok": True})
    return 0


def _tidy_show(args: argparse.Namespace) -> int:
    bot = call("bot.get", {"bot": _bot_ref(args)})["bot"]
    tu = bot.get("tidy_up") or {}
    if args.plain:
        state = "on" if tu.get("on", True) else "off"
        print(f"{bot['name']}: tidy up {state}, nightly at {tu.get('at', '03:00')}")
        print(f"    last tidy-up: {_when(tu.get('last_at'))}")
    else:
        out({"bot": bot["id"], "tidy_up": tu})
    return 0


def _tidy_set(args: argparse.Namespace) -> int:
    patch = drop_none({"on": args.on, "at": args.at})
    if not patch:
        raise _die("nothing to change: pass --on/--off or --at HH:MM")
    bot = call("bot.update", {"bot": _bot_ref(args), "tidy_up": patch})
    if args.plain:
        tu = bot["tidy_up"]
        print(f"{bot['name']}: tidy up {'on' if tu['on'] else 'off'} at {tu['at']}")
    else:
        out(bot)
    return 0


# ------------------------------------------------------------------ templates


def _templates(args: argparse.Namespace) -> int:
    res = call("bot.template.list")
    if args.plain:
        for t in res["templates"]:
            print(f"{t['id']:<20} {t['category']:<9} {t['name']}\n    {t['description']}")
    else:
        out(res)
    return 0


def _template_show(args: argparse.Namespace) -> int:
    t = call("bot.template.get", {"id": args.id})
    print(t["soul"]) if args.plain else out(t)
    return 0


# ------------------------------------------------------------------ parsers


def _bot_flag(p: argparse.ArgumentParser, *, sub: bool = False) -> None:
    """`sub`: on an action under a group that has --bot too. Its default is SUPPRESS, so
    `pepo bot members --bot scout list` keeps the --bot given before the action (argparse lets a
    subparser's defaults overwrite what the parent parsed)."""
    if sub:
        p.add_argument("--bot", default=argparse.SUPPRESS, help="bot name or id")
        return
    p.add_argument("--bot", help="bot name or id (default from a bot's chat: that bot)")
    p.set_defaults(ref=None)


def _on_off(p: argparse.ArgumentParser) -> None:
    g = p.add_mutually_exclusive_group()
    g.add_argument("--on", dest="on", action="store_const", const=True, default=None)
    g.add_argument("--off", dest="on", action="store_const", const=False)


def register_bot(bsub: argparse._SubParsersAction) -> None:
    p = bsub.add_parser("suggest", help="from a Look around chat: suggest a next step")
    p.add_argument("--title", required=True, help="what to do, under 80 characters")
    p.add_argument("--ask", required=True, help="the message your owner would send to do it")
    p.add_argument("--why", help="one sentence on why now")
    p.add_argument("--link", help="the thread, issue or pull request it is about")
    p.add_argument("--bot", help="the owner only: which bot it is for")
    _common(p)
    p.set_defaults(func=_suggest)

    sg = bsub.add_parser("suggestions", help="Look around's suggestions: list, start, dismiss")
    ssub = sg.add_subparsers(dest="suggestions_command", metavar="<action>")

    def add_list(q: argparse.ArgumentParser, sub: bool = False) -> None:
        _bot_flag(q, sub=sub)
        q.add_argument("--status", choices=["new", "started", "dismissed", "all"], default="new")
        q.add_argument("--limit", type=int)
        _common(q)
        q.set_defaults(func=_suggestions)

    add_list(sg)
    add_list(ssub.add_parser("list", help="list suggestions (default: new ones)"), sub=True)
    for what, helptext in (
        ("start", "send its ask to the bot's Home Chat"),
        ("dismiss", "drop it"),
    ):
        q = ssub.add_parser(what, help=helptext)
        q.add_argument("id", help="suggestion id (sug_...)")
        _common(q)
        q.set_defaults(func=lambda a, w=what: _suggestion_do(a, w))

    ac = bsub.add_parser("access", help="people who asked a bot and are not let in yet")
    asub = ac.add_subparsers(dest="access_command", metavar="<action>")

    def add_access_list(q: argparse.ArgumentParser, sub: bool = False) -> None:
        _bot_flag(q, sub=sub)
        q.add_argument(
            "--status", choices=["pending", "approved", "denied", "all"], default="pending"
        )
        _common(q)
        q.set_defaults(func=_access_list)

    add_access_list(ac)
    add_access_list(asub.add_parser("list", help="list requests (default: pending)"), sub=True)
    q = asub.add_parser("approve", help="let them ask the bot, and hand it what they asked")
    q.add_argument("id", help="request id (acc_...)")
    q.add_argument("--no-deliver", action="store_true", help="let them in, drop the held message")
    _common(q)
    q.set_defaults(func=lambda a: _access_decide(a, "approve"))
    q = asub.add_parser("deny", help="turn the request down")
    q.add_argument("id", help="request id (acc_...)")
    _common(q)
    q.set_defaults(func=lambda a: _access_decide(a, "deny"))

    mb = bsub.add_parser("members", help="who besides you may ask a bot")
    msub = mb.add_subparsers(dest="members_command", metavar="<action>")
    _bot_flag(mb)
    _common(mb)
    mb.set_defaults(func=_members)
    q = msub.add_parser("list", help="list them")
    _bot_flag(q, sub=True)
    _common(q)
    q.set_defaults(func=_members)
    q = msub.add_parser("add", help="add <kind>:<id>, e.g. slack:U123 or github:octocat")
    q.add_argument("member")
    q.add_argument("--name", help="how to call them")
    _bot_flag(q, sub=True)
    _common(q)
    q.set_defaults(func=lambda a: _members_change(a, True))
    q = msub.add_parser("remove", help="remove <kind>:<id>")
    q.add_argument("member")
    _bot_flag(q, sub=True)
    _common(q)
    q.set_defaults(func=lambda a: _members_change(a, False))

    la = bsub.add_parser("look-around", help="Look around: show (no action), set, run now")
    lsub = la.add_subparsers(dest="look_command", metavar="<action>")
    _bot_flag(la)
    _common(la)
    la.set_defaults(func=_look_show)
    q = lsub.add_parser("run", help="look now")
    _bot_flag(q, sub=True)
    _common(q)
    q.set_defaults(func=lambda a: _run(a, "bot.look-around.run", "look"))
    q = lsub.add_parser("set", help="change when and what it looks for")
    _bot_flag(q, sub=True)
    _on_off(q)
    q.add_argument("--every", choices=EVERY)
    g = q.add_mutually_exclusive_group()
    g.add_argument("--weekdays", dest="weekdays_only", action="store_const", const=True)
    g.add_argument("--every-day", dest="weekdays_only", action="store_const", const=False)
    q.set_defaults(weekdays_only=None)
    q.add_argument("--focus", help="what to look for (up to 500 characters; '' = anything)")
    _common(q)
    q.set_defaults(func=_look_set)

    td = bsub.add_parser("tidy-up", help="Tidy up: show (no action), set, run now")
    tsub = td.add_subparsers(dest="tidy_command", metavar="<action>")
    _bot_flag(td)
    _common(td)
    td.set_defaults(func=_tidy_show)
    q = tsub.add_parser("run", help="tidy now")
    _bot_flag(q, sub=True)
    _common(q)
    q.set_defaults(func=lambda a: _run(a, "bot.tidy-up.run", "tidy-up"))
    q = tsub.add_parser("set", help="turn it on or off, or move its time")
    _bot_flag(q, sub=True)
    _on_off(q)
    q.add_argument("--at", help="local time HH:MM (default 03:00)")
    _common(q)
    q.set_defaults(func=_tidy_set)

    tp = bsub.add_parser("templates", help="built-in bot templates (bot create --template <id>)")
    tpsub = tp.add_subparsers(dest="templates_command", metavar="<action>")
    _common(tp)
    tp.set_defaults(func=_templates)
    q = tpsub.add_parser("list", help="list them")
    _common(q)
    q.set_defaults(func=_templates)
    q = tpsub.add_parser("show", help="one template, with the SOUL.md it seeds")
    q.add_argument("id")
    _common(q)
    q.set_defaults(func=_template_show)
