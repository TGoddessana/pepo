"""`pepo bot create|list|show|set|pause|resume|delete|chats|chat|reply` (lane F, bot core).

Names and flags follow orca's `orca bot ...` where orca has the command
(tmp/orca/src/cli/specs/bot.ts): `bot create --name --purpose --agent --model`, `bot list`,
`bot set --bot <name> --model`, `bot chats [--bot <name>] [--all]`,
`bot reply --text <text> | --text-file <path|-> [--file <path>]...`. orca has no CLI for show,
pause, resume or delete (its UI does them); pepo adds them with the same `--bot <name>` flag.
`update` and `get` are accepted as spellings of `set` and `show`.

Run from a bot's chat (PEPO_CALLER=bot-chat:<id>), commands act as that bot: `--bot` defaults to
it, and the daemon refuses anything naming another bot. JSON output by default; --plain for a
short human-readable form.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Any

from pepo.cli._common import call, drop_none, out
from pepo.contracts.paths import ENV_CALLER, PepoPaths

PERMISSION_MODES = ["default", "acceptEdits", "plan", "bypassPermissions", "dontAsk", "auto"]
SELF = "self"


def _die(msg: str) -> SystemExit:
    print(f"pepo: {msg}", file=sys.stderr)
    return SystemExit(2)


def _in_bot_chat() -> bool:
    return os.environ.get(ENV_CALLER, "").startswith("bot-chat:")


def _bot_ref(args: argparse.Namespace, required: bool = True) -> str | None:
    ref = getattr(args, "bot", None) or getattr(args, "ref", None)
    if ref:
        return ref
    if _in_bot_chat():
        return SELF  # the daemon resolves it to the calling bot
    if required:
        raise _die("which bot? pass --bot <name>")
    return None


def _read_text(text: str | None, text_file: str | None) -> str | None:
    if text_file is None:
        return text
    if text is not None:
        raise _die("pass --text or --text-file, not both")
    if text_file == "-":
        return sys.stdin.read()
    try:
        return Path(text_file).expanduser().read_text()
    except OSError as e:
        raise _die(f"cannot read {text_file}: {e.strerror}") from None


# orca: tmp/orca/src/shared/bot-soul.ts:9-25 (soulDescription)
_STARTER_LINE = re.compile(
    r"^Describe .+ here: what it is for, how it talks, and what it must never do\.$"
)


def soul_description(soul: str) -> str | None:
    """The first paragraph of SOUL.md that isn't a heading, or None (also for the starter line)."""
    paragraphs = [
        re.sub(r"\s*\n\s*", " ", p).strip()
        for p in re.split(r"\n\s*\n", soul.replace("\r\n", "\n").strip())
    ]
    first = next((p for p in paragraphs if p and not p.startswith("#")), None)
    return None if first is None or _STARTER_LINE.match(first) else first


def _purpose(bot: dict[str, Any]) -> str | None:
    try:
        soul = (PepoPaths.from_env().bot_home(bot["folder"]) / "SOUL.md").read_text()
    except OSError:
        return None
    return soul_description(soul)


def _plain_bot(b: dict[str, Any]) -> str:
    runs = b["agent"] + (f" ({b['model']})" if b.get("model") else "")
    state = "  paused" if b.get("paused") else ""
    purpose = _purpose(b)
    line = f"{b['name']}  bot:{b['name']}  {runs}{state}  {b['id']}"
    return line + (f"\n    {purpose}" if purpose else "")


def _plain_chat(c: dict[str, Any]) -> str:
    title = c.get("title") or c["kind"]
    closed = "  closed" if c.get("closed_at") else ""
    return f"{c['id']}  {c['kind']}  {title}  chat {c['chat_session_id']}{closed}"


# ------------------------------------------------------------------------------------ commands


def _create(args: argparse.Namespace) -> int:
    name = args.name if args.name is not None else (args.ref or "")
    soul = _read_text(args.purpose or args.soul, args.soul_file)
    params = drop_none(
        {
            "name": name,
            "soul": soul,
            "agent": args.agent,
            "model": args.model,
            "permission_mode": args.permission_mode,
            "template": args.template,  # v2.3: `pepo bot templates` lists them
        }
    )
    bot = call("bot.create", params)
    if args.plain:
        home = PepoPaths.from_env().bot_home(bot["folder"])
        print(f"created {bot['name']} ({bot['id']})  home {home}")
    else:
        out(bot)
    return 0


