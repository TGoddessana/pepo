"""`pepo usage`: Stats & Usage in a shell (docs/11 section 2; orca's Settings > Stats & Usage).

  pepo usage [show] [--provider all|claude|codex|opencode|muse] [--range 7d|30d|90d|all]
             [--scope all|pepo] [--project <id>] [--by model|project|day|session] [--no-refresh]
             [--json]
  pepo usage stats [--json]              agents spawned, time agents worked, PRs created
  pepo usage limits [--refresh] [--provider claude|codex|grok|copilot] [--json]
                                         plan usage per account; --refresh asks the providers now
  pepo usage polling [status|on|off]     "Claude usage polling": ask Claude with your sign-in
  pepo usage enable|disable <provider>   usage tracking for one provider (off until enabled)
  pepo usage refresh [--provider ...] [--force]

Tokens and cost are read from the agents' own records on this computer; the cost is an estimate
at API list prices ("Est. API-equivalent cost"), not what a subscription is billed.
"""

from __future__ import annotations

import argparse
import json
from typing import Any

from pepo.cli._common import call, drop_none
from pepo.usage import format as f

PROVIDERS = ("claude", "codex", "opencode", "muse")
NAMES = {
    "all": "All providers",
    "claude": "Claude",
    "codex": "Codex",
    "opencode": "OpenCode",
    "muse": "Muse",
    "grok": "Grok",
    "copilot": "GitHub Copilot",
}
POLLED = ("claude", "codex", "grok", "copilot")  # the providers pepo can ask for plan usage


def _json(data: Any) -> int:
    print(json.dumps(data, indent=2, ensure_ascii=False))
    return 0


def _scan_line(scan: list[dict[str, Any]]) -> str:
    parts = []
    for s in scan:
        if not s["enabled"]:
            parts.append(f"{NAMES[s['provider']]}: Off")
        elif s["scanning"]:
            parts.append(f"{NAMES[s['provider']]}: Scanning")
        elif s.get("last_scan_error"):
            parts.append(f"{NAMES[s['provider']]}: {s['last_scan_error']}")
        elif s.get("last_scan_completed_at"):
            parts.append(f"{NAMES[s['provider']]}: Updated {f.ago(s['last_scan_completed_at'])}")
        else:
            parts.append(f"{NAMES[s['provider']]}: Not scanned yet")
    return "  ".join(parts)


def _breakdown(rows: list[dict[str, Any]], label: str) -> str:
    head = [
        label,
        "Sessions / Turns",
        "Input",
        "Output",
        "Cache read",
        "Cache write",
        "Total",
        "Est. cost",
    ]
    body = [
        [
            (f"{NAMES.get(r['provider'], r['provider'])}  " if r.get("provider") else "")
            + r["label"],
            f"{r['sessions']} / {r['turns']}",
            f.tokens(r["input_tokens"]),
            f.tokens(r["output_tokens"]),
            f.tokens(r["cache_read_tokens"]),
            f.tokens(r["cache_write_tokens"]),
            f.tokens(r["total_tokens"]),
            f.cost(r["estimated_cost_usd"], r["has_unpriced_models"]),
        ]
        for r in rows
    ]
    return f.table(body, head)


def _show(a: argparse.Namespace) -> int:
    if not a.no_refresh:
        call("usage.refresh", {"provider": a.provider})
    snap = call(
        "usage.summary",
        drop_none(
            {
                "provider": a.provider,
                "range": a.range,
                "scope": a.scope,
                "project_id": a.project,
                "sessions": 20 if a.by == "session" else 5,
            }
        ),
    )
    if a.json:
        return _json(snap)
    s = snap["summary"]
    if not any(x["enabled"] for x in snap["scan"]):
        print(
            "Usage tracking is off. Turn it on with: pepo usage enable claude  (or codex, opencode,"
            " muse)"
        )
        return 0
    print(f"Usage Overview  {NAMES[a.provider]}  Range {a.range}  Scope {a.scope}")
    print(_scan_line(snap["scan"]))
    print()
    print(
        f.table(
            [
                ["Total tokens", f.tokens(s["total_tokens"])],
                ["Input tokens", f.tokens(s["input_tokens"])],
                ["Output tokens", f.tokens(s["output_tokens"])],
                ["Cache read", f.tokens(s["cache_read_tokens"])],
                ["Cache write", f.tokens(s["cache_write_tokens"])],
                ["Cache reuse rate", f.percent(s["cache_reuse_rate"])],
                ["Sessions / Turns", f"{s['sessions']} / {s['turns']}"],
                ["Active days", s["active_days"]],
                [
                    "Est. API-equivalent cost",
                    f.cost(s["estimated_cost_usd"], s["has_unpriced_models"]),
                ],
                ["Top model", s["top_model"] or "No model yet"],
                ["Top project", s["top_project"] or "n/a"],
            ]
        )
    )
    if s["has_unpriced_models"]:
        print("+ some models have no list price, so their tokens are not in the cost")
    if a.by == "model":
        print("\nBy model\n" + _breakdown(snap["models"], "Model"))
    elif a.by == "project":
        print("\nBy project\n" + _breakdown(snap["projects"], "Project"))
    elif a.by == "day":
        rows = [
            [d["day"], f.tokens(d["input_tokens"]), f.tokens(d["output_tokens"]),
             f.tokens(d["cache_read_tokens"]), f.tokens(d["cache_write_tokens"]),
             f.tokens(d["total_tokens"])]
            for d in snap["daily"]
        ]  # fmt: skip
        print(
            "\n" + f.table(rows, ["Day", "Input", "Output", "Cache read", "Cache write", "Total"])
        )
    else:
        rows = [
            [f.ago(r["last_active_at"]), NAMES.get(r["provider"], r["provider"]), r["project_label"],
             r["model"] or "Unknown", r["turns"], f.tokens(r["total_tokens"]), r["session_id"]]
            for r in snap["recent_sessions"]
        ]  # fmt: skip
        if rows:
            head = ["Last active", "Agent", "Project", "Model", "Turns", "Total", "Session"]
            print("\nRecent sessions\n" + f.table(rows, head))
    return 0


