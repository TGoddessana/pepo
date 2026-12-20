"""`pepo automations list|show|create|edit|remove|run|cancel-run|runs|trigger-options` (P3 lane J).

Names and flags follow orca's `orca automations ...` (tmp/orca/src/cli/specs/automations.ts):
--name --prompt --bot --runs-in new|chat|chat:<id> --results-to --trigger --time --day
--timezone --on (repeatable) --once --by --precheck --precheck-timeout --project --workspace
--workspace-mode --base-branch --agent --model --enabled/--disabled --missed-run-grace-minutes
--json, and pepo's --let-bot-react/--no-let-bot-react (orca's "Let <bot> react" switch). Human output by default (create and show print "results to:" like orca); --json prints
the daemon's answer. Schedules and rules are parsed by the daemon, so the TUI and CLI agree; only
--on and --by are read here (into EventTrigger and epoch ms).
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from pepo.cli._common import call, drop_none, out

DURATION = re.compile(r"^\+?(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?$")
GLYPH = {
    "completed": "✓",
    "dispatched": "●",
    "dispatching": "…",
    "pending": "…",
    "dispatch_failed": "✗",
    "skipped_precheck": "–",
    "skipped_missed": "–",
    "skipped_unavailable": "–",
}


def _die(msg: str) -> SystemExit:
    print(f"pepo: {msg}", file=sys.stderr)
    return SystemExit(2)


def parse_by(value: str, now_ms: int | None = None) -> int:
    """--by: an ISO time (YYYY-MM-DDTHH:MM[:SS][±HH:MM|Z]; no zone = this machine's) or a length
    from now (10m, 2h, 1h30m, 3d)."""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    v = value.strip()
    m = DURATION.match(v)
    if v and m and any(m.groups()):
        d, h, mi = (int(x or 0) for x in m.groups())
        return now + ((d * 24 + h) * 60 + mi) * 60_000
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        raise _die(
            f"--by takes an ISO time like 2026-12-11T17:00+09:00 or a length like 2h, not {value!r}"
        ) from None
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return int(dt.timestamp() * 1000)


def parse_on_values(values: list[str] | None) -> list[dict[str, Any]] | None:
    """--on (repeatable) -> EventTrigger dicts; a single "none" -> [] (edit removes events)."""
    if values is None:
        return None
    if [v.strip().lower() for v in values] == ["none"]:
        return []
    from pepo.automations.triggers import TriggerError, parse_on

    out_: list[dict[str, Any]] = []
    for v in values:
        try:
            out_.append(parse_on(v).model_dump(mode="json", by_alias=True, exclude_none=True))
        except TriggerError as e:
            raise _die(str(e)) from None
    return out_


def _runs_in(value: str | None) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    v = value.strip()
    if v in ("new", "chat"):
        return v, None
    if v.startswith("chat:") and len(v) > 5:
        return "chat", v[5:]
    raise _die("--runs-in takes new, chat or chat:<id> (from `pepo bot chats`)")


def _workspace_mode(value: str | None) -> str | None:
    if value is None:
        return None
    v = value.replace("-", "_")
    if v not in ("existing", "new_per_run"):
        raise _die("--workspace-mode takes existing or new-per-run")
    return v


def _prompt(args: argparse.Namespace) -> str | None:
    pf = getattr(args, "prompt_file", None)
    if pf is None:
        return args.prompt
    if args.prompt is not None:
        raise _die("pass --prompt or --prompt-file, not both")
    if pf == "-":
        return sys.stdin.read()
    try:
        return Path(pf).expanduser().read_text()
    except OSError as e:
        raise _die(f"cannot read {pf}: {e.strerror}") from None


def _enabled(args: argparse.Namespace) -> bool | None:
    if args.enabled and args.disabled:
        raise _die("pass --enabled or --disabled, not both")
    return True if args.enabled else False if args.disabled else None


def create_params(args: argparse.Namespace) -> dict[str, Any]:
    runs_in, chat = _runs_in(args.runs_in)
    by = parse_by(args.by) if args.by else None
    if by is not None and not args.once:
        raise _die("--by goes with --once (a wait)")
    p = drop_none(
        {
            "name": args.name,
            "prompt": _prompt(args),
            "bot": args.bot,
            "runs_in": runs_in,
            "chat": chat,
            "results_to": args.results_to,
            "let_bot_react": args.let_bot_react,
            "project": args.project,
            "agent": args.agent,
            "mode": args.mode,
            "workspace_mode": _workspace_mode(args.workspace_mode),
            "worktree": args.workspace,
            "base_branch": args.base_branch,
            "model": args.model,
            "trigger": args.trigger,
            "time": args.time,
            "day": args.day,
            "timezone": args.timezone,
            "on": parse_on_values(args.on),
            "once": True if args.once else None,
            "once_by": by,
            "precheck": args.precheck,
            "precheck_timeout_s": args.precheck_timeout,
            "enabled": _enabled(args),
            "missed_run_grace_minutes": args.missed_run_grace_minutes,
        }
    )
    if "name" not in p:
        raise _die("--name is required")
    if "prompt" not in p:
        raise _die("--prompt is required")
    return p


def edit_params(args: argparse.Namespace) -> dict[str, Any]:
    runs_in, chat = _runs_in(args.runs_in)
    return drop_none(
        {
            "id": _id(args),
            "name": args.name,
            "prompt": _prompt(args),
            "runs_in": runs_in,
            "chat": chat,
            "results_to": args.results_to,
            "let_bot_react": args.let_bot_react,
            "trigger": args.trigger,
            "time": args.time,
            "day": args.day,
            "timezone": args.timezone,
            "on": parse_on_values(args.on),
            "once_by": parse_by(args.by) if args.by else None,
            "precheck": args.precheck,
            "precheck_timeout_s": args.precheck_timeout,
            "enabled": _enabled(args),
            "missed_run_grace_minutes": args.missed_run_grace_minutes,
        }
    )


def _id(args: argparse.Namespace) -> str:
    ref = getattr(args, "id", None) or getattr(args, "ref", None)
    if not ref:
        raise _die("which automation? pass its id (see `pepo automations list`)")
    return str(ref)


# ------------------------------------------------------------------ human output


def when(ms: int | None) -> str:
    if not ms:
        return "-"
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


def run_line(r: dict[str, Any]) -> str:
    glyph = GLYPH.get(r["status"], "?")
    extra = ""
    if r.get("occurrence_count", 1) > 1:
        extra = f" x{r['occurrence_count']}"
    why = f"  {r['error']}" if r.get("error") else ""
    return f"  {glyph} {when(r['scheduled_for'])}  {r['trigger']:<9} {r['status']}{extra}{why}"


def _trigger_text(tr: dict[str, Any]) -> str:
    from pepo.automations.triggers import describe_trigger
    from pepo.contracts.automations import EventTrigger

    return describe_trigger(EventTrigger.model_validate(tr))


def show_text(d: dict[str, Any]) -> str:
    a = d["automation"]
    state = "" if a["enabled"] else "  (disabled)"
    target = (
        f"bot {a['bot']['bot_id']}, runs in {a['bot']['runs_in']}"
        + (f" ({a['bot']['chat_id']})" if a["bot"].get("chat_id") else "")
        if a.get("bot")
        else f"project {a['project']['project_id']}, {a['project']['agent']}, "
        f"{a['project']['workspace_mode'].replace('_', '-')}"
    )
    lines = [f"{a['name']}  {a['id']}{state}", f"  {target}"]
    if d.get("schedule_text"):
        lines.append(f"  {d['schedule_text']}")
    if a.get("once"):
        by = a["once"].get("by")
        lines.append(f"  wait: once{f', by {when(by)}' if by else ', no deadline (7 days)'}")
    for tr in a.get("on") or []:
        lines.append(f"  on {_trigger_text(tr)}")
    if a.get("precheck"):
        pc = a["precheck"]
        lines.append(f"  precheck: {pc['command']} ({pc['timeout_s']}s)")
    lines.append(
        f"  next run: {when(a.get('next_run_at'))}   last run: {when(a.get('last_run_at'))}"
    )
    if d.get("results_text"):
        lines.append(f"  {d['results_text']}")
    runs = d.get("runs") or []
    if runs:
        lines.append("  recent runs:")
        lines += [run_line(r) for r in runs[:10]]
    return "\n".join(lines)


def list_line(a: dict[str, Any]) -> str:
    who = f"bot {a['bot']['bot_id']}" if a.get("bot") else f"project {a['project']['project_id']}"
    sched = a.get("rrule") or a.get("cron") or ("once" if a.get("once") else "events")
    state = "" if a["enabled"] else "  disabled"
    return f"{a['id']}  {a['name']}  {who}  {sched}  next {when(a.get('next_run_at'))}{state}"


# ------------------------------------------------------------------ commands


def _list(args: argparse.Namespace) -> int:
    res = call("automations.list", drop_none({"bot": args.bot}))
    if args.json:
        out(res)
    elif not res["automations"]:
        print("no automations")
    else:
        for a in res["automations"]:
            print(list_line(a))
    return 0


def _show(args: argparse.Namespace) -> int:
    res = call("automations.show", {"id": _id(args)})
    out(res) if args.json else print(show_text(res))
    return 0


def _create(args: argparse.Namespace) -> int:
    a = call("automations.create", create_params(args))
    if args.json:
        out(a)
        return 0
    d = call("automations.show", {"id": a["id"]})
    print("created " + show_text(d))
    return 0


def _edit(args: argparse.Namespace) -> int:
    a = call("automations.edit", edit_params(args))
    if args.json:
        out(a)
        return 0
    print("updated " + show_text(call("automations.show", {"id": a["id"]})))
    return 0


def _remove(args: argparse.Namespace) -> int:
    res = call("automations.remove", {"id": _id(args)})
    out(res) if args.json else print(f"removed {_id(args)}")
    return 0


def _run(args: argparse.Namespace) -> int:
    r = call("automations.run", {"id": _id(args)})
    out(r) if args.json else print(
        f"run {r['id']}: {r['status']}" + (f"  {r['error']}" if r.get("error") else "")
    )
    return 0


def _cancel(args: argparse.Namespace) -> int:
    run_id = args.run or (args.ref if args.ref and args.ref.startswith("arun_") else None)
    if not run_id:
        raise _die("which run? pass --run <run-id> (see `pepo automations runs`)")
    r = call("automations.cancel-run", {"run_id": run_id})
    out(r) if args.json else print(f"run {r['id']}: {r['status']}")
    return 0


def _runs(args: argparse.Namespace) -> int:
    statuses = [s for s in (args.status or "").split(",") if s] or None
    res = call(
        "automations.runs",
        drop_none(
            {
                "automation_id": args.id or args.ref,
                "bot": args.bot,
                "status": statuses,
                "limit": args.limit,
                "before": args.before,
            }
        ),
    )
    if args.json:
        out(res)
    elif not res["runs"]:
        print("no runs")
    else:
        for r in res["runs"]:
            print(f"{r['id']}  {r['automation_id']}" + run_line(r))
    return 0


def _trigger_options(args: argparse.Namespace) -> int:
    res = call("automations.trigger-options", {})
    sources = res["sources"]
    if args.source:
        sources = {k: v for k, v in sources.items() if k == args.source}
    if args.json:
        out({"sources": sources})
    else:
        for src, evs in sources.items():
            print(f"{src}: {', '.join(evs)}")
    return 0


# ------------------------------------------------------------------ parsers


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--json", action="store_true", help="print the daemon's JSON answer")


def _ref(p: argparse.ArgumentParser) -> None:
    p.add_argument("ref", nargs="?", metavar="id", help="automation id")
    p.add_argument("--id", help="automation id (same as the positional id)")


def _schedule_flags(p: argparse.ArgumentParser, *, edit: bool) -> None:
    none = ', or "none" to remove it' if edit else ""
    p.add_argument(
        "--trigger",
        help="hourly | daily | weekdays | weekly, a 5-field cron, or an RRULE body" + none,
    )
    p.add_argument("--time", help="HH:MM for a preset (default 09:00)")
    p.add_argument("--day", type=int, help="0-6 for weekly (0 = Sunday, default 1)")
    p.add_argument("--timezone", help="IANA zone (default: this machine's)")
    p.add_argument(
        "--on",
        action="append",
        help='event rule, repeatable: "slack.mentioned in=C0123 contains=deploy from=U07" '
        "or slack:mentioned[:C0123]" + (' ("none" removes them)' if edit else ""),
    )
    p.add_argument("--by", help="a wait's deadline: ISO time or a length (2h, 1h30m, 3d)")
    p.add_argument("--precheck", help='shell command; non-zero exit skips the run ("" removes)')
    p.add_argument("--precheck-timeout", type=int, help="seconds (default 60, max 600)")
    p.add_argument("--runs-in", help="new | chat | chat:<id> (bots)")
    p.add_argument(
        "--results-to", help="chat | thread | none | channel:<conn>:<channel> | linear:<ENG-123>"
    )
    p.add_argument(
        "--let-bot-react",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="results to the bot's Home Chat start a turn so the bot can act on them; off "
        "(the default) they wait there as a note the bot reads with your next message",
    )
    p.add_argument("--enabled", action="store_true")
    p.add_argument("--disabled", action="store_true")
    p.add_argument("--missed-run-grace-minutes", type=int, help="default 720")
    p.add_argument("--name")
    p.add_argument("--prompt")
    p.add_argument("--prompt-file", help="read the prompt from a file, - for stdin")


def register(sub: argparse._SubParsersAction) -> None:
    top = sub.add_parser(
        "automations", help="scheduled and event-started runs for bots and projects"
    )
    asub = top.add_subparsers(dest="automations_command", metavar="<action>")
    top.set_defaults(func=lambda a: (top.print_help(), 0)[1])

    p = asub.add_parser("list", aliases=["ls"], help="list automations")
    p.add_argument("--bot", help="only this bot's")
    _common(p)
    p.set_defaults(func=_list)

    p = asub.add_parser("show", help="one automation with its schedule, results and recent runs")
    _ref(p)
    _common(p)
    p.set_defaults(func=_show)

    p = asub.add_parser("create", help="create an automation")
    _schedule_flags(p, edit=False)
    p.add_argument("--bot", help="run as this bot (its folder, its agent)")
    p.add_argument(
        "--once", action="store_true", help="a wait: run once, on the first --on event or at --by"
    )
    p.add_argument("--project", help="run an agent in this project (id, name or path)")
    p.add_argument("--workspace", help="an existing worktree of the project (id or name)")
    p.add_argument("--workspace-mode", help="existing | new-per-run (default new-per-run)")
    p.add_argument("--base-branch", help="base for a new worktree per run")
    p.add_argument("--agent", help="agent for a project automation (default claude)")
    p.add_argument("--mode", choices=["terminal", "chat"], help="terminal (default) or chat")
    p.add_argument("--model", help="model id for that agent")
    _common(p)
    p.set_defaults(func=_create)

    p = asub.add_parser("edit", help="change an automation")
    _ref(p)
    _schedule_flags(p, edit=True)
    _common(p)
    p.set_defaults(func=_edit)

    p = asub.add_parser("remove", aliases=["delete"], help="remove an automation and its runs")
    _ref(p)
    _common(p)
    p.set_defaults(func=_remove)

    p = asub.add_parser("run", help="run an automation now (skips the precheck)")
    _ref(p)
    _common(p)
    p.set_defaults(func=_run)

    p = asub.add_parser("cancel-run", help="mark a started run failed (does not stop the agent)")
    _ref(p)
    p.add_argument("--run", help="the run id")
    _common(p)
    p.set_defaults(func=_cancel)

    p = asub.add_parser("runs", help="run history, newest first")
    _ref(p)
    p.add_argument("--bot", help="only this bot's automations")
    p.add_argument("--status", help="comma-separated statuses")
    p.add_argument("--limit", type=int)
    p.add_argument("--before", type=int, help="scheduled_for cursor (ms)")
    _common(p)
    p.set_defaults(func=_runs)

    p = asub.add_parser("trigger-options", help="the events a bot automation can start on")
    p.add_argument("--source", help="one source only")
    p.add_argument("--bot", help="(accepted for orca compatibility)")
    _common(p)
    p.set_defaults(func=_trigger_options)