def _list(args: argparse.Namespace) -> int:
    res = call("bot.list")
    if args.plain:
        if not res["bots"]:
            print("no bots yet · pepo bot create --name <name> --purpose '<one sentence>'")
        for b in res["bots"]:
            print(_plain_bot(b))
    else:
        out(res)
    return 0


def _show(args: argparse.Namespace) -> int:
    res = call("bot.get", {"bot": _bot_ref(args)})
    if args.plain:
        print(_plain_bot(res["bot"]))
        print(f"    {res['needs_you']} need you · {res['working']} in progress")
        print(f"    home {PepoPaths.from_env().bot_home(res['bot']['folder'])}")
        for c in res["chats"]:
            print("  " + _plain_chat(c))
    else:
        out(res)
    return 0


def _set(args: argparse.Namespace) -> int:
    params = drop_none(
        {
            "bot": _bot_ref(args),
            "name": args.name,
            "model": args.model,
            "permission_mode": args.permission_mode,
            "stale_days": args.stale_days,
        }
    )
    if len(params) == 1:
        raise _die("nothing to change: pass --model, --name, --permission-mode or --stale-days")
    bot = call("bot.update", params)
    print(_plain_bot(bot)) if args.plain else out(bot)
    return 0


def _pause(args: argparse.Namespace, paused: bool) -> int:
    bot = call("bot.pause", {"bot": _bot_ref(args), "paused": paused})
    if args.plain:
        print(f"{bot['name']} {'paused' if paused else 'resumed'}")
    else:
        out(bot)
    return 0


def _delete(args: argparse.Namespace) -> int:
    ref = _bot_ref(args)
    bot = call("bot.get", {"bot": ref})["bot"]
    # purge: the daemon also removes the home folder (orca deleteFolder,
    # tmp/orca/src/shared/rpc-contract/bots-lifecycle-params.ts:230-236)
    call("bot.delete", {"bot": bot["id"], "purge": bool(args.purge)})
    folder = PepoPaths.from_env().bot_home(bot["folder"])
    res = {"ok": True, "bot": bot["id"], "folder": str(folder), "folder_kept": not args.purge}
    if args.plain:
        kept = "removed" if args.purge else "kept (delete it with --purge)"
        print(f"deleted {bot['name']}; home {folder} {kept}")
    else:
        out(res)
    return 0


def _chats(args: argparse.Namespace) -> int:
    res = call("bot.get", {"bot": _bot_ref(args)})
    chats = [c for c in res["chats"] if args.all or not c.get("closed_at")]
    if args.plain:
        here = os.environ.get(ENV_CALLER, "").removeprefix("bot-chat:")
        for c in chats:
            mark = "  (this chat)" if c["id"] == here else ""
            print(_plain_chat(c) + mark)
    else:
        out({"bot": res["bot"]["id"], "chats": chats})
    return 0


def _chat_open(args: argparse.Namespace) -> int:
    params = drop_none({"bot": _bot_ref(args), "kind": args.kind, "title": args.title})
    res = call("bot.chat.open", params)
    print(_plain_chat(res["bot_chat"])) if args.plain else out(res)
    return 0


def _chat_send(args: argparse.Namespace) -> int:
    text = _read_text(args.text, args.text_file)
    if not text:
        raise _die("pass --text or --text-file")
    call("bot.chat.send", {"bot_chat_id": args.bot_chat_id, "text": text})
    print("sent") if args.plain else out({"ok": True})
    return 0


def _reply(args: argparse.Namespace) -> int:
    text = _read_text(args.text, args.text_file) or ""
    files = [str(Path(f).expanduser().resolve()) for f in args.file or []]
    if not text.strip() and not files:
        raise _die("pass --text, --text-file or --file")
    res = call("bot.reply", {"text": text, "files": files})
    where = res.get("posted_to") if isinstance(res, dict) else None
    if args.plain:
        print(f"posted to {where}" if where else "posted")
    else:
        out({"ok": True, "posted_to": where})
    return 0


# ------------------------------------------------------------------------------------ parsers


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--json", action="store_true", help="JSON output (the default)")
    p.add_argument("--plain", action="store_true", help="short human-readable output")