def _stats(a: argparse.Namespace) -> int:
    s = call("usage.stats")
    if a.json:
        return _json(s)
    if not s["total_agents_spawned"] and not s["total_prs_created"]:
        print("Start your first agent to begin tracking")
        return 0
    print(
        f.table(
            [
                ["Agents spawned", s["total_agents_spawned"]],
                ["Time agents worked", f.duration(s["total_agent_time_ms"])],
                ["PRs created", s["total_prs_created"]],
            ]
        )
    )
    return 0


def limit_lines(limits: list[dict[str, Any]]) -> list[str]:
    lines = []
    for p in limits:
        who = p.get("account_label") or "System default"
        head = f"{NAMES.get(p['provider'], p['provider'])}  {who}"
        if p.get("plan"):
            head += f"  ({p['plan']})"
        if not p.get("active", True):
            head += "  not selected"
        lines.append(head)
        for w in p["windows"]:
            lines.append(
                f"  {f.window_name(w['name']):<4} {f.bar(w['used_percent'])} {w['used_percent']:.0f}%"
                f"  {f.until(w.get('resets_at'))}".rstrip()
            )
        if p.get("error"):
            lines.append(f"  {p['error']}")
        if p.get("updated_at"):
            asked = "  (asked with your sign-in)" if p.get("source") == "usage-api" else ""
            lines.append(f"  Updated {f.ago(p.get('updated_at'))}{asked}")
    return lines


def _limits(a: argparse.Namespace) -> int:
    if a.refresh:
        state = call("usage.poll-limits", drop_none({"provider": a.provider}))
    else:
        state = call("usage.limits")
    if a.json:
        return _json(state)
    if not state["limits"]:
        print(
            "No plan usage yet. `pepo usage limits --refresh` asks Claude, Codex, Grok and"
            " GitHub Copilot; it also shows after an agent started by pepo has answered once."
        )
        return 0
    print("\n".join(limit_lines(state["limits"])))
    return 0


def _polling(a: argparse.Namespace) -> int:
    if a.action in ("on", "off"):
        state = call("usage.set-polling", {"enabled": a.action == "on"})
    else:
        state = call("usage.polling")
    if a.json:
        return _json(state)
    print(f"Claude usage polling: {'On' if state['claude_enabled'] else 'Off'}")
    print(
        "Uses your Claude Code sign-in to check usage and inactive accounts. Turn off to use"
        " live terminal readings only."
    )
    asked = ", ".join(NAMES.get(p, p) for p in state["providers"])
    if asked:
        print(f"Asked every {state['interval_ms'] // 60000} minutes: {asked}")
    else:
        print("No provider is asked.")
    print("An agent that is Off in Settings > Agents is not asked about.")
    if not state["can_ask"]:
        print("This pepo runs on a sandbox agent home: no provider is asked.")
    return 0


def _enable(a: argparse.Namespace) -> int:
    on = a.usage_cmd == "enable"
    call("usage.set-enabled", {"provider": a.provider, "enabled": on})
    print(f"{NAMES[a.provider]} usage tracking: {'Enabled' if on else 'Off'}")
    if on:
        call("usage.refresh", {"provider": a.provider})
    return 0


def _refresh(a: argparse.Namespace) -> int:
    res = call("usage.refresh", {"provider": a.provider, "force": a.force})
    if a.json:
        return _json(res)
    print(_scan_line(res["scan"]))
    return 0


def _add_show_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--provider", choices=["all", *PROVIDERS], default="all")
    p.add_argument("--range", choices=["7d", "30d", "90d", "all"], default="30d")
    p.add_argument(
        "--scope", choices=["all", "pepo"], default="all", help="pepo: only pepo's projects"
    )
    p.add_argument("--project", help="only this pepo project (id)")
    p.add_argument("--by", choices=["model", "project", "day", "session"], default="session")
    p.add_argument("--no-refresh", action="store_true", help="do not look for new records first")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_show)


def register(subparsers: Any) -> None:
    p = subparsers.add_parser("usage", help="tokens, estimated cost and plan usage of your agents")
    _add_show_args(p)
    sub = p.add_subparsers(dest="usage_cmd", metavar="<command>")
    _add_show_args(sub.add_parser("show", help="token and cost summary (the default)"))
    c = sub.add_parser("stats", help="agents spawned, time agents worked, PRs created")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_stats)
    c = sub.add_parser("polling", help="Claude usage polling: status, on, off")
    c.add_argument("action", nargs="?", default="status", choices=["status", "on", "off"])
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_polling)
    c = sub.add_parser("limits", help="plan usage: 5 hour and weekly windows per account")
    c.add_argument("--refresh", action="store_true", help="ask the providers now")
    c.add_argument("--provider", choices=POLLED, help="with --refresh: only this provider")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_limits)
    for name in ("enable", "disable"):
        c = sub.add_parser(name, help=f"{name} usage tracking for one provider")
        c.add_argument("provider", choices=PROVIDERS)
        c.set_defaults(func=_enable)
    c = sub.add_parser("refresh", help="read new records now")
    c.add_argument("--provider", choices=["all", *PROVIDERS], default="all")
    c.add_argument("--force", action="store_true", help="read every record again")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_refresh)
