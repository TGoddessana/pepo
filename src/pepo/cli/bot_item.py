"""`pepo bot item ...` (orca: `orca bot item ...`): a bot's items over bot.item.*.

Flags follow orca's CLI so skill and preamble text keeps working with "orca" replaced by "pepo":
  tmp/orca/src/cli/specs/bot-items.ts:15-176      (commands, flags, notes)
  tmp/orca/src/cli/bots/bot-items.ts:120-260      (handlers)
  tmp/orca/src/cli/bots/bot-item-ask-flags.ts     (--ask/--option/--recommended/--multi grouping)
  tmp/orca/src/cli/bots/bot-item-cli-status.ts    (in-progress <-> working, --json names)
  tmp/orca/src/cli/bots/bot-items-format.ts       (one line per write, rows, show)
Writes run as the caller: a bot chat's agent has PEPO_CALLER=bot-chat:<id>; without it you are
the owner and `add` needs --bot. `answer` is pepo's (orca's owner answers in its panel).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

# orca: tmp/orca/src/cli/bots/bot-item-cli-status.ts:10-17
FLAG_OF = {
    "planned": "planned",
    "working": "in-progress",
    "waiting": "waiting",
    "needs_you": "needs-you",
    "done": "done",
    "canceled": "canceled",
}
WORDS = {
    "planned": "Planned",
    "working": "In progress",
    "waiting": "Waiting",
    "needs_you": "Needs you",
    "done": "Done",
    "canceled": "Canceled",
}


def status_from_cli(value: str) -> str:
    """The flag word or its --json name (orca: bot-item-cli-status.ts:24-30)."""
    word = value.strip()
    for stored, flag in FLAG_OF.items():
        if word in (flag, stored, "in_progress" if stored == "working" else stored):
            return stored
    raise SystemExit(f"pepo: --status takes {', '.join(FLAG_OF.values())}")


def _json_status(v: Any) -> Any:
    return "in_progress" if v == "working" else v


def json_view(res: dict[str, Any]) -> dict[str, Any]:
    """A bot.item result as --json prints it: every status by its CLI name."""

    def item(i: dict[str, Any]) -> dict[str, Any]:
        return {**i, "status": _json_status(i.get("status"))}

    def event(e: dict[str, Any]) -> dict[str, Any]:
        d = e.get("data") or {}
        if e.get("kind") == "status":
            d = {**d, "from": _json_status(d.get("from")), "to": _json_status(d.get("to"))}
        elif e.get("kind") == "made":
            d = {**d, "status": _json_status(d.get("status"))}
        return {**e, "data": d}

    out = dict(res)
    if "item" in out:
        out["item"] = item(out["item"])
    if "items" in out:
        out["items"] = [item(i) for i in out["items"]]
    if "events" in out:
        out["events"] = [event(e) for e in out["events"]]
    if "status" in out and "uid" in out:
        out = item(out)
    return out


# ------------------------------------------------------------------ formatting (bot-items-format.ts)


def _title_line(item: dict[str, Any]) -> str:
    return " ".join(item["title"].split())


def _chat_words(item: dict[str, Any]) -> str:
    return "Home Chat" if item.get("chat_kind", "home") == "home" else f"chat:{item['chat_id']}"


def _age(at: int, now: int) -> str:
    minutes = max(0, round((now - at) / 60_000))
    if minutes < 60:
        return f"{minutes}m"
    hours = round(minutes / 60)
    return f"{hours}h" if hours < 48 else f"{round(hours / 24)}d"


def _local(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


def _snoozed(item: dict[str, Any], now: int) -> str | None:
    until = item.get("snoozed_until")
    open_ = item["status"] not in ("done", "canceled")
    return _local(until) if open_ and until and until > now else None


def _snoozed_words(until: str) -> str:
    return (
        f"by your owner until {until}: don't ask about it before then; comments and worker "
        "results stay hidden from them until then, and setting it to Needs you or closing it "
        "brings it back now"
    )


def _asks(item: dict[str, Any]) -> str | None:
    ask = item.get("ask")
    if not ask:
        return None
    if ask.get("questions"):
        return ask["questions"][0]["text"].split("\n")[0]
    return (ask.get("context") or "").split("\n")[0] or None


def format_write(item: dict[str, Any], unchanged: bool = False) -> str:
    parts = [f"item {item['number']}", WORDS[item["status"]], _title_line(item), _chat_words(item)]
    if unchanged:
        parts.append("nothing changed")
    return " · ".join(parts)


def _links_summary(links: list[dict[str, Any]]) -> list[str]:
    workers = [ln for ln in links if ln["kind"] == "dispatch"]
    prs = [f"#{ln['ref'].split('#')[-1]}" for ln in links if ln["kind"] == "pr"]
    out = [f"{len(workers)} worker{'' if len(workers) == 1 else 's'}"] if workers else []
    return out + list(dict.fromkeys(prs))


def format_row(item: dict[str, Any], now: int) -> str:
    what = " · ".join([_title_line(item), *_links_summary(item.get("links") or [])])
    row = (
        f"{item['number']}  {WORDS[item['status']]}  {what}  {_chat_words(item)}  "
        f"{_age(item['updated_at'], now)}"
    )
    until = _snoozed(item, now)
    if until:
        row += f"\n    snoozed {_snoozed_words(until)}"
    if q := _asks(item):
        row += f"\n    asks: {q}"
    if item.get("wait_text"):
        row += f"\n    waits on: {item['wait_text']}"
    return row


def _link_line(ln: dict[str, Any]) -> str:
    if ln["kind"] == "dispatch":
        return (
            f"dispatch:{ln['ref']} · {ln.get('title') or 'worker'} · {ln.get('state') or 'unknown'}"
        )
    if ln["kind"] == "url":
        return f"url:{ln['ref']}"
    return f"{ln['kind']}:{ln['ref']}"


def _event_line(e: dict[str, Any]) -> str | None:
    actor = e["actor"]
    who = "" if actor["kind"] == "bot" else ("Owner: " if actor["kind"] == "owner" else "pepo: ")
    d = e.get("data") or {}
    kind = e["kind"]
    if kind == "made":
        words = f'made "{d.get("title", "")}"'
    elif kind == "edited":
        note = f" ({d['note']})" if d.get("note") else ""
        words = f"edited {', '.join((d.get('fields') or {}).keys())}{note}"
    elif kind == "status":
        frm, to = WORDS.get(d.get("from"), d.get("from")), WORDS.get(d.get("to"), d.get("to"))
        words = f"{frm} → {to}" + (f": {d['note']}" if d.get("note") else "")
    elif kind == "commented":
        words = str(d.get("text") or "")
    elif kind == "linked":
        words = f"linked {', '.join(d.get('links') or [])}"
    elif kind == "snoozed":
        words = f"snoozed until {_local(d['until'])}" if d.get("until") else "snoozed"
    elif kind == "unsnoozed":
        words = "back from snooze early" if d.get("early") else "unsnoozed"
    else:
        return None
    return f"e{e['id']}  {who}{words}"


def format_show(res: dict[str, Any], now: int, after: int = 0) -> str:
    item = res["item"]
    until = _snoozed(item, now)
    lines = [
        f"item {item['number']} · {WORDS[item['status']]} · {_title_line(item)} · "
        f"{_chat_words(item)} · owner {item.get('owner_name') or item['owner_bot_id']}",
        f"Version: {item['version']}",
    ]
    if until:
        lines.append(f"Snoozed {_snoozed_words(until)}.")
    if item.get("description"):
        lines.append(item["description"])
    if item.get("done_means"):
        lines.append(f"Done means: {item['done_means']}")
    if item.get("ask"):
        ask = item["ask"]
        parts = [ask.get("context") or ""] + [
            q["text"]
            + "".join(
                f"\n   - {o['label']}{' (recommended)' if o.get('recommended') else ''}"
                f"{': ' + o['description'] if o.get('description') else ''}"
                for o in q.get("options") or []
            )
            for q in ask.get("questions") or []
        ]
        lines.append("Asks your owner: " + "\n\n".join(p for p in parts if p))
    if item.get("wait_text"):
        lines.append(f"Waits on: {item['wait_text']}")
    if item.get("close_note"):
        lines.append(f"Closed: {item['close_note']}")
    lines += [f"  {_link_line(ln)}" for ln in item.get("links") or []]
    lines.append("")
    for e in res.get("events") or []:
        if e["id"] <= after:
            continue
        line = _event_line(e)
        if line is not None:
            lines.append(line)
    return "\n".join(lines)


# ------------------------------------------------------------------ flags


class _Seq(argparse.Action):
    """Keeps --ask/--option/--recommended/--multi in command-line order (bot-item-ask-flags.ts)."""

    def __call__(self, parser, namespace, values, option_string=None):  # type: ignore[override]
        seq = list(getattr(namespace, "ask_seq", None) or [])
        seq.append((self.dest, True if self.nargs == 0 else values))
        namespace.ask_seq = seq


def ask_from_flags(seq: list[tuple[str, Any]], context: str | None) -> dict[str, Any] | None:
    """orca: bot-item-ask-flags.ts:58-118, onto contracts.rpc.AskInput."""
    if not seq:
        return None
    questions: list[dict[str, Any]] = []
    for name, value in seq:
        if name == "ask":
            if not str(value).strip():
                raise SystemExit("pepo: --ask needs its question.")
            questions.append({"text": value, "options": []})
            continue
        if not questions:
            raise SystemExit(f"pepo: --{name} goes after the --ask it belongs to.")
        q = questions[-1]
        if name == "multi":
            q["multi"] = True
        elif name == "option":
            label, bar, detail = str(value).partition("|")
            opt: dict[str, Any] = {"label": label.strip()}
            if bar and detail.strip():
                opt["description"] = detail.strip()
            q["options"].append(opt)
        else:  # recommended, counting from 1
            try:
                n = int(value)
            except ValueError:
                n = 0
            if n < 1 or n > len(q["options"]):
                raise SystemExit(
                    "pepo: --recommended takes the number of an option given before it, "
                    "counting from 1."
                )
            for i, o in enumerate(q["options"]):
                o["recommended"] = i == n - 1
    ctx = (context or "").strip()
    return {"questions": questions, **({"context": ctx} if ctx else {})}


def _text(a: argparse.Namespace, name: str) -> str | None:
    """`--x` or its `--x-file` twin (a path, or - for stdin)."""
    value = getattr(a, name, None)
    path = getattr(a, f"{name}_file", None)
    if path is not None:
        if value is not None:
            raise SystemExit(f"pepo: pass --{name.replace('_', '-')} or its -file twin, not both.")
        return sys.stdin.read() if path == "-" else Path(path).read_text()
    return value


def _number(raw: str) -> int:
    s = raw.strip().lstrip("#")
    if not s.isdigit():
        raise SystemExit(f"pepo: an item is named by its number, not {raw!r}.")
    return int(s)


def _link_param(number: int, ref: str, bot: str | None) -> dict[str, Any]:
    from pepo.bots.items import parse_link

    try:
        kind, value = parse_link(ref)
    except Exception as e:  # ItemError: refused before the call
        raise SystemExit(f"pepo: {getattr(e, 'message', e)}") from None
    p: dict[str, Any] = {"number": number, "kind": kind.value, "ref": value}
    if bot:
        p["bot"] = bot
    return p


def _print(a: argparse.Namespace, res: Any, text: str) -> None:
    if a.json:
        print(json.dumps(json_view(res), indent=2, ensure_ascii=False))
    else:
        print(text)


def _now() -> int:
    return int(time.time() * 1000)


# ------------------------------------------------------------------ commands


def _call(method: str, params: dict[str, Any]) -> Any:
    from pepo.cli._common import call

    return call(method, params)


def _unsupported(a: argparse.Namespace, *flags: str) -> None:
    """Refuse a flag orca has and pepo does not yet, instead of dropping it silently (a bot would
    believe its file went with the comment)."""
    for flag in flags:
        if getattr(a, flag, None):
            raise SystemExit(f"pepo: --{flag} is not supported yet; leave it out.")


def _add(a: argparse.Namespace) -> int:
    from pepo.cli._common import drop_none

    _unsupported(a, "chat")
    bot = a.bot
    if a.for_ is not None:
        bot = a.for_.removeprefix("bot:")
    params = drop_none(
        {
            "title": a.title,
            "description": _text(a, "description"),
            "done_means": _text(a, "done_means"),
            "status": status_from_cli(a.status) if a.status else None,
            "bot": bot,
        }
    )
    if a.link:
        params["links"] = list(a.link)  # one write, so the bot is woken once
    item = _call("bot.item.add", params)
    _print(a, item, format_write(item))
    return 0


def _set(a: argparse.Namespace) -> int:
    from pepo.cli._common import drop_none

    _unsupported(a, "file")
    if a.expected_version is not None and a.expected_version < 1:
        raise SystemExit("pepo: --expected-version needs a positive integer.")
    comment = _text(a, "comment")
    ask = ask_from_flags(getattr(a, "ask_seq", None) or [], comment)
    params = drop_none(
        {
            "number": _number(a.id),
            "bot": a.bot,
            "expected_version": a.expected_version,
            "title": a.title,
            "description": _text(a, "description"),
            "done_means": _text(a, "done_means"),
            "status": status_from_cli(a.status) if a.status else None,
            "note": _text(a, "note"),
            "reason": _text(a, "reason"),
            "force": True if a.force else None,
            "ask": ask,
            "comment": None if ask else comment,
        }
    )
    item = _call("bot.item.set", params)
    _print(a, item, format_write(item))
    return 0


def _comment(a: argparse.Namespace) -> int:
    _unsupported(a, "file")
    text = _text(a, "text")
    if text is None:
        raise SystemExit("pepo: --text (or --text-file) is required.")
    params: dict[str, Any] = {"number": _number(a.id), "text": text}
    if a.bot:
        params["bot"] = a.bot
    item = _call("bot.item.comment", params)
    _print(a, item, format_write(item))
    return 0


def _close(method: str):
    def run(a: argparse.Namespace) -> int:
        from pepo.cli._common import drop_none

        params = drop_none(
            {
                "number": _number(a.id),
                "bot": a.bot,
                "note": _text(a, "note") if hasattr(a, "note") else None,
                "reason": _text(a, "reason"),
                "force": True if a.force else None,
            }
        )
        item = _call(method, params)
        _print(a, item, format_write(item))
        return 0

    return run


def _link(a: argparse.Namespace) -> int:
    n = _number(a.id)
    item: dict[str, Any] = {}
    for ref in a.ref:
        item = _call("bot.item.link", _link_param(n, ref, a.bot))
    _print(a, item, format_write(item))
    return 0


def _list(a: argparse.Namespace) -> int:
    from pepo.cli._common import drop_none

    statuses = [status_from_cli(s) for s in a.status.split(",") if s.strip()] if a.status else None
    res = _call(
        "bot.item.list",
        drop_none(
            {"bot": a.bot, "status": statuses, "include_closed": a.all or None, "limit": a.limit}
        ),
    )
    now = _now()
    rows = [format_row(i, now) for i in res["items"]]
    _print(a, res, "\n".join(rows) if rows else "No items here.")
    return 0


def _show(a: argparse.Namespace) -> int:
    from pepo.bots.items import parse_event_ref

    params: dict[str, Any] = {"number": _number(a.id)}
    if a.bot:
        params["bot"] = a.bot
    res = _call("bot.item.show", params)
    after = parse_event_ref(a.after) if a.after else 0
    if a.after and after is None:
        raise SystemExit("pepo: --after takes an event id like e41.")
    if a.json and after:
        res = {**res, "events": [e for e in res["events"] if e["id"] > after]}
    _print(a, res, format_show(res, _now(), after or 0))
    return 0


def _parse_when(value: str) -> int:
    v = value.strip()
    if v.isdigit():
        return int(v)
    if v[-1:] in ("m", "h", "d") and v[:-1].isdigit():
        mult = {"m": 60_000, "h": 3_600_000, "d": 86_400_000}[v[-1]]
        return _now() + int(v[:-1]) * mult
    try:
        return int(datetime.fromisoformat(v).timestamp() * 1000)
    except ValueError:
        raise SystemExit("pepo: --snooze takes 30m, 4h, 2d, an ISO time or epoch ms.") from None


def _answer(a: argparse.Namespace) -> int:
    n = _number(a.id)
    params: dict[str, Any] = {"number": n}
    if a.bot:
        params["bot"] = a.bot
    if a.answer:
        shown = _call("bot.item.show", dict(params))
        ask = shown["item"].get("ask") or {}
        questions = ask.get("questions") or []
        if not questions:
            raise SystemExit(f"pepo: item {n} asks no questions; use --comment.")
        if len(a.answer) > len(questions):
            raise SystemExit(f"pepo: item {n} asks {len(questions)} question(s).")
        answers: dict[str, Any] = {}
        for q, words in zip(questions, a.answer, strict=False):
            if q.get("multi"):
                answers[q["text"]] = [w.strip() for w in words.split(",") if w.strip()]
            else:
                answers[q["text"]] = words
        params["answers"] = answers
    comment = _text(a, "comment")
    if comment:
        params["comment"] = comment
    if a.unsnooze:
        params["snooze_until"] = 0
    elif a.snooze:
        params["snooze_until"] = _parse_when(a.snooze)
    item = _call("bot.item.answer", params)
    _print(a, item, format_write(item))
    return 0


def _text_flag(p: argparse.ArgumentParser, name: str, help: str) -> None:
    p.add_argument(f"--{name}", dest=name.replace("-", "_"), help=help)
    p.add_argument(f"--{name}-file", dest=f"{name.replace('-', '_')}_file", metavar="PATH",
                   help=f"read --{name} from a file, or - for stdin")  # fmt: skip


def _common(p: argparse.ArgumentParser, item: bool = True) -> None:
    if item:
        p.add_argument("id", help="item number")
    p.add_argument("--bot", help="the bot's name (the owner acting for a bot)")
    p.add_argument("--json", action="store_true")


def register_bot(bsub: argparse._SubParsersAction) -> None:
    p = bsub.add_parser("item", help="a bot's items: deliverables and Needs you questions")
    sub = p.add_subparsers(dest="item_command", metavar="<item command>", required=True)

    c = sub.add_parser("add", help="track a deliverable or a decision as an item")
    _common(c, item=False)
    c.add_argument("--title", required=True)
    _text_flag(c, "description", "markdown")
    _text_flag(c, "done-means", "what done means")
    c.add_argument("--status", help="planned | in-progress (default)")
    c.add_argument("--link", action="append", help="dispatch:<id>, pr:<owner/repo#n>, URL, file")
    c.add_argument("--for", dest="for_", metavar="bot:<name>", help="the bot it is for")
    c.add_argument("--chat", help="not supported yet: items live in the adding chat")
    c.set_defaults(func=_add)

    c = sub.add_parser("set", help="change an item's fields or status, or ask your owner")
    _common(c)
    c.add_argument("--expected-version", type=int)
    c.add_argument("--title")
    _text_flag(c, "description", "markdown; '' clears it")
    _text_flag(c, "done-means", "'' clears it")
    c.add_argument("--status", help=" | ".join(FLAG_OF.values()))
    _text_flag(c, "comment", "recorded with the move; the context of --ask")
    c.add_argument("--ask", action=_Seq, help="a question line for your owner (repeat)")
    c.add_argument("--option", action=_Seq, help="'<label>[ | <detail>]' for the --ask before it")
    c.add_argument("--recommended", action=_Seq, help="the recommended --option, from 1")
    c.add_argument("--multi", action=_Seq, nargs=0, help="the owner may pick several options")
    _text_flag(c, "note", "waiting: what it waits on; done: a close note")
    _text_flag(c, "reason", "with canceled, or done --force")
    c.add_argument("--force", action="store_true")
    c.add_argument("--file", action="append", help="not supported yet")
    c.set_defaults(func=_set, ask_seq=[])

    c = sub.add_parser("comment", help="add what your owner would want to read later")
    _common(c)
    _text_flag(c, "text", "the comment")
    c.add_argument("--file", action="append", help="not supported yet")
    c.set_defaults(func=_comment)

    c = sub.add_parser("done", help="close an item whose done-means is met")
    _common(c)
    _text_flag(c, "note", "a close note")
    _text_flag(c, "reason", "with --force: why it closes with open work")
    c.add_argument("--force", action="store_true")
    c.set_defaults(func=_close("bot.item.done"))

    c = sub.add_parser("cancel", help="close an item that was dropped, with the reason")
    _common(c)
    _text_flag(c, "reason", "why it was dropped")
    c.add_argument("--force", action="store_true")
    c.set_defaults(func=_close("bot.item.cancel"))

    c = sub.add_parser("link", help="link workers, PRs, URLs or files to an item")
    _common(c)
    c.add_argument("ref", nargs="+", help="dispatch:<id>, pr:<owner/repo#n> or PR URL, URL, file")
    c.set_defaults(func=_link)

    c = sub.add_parser("list", help="list a bot's items, newest change first")
    _common(c, item=False)
    c.add_argument("--status", help="<s>[,<s>]: exact statuses (wins over --all)")
    c.add_argument("--all", action="store_true", help="include closed items")
    c.add_argument("--limit", type=int)
    c.set_defaults(func=_list)

    c = sub.add_parser("show", help="show one item and its activity")
    _common(c)
    c.add_argument("--after", help="only events after this one, e.g. e41")
    c.set_defaults(func=_show)

    c = sub.add_parser("answer", help="(owner) answer an item's Needs you question")
    _common(c)
    c.add_argument("--answer", action="append",
                   help="the answer to each question in order: an option label or your words; "
                        "'a, b' for a pick-several question")  # fmt: skip
    _text_flag(c, "comment", "your own words, sent with the answers")
    c.add_argument("--snooze", help="hide it until: 30m, 4h, 2d, an ISO time or epoch ms")
    c.add_argument("--unsnooze", action="store_true", help="bring a snoozed item back")
    c.set_defaults(func=_answer)