def _bot_arg(p: argparse.ArgumentParser) -> None:
    p.add_argument("ref", nargs="?", metavar="bot", help="bot name or id")
    p.add_argument("--bot", help="bot name or id (default from a bot's chat: that bot)")


def register_bot(bsub: argparse._SubParsersAction) -> None:
    p = bsub.add_parser("create", help="create a bot (its home folder and record)")
    p.add_argument("ref", nargs="?", metavar="name", help="same as --name")
    p.add_argument("--name", help="the bot's name (unique, up to 64 characters)")
    p.add_argument("--purpose", help="one sentence: what it is for (the start of its SOUL.md)")
    p.add_argument("--soul", help="SOUL.md text (same as --purpose)")
    p.add_argument("--soul-file", help="read SOUL.md text from a file, - for stdin")
    p.add_argument("--agent", help="agent it runs on (default claude)")
    p.add_argument("--model", help="model id for that agent")
    p.add_argument("--permission-mode", choices=PERMISSION_MODES)
    p.add_argument("--template", help="start from a built-in template (pepo bot templates)")
    _common(p)
    p.set_defaults(func=_create)

    p = bsub.add_parser("list", aliases=["ls"], help="list bots, what each is for, its address")
    _common(p)
    p.set_defaults(func=_list)

    p = bsub.add_parser("show", aliases=["get"], help="one bot with its chats and counts")
    _bot_arg(p)
    _common(p)
    p.set_defaults(func=_show)

    p = bsub.add_parser("set", aliases=["update"], help="change a bot's model, name or mode")
    _bot_arg(p)
    p.add_argument("--model", help="model id")
    p.add_argument("--name", help="new name (the folder stays)")
    p.add_argument("--permission-mode", choices=PERMISSION_MODES)
    p.add_argument("--stale-days", type=int, help="days before an untouched item goes stale")
    _common(p)
    p.set_defaults(func=_set)

    p = bsub.add_parser("pause", help="pause a bot: it takes no turns until resumed")
    _bot_arg(p)
    _common(p)
    p.set_defaults(func=lambda a: _pause(a, True))

    p = bsub.add_parser("resume", help="resume a paused bot (queued messages go out)")
    _bot_arg(p)
    _common(p)
    p.set_defaults(func=lambda a: _pause(a, False))

    p = bsub.add_parser("delete", aliases=["rm"], help="delete a bot (its home folder stays)")
    _bot_arg(p)
    p.add_argument("--purge", action="store_true", help="also delete its home folder")
    _common(p)
    p.set_defaults(func=_delete)

    p = bsub.add_parser("chats", help="list a bot's chats: id, kind, title")
    p.add_argument("--bot", help="bot name or id (default from a bot's chat: that bot)")
    p.add_argument("--all", action="store_true", help="include closed chats")
    p.set_defaults(ref=None)
    _common(p)
    p.set_defaults(func=_chats)

    chat = bsub.add_parser("chat", help="open a bot chat or send it a message")
    csub = chat.add_subparsers(dest="chat_command", metavar="<action>")
    # Bound to `chat`, not `p`: `p` is rebound below, and a lambda reads it when called.
    chat.set_defaults(func=lambda a: (chat.print_help(), 0)[1])
    c = csub.add_parser("open", help="the bot's Home Chat (or a new chat with --kind chat)")
    _bot_arg(c)
    c.add_argument("--kind", choices=["home", "chat"], default=None)
    c.add_argument("--title", help="title of a new chat")
    _common(c)
    c.set_defaults(func=_chat_open)
    c = csub.add_parser("send", help="send a message to a bot chat (queued while it works)")
    c.add_argument("bot_chat_id", help="bot chat id (from `pepo bot chats`)")
    c.add_argument("--text", help="message text")
    c.add_argument("--text-file", help="read the message from a file, - for stdin")
    _common(c)
    c.set_defaults(func=_chat_send)

    p = bsub.add_parser("reply", help="from a bot's chat: post a note there, as the bot")
    p.add_argument("--text", help="what to post")
    p.add_argument("--text-file", help="read the text from a file, - for stdin")
    p.add_argument("--file", action="append", help="attach a file (repeat for several)")
    _common(p)
    p.set_defaults(func=_reply)
