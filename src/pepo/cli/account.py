"""`pepo account` (also `pepo accounts`): AI provider accounts (docs/11 section 4; orca's
`orca account add | list | select | rm`, tmp/orca/src/cli/specs/account.ts).

  pepo account list [--json]
  pepo account add <claude|codex|opencode|devin> [--print]
  pepo account finish <provider> <account>          after a sign-in started with --print
  pepo account select <provider> <account|default> [--restart | --idle | --keep]
  pepo account rename <provider> <account> [<name>]
  pepo account signin <provider> <account> [--print]      sign in to a saved account again
  pepo account rm <provider> <account>
  pepo account sessions <provider> [--restart [<agent session id>...]]
  pepo account auto [status|on|off]                       switch accounts automatically at a limit
  pepo account order <claude|codex> <account>...          the order automatic switching tries
  pepo account pause <claude|codex> <account>             leave it out of automatic switching
  pepo account unpause <claude|codex> <account>

<account> is an account's id (or the start of it), its email, or the name you gave it.

`add` makes a folder for the account under PEPO_HOME/accounts and runs the agent's own login
command in this terminal with that folder as its config folder. pepo never sees, copies or prints
the sign-in; your own sign-in ("System default") is not touched.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from typing import Any

from pepo.cli._common import call

PROVIDERS = ("claude", "codex", "opencode", "devin")
SWITCHED = ("claude", "codex")  # the providers automatic switching moves (as in orca)
SKIP_REASONS = {
    "no-other-account": "there is no other account to switch to",
    "cooling-down": "every other account has hit its limit too",
    "not-signed-in": "the other accounts are not signed in",
    "paused": "the other accounts are paused",
}
DEFAULT_WORDS = ("default", "system", "system-default", "none")
REASONS = {
    "no-session": "Can't resume",
    "unknown-account": "Account unknown",
    "worker": "Managed by its coordinator",
    "failed": "Did not restart",
}


def _json(data: Any) -> int:
    print(json.dumps(data, indent=2, ensure_ascii=False))
    return 0


def _provider(state: dict[str, Any], provider: str) -> dict[str, Any]:
    return next(p for p in state["providers"] if p["provider"] == provider)


def resolve(state: dict[str, Any], provider: str, ref: str) -> str | None:
    """An account id from what the person typed; None for System default."""
    if ref.lower() in DEFAULT_WORDS:
        return None
    accounts = _provider(state, provider)["accounts"]
    low = ref.lower()
    exact = [
        a
        for a in accounts
        if low in (a["id"].lower(), (a.get("email") or "").lower(), a["label"].lower())
    ]
    found = exact or [a for a in accounts if a["id"].lower().startswith(low)]
    if len(found) != 1:
        names = ", ".join(a["label"] for a in accounts) or "none added yet"
        word = "matches more than one account" if found else "is not an account"
        print(f"pepo: {ref!r} {word} ({names})", file=sys.stderr)
        raise SystemExit(2)
    return str(found[0]["id"])


def account_lines(state: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for p in state["providers"]:
        lines.append(p["name"])
        active = p["active_account_id"]
        sd = p["system_default"]
        who = sd.get("email") or "not signed in"
        plan = f" ({sd['plan']})" if sd.get("plan") else ""
        lines.append(f"  {'*' if active is None else ' '} System default  {who}{plan}")
        for a in p["accounts"]:
            mark = "*" if a["id"] == active else " "
            extra = [a.get("organization") or "", a.get("plan") or ""]
            if a.get("display_name") and a.get("email"):
                extra.insert(0, a["email"])
            if a["needs_sign_in"]:
                extra.append("Sign in again")
            detail = "  ".join(e for e in extra if e)
            lines.append(f"  {mark} {a['label']}  {a['id'][:8]}  {detail}".rstrip())
            if a["id"] in (p.get("paused") or []):
                lines[-1] += "  Paused"
            if a["id"] in (p.get("cooling_down") or {}):
                lines[-1] += "  Hit its limit"
        for var in p.get("env_overrides") or []:
            lines.append(
                f"  ! {var} is set in pepo's environment: {p['name']} uses it before any account"
            )
        for var in p.get("stripped_env") or []:
            lines.append(f"  {var} is set in pepo's environment: left out of {p['name']} launches")
    signed = [s for s in state.get("local_sign_ins") or [] if s["signed_in"] or s.get("error")]
    if signed:
        lines.append("Signed in on this computer (pepo only reads who)")
        for s in signed:
            who = s.get("who") or ("Signed in" if s["signed_in"] else "Not signed in")
            note = f"  {s['error']}" if s.get("error") else ""
            lines.append(f"    {s['name']}  {who}{note}")
    return lines


def automatic_lines(state: dict[str, Any]) -> list[str]:
    lines = [
        f"Switch accounts automatically: {'On' if state.get('automatic_switching') else 'Off'}"
    ]
    last = state.get("last_automatic_switch")
    if last and last.get("to_label"):
        lines.append(
            f"  Last: {last['provider']} moved from {last['from_label']} to {last['to_label']}"
        )
    elif last:
        why = SKIP_REASONS.get(last.get("reason") or "", last.get("reason") or "")
        lines.append(f"  Last: {last['from_label']} hit its limit; {why}")
    return lines


def _list(a: argparse.Namespace) -> int:
    state = call("accounts.list")
    if a.json:
        return _json(state)
    print("\n".join(account_lines(state)))
    print("* = used by new agents")
    print("\n".join(automatic_lines(state)))
    return 0


def _auto(a: argparse.Namespace) -> int:
    if a.action in ("on", "off"):
        state = call("accounts.set-automatic", {"enabled": a.action == "on"})
    else:
        state = call("accounts.list")
    if a.json:
        return _json(state)
    print("\n".join(automatic_lines(state)))
    print(
        "When the selected Claude or Codex account hits its limit, new agents move to the next"
        " account in order that has room. Idle agents follow your `when switching` setting."
    )
    return 0


def _order(a: argparse.Namespace) -> int:
    state = call("accounts.list")
    ids = [resolve(state, a.provider, ref) for ref in a.accounts]
    if None in ids:
        print("pepo: System default has no place in the order", file=sys.stderr)
        return 2
    state = call("accounts.set-automatic", {"provider": a.provider, "order": ids})
    print("  ".join(x["label"] for x in _provider(state, a.provider)["accounts"]))
    return 0


def _pause(a: argparse.Namespace) -> int:
    state = call("accounts.list")
    account_id = resolve(state, a.provider, a.account)
    if account_id is None:
        print("pepo: System default cannot be paused", file=sys.stderr)
        return 2
    paused = set(_provider(state, a.provider).get("paused") or [])
    if a.account_cmd == "pause":
        paused.add(account_id)
    else:
        paused.discard(account_id)
    state = call("accounts.set-automatic", {"provider": a.provider, "paused": sorted(paused)})
    print("\n".join(account_lines({**state, "local_sign_ins": []})))
    return 0


def _command(sign_in: dict[str, Any]) -> str:
    env = " ".join(f"{k}={shlex.quote(v)}" for k, v in sign_in["env"].items())
    return f"{env} {shlex.join(sign_in['argv'])}"


def _sign_in(provider: str, account_id: str | None, print_only: bool) -> int:
    params: dict[str, Any] = {"provider": provider}
    if account_id:
        params["account_id"] = account_id
    sign_in = call("accounts.add", params)
    ref = {"provider": provider, "account_id": sign_in["account_id"]}
    if print_only:
        print("Run this in a terminal and finish the sign-in:")
        print(f"  {_command(sign_in)}")
        print(f"Then: pepo account finish {provider} {sign_in['account_id']}")
        return 0
    print(f"Signing in with: {_command(sign_in)}", file=sys.stderr)
    try:
        code = subprocess.call(sign_in["argv"], env={**os.environ, **sign_in["env"]})
    except FileNotFoundError:
        call("accounts.cancel", ref)
        print(f"pepo: {sign_in['argv'][0]} is not installed or not on PATH", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        call("accounts.cancel", ref)
        print("Sign-in cancelled.", file=sys.stderr)
        return 130
    if code != 0:
        call("accounts.cancel", ref)
        print(f"pepo: the sign-in command ended with {code}; nothing was added", file=sys.stderr)
        return 2
    try:
        state = call("accounts.finish", ref)
    except SystemExit:
        call("accounts.cancel", ref)
        raise
    account = next(
        x for x in _provider(state, provider)["accounts"] if x["id"] == ref["account_id"]
    )
    print(f"Added {account['label']}  {account['id'][:8]}")
    print(f"Next: pepo account select {provider} {account['id'][:8]}")
    return 0


def _add(a: argparse.Namespace) -> int:
    return _sign_in(a.provider, None, a.print)


def _signin(a: argparse.Namespace) -> int:
    return _sign_in(a.provider, resolve(call("accounts.list"), a.provider, a.account), a.print)


def _finish(a: argparse.Namespace) -> int:
    state = call("accounts.finish", {"provider": a.provider, "account_id": a.account})
    account = next(x for x in _provider(state, a.provider)["accounts"] if x["id"] == a.account)
    print(f"Added {account['label']}  {account['id'][:8]}")
    return 0


def held_lines(held: list[dict[str, Any]]) -> list[str]:
    lines = []
    for s in held:
        why = REASONS.get(s.get("reason") or "", "Busy" if s["busy"] else "Idle")
        lines.append(f"  {s['agent_session_id']}  {s['account_label'] or '?'}  {why}  {s['title']}")
    return lines


def _switch_report(res: dict[str, Any], provider: str) -> None:
    if res["restarted"]:
        n = len(res["restarted"])
        print(f"Restarting {n} session{'s' if n != 1 else ''} on {res['account_label']}")
    if res.get("moved_chats"):
        print(
            f"{res['moved_chats']} chat(s) go on with {res['account_label']} at their next message"
        )
    if res["held"]:
        n = len(res["held"])
        print(f"{n} session{'s are' if n != 1 else ' is'} still on another account:")
        print("\n".join(held_lines(res["held"])))
        if any(s["can_restart"] for s in res["held"]):
            print(f"Next: pepo account sessions {provider} --restart")


def _select(a: argparse.Namespace) -> int:
    account_id = resolve(call("accounts.list"), a.provider, a.account)
    running = "restart" if a.restart else "idle" if a.idle else "keep" if a.keep else "policy"
    res = call(
        "accounts.select", {"provider": a.provider, "account_id": account_id, "running": running}
    )
    if a.json:
        return _json(res)
    print(f"New {a.provider} agents use {res['account_label']}")
    _switch_report(res, a.provider)
    return 0


def _rename(a: argparse.Namespace) -> int:
    account_id = resolve(call("accounts.list"), a.provider, a.account)
    call("accounts.rename", {"provider": a.provider, "account_id": account_id, "name": a.name})
    print("Renamed." if a.name else "Name cleared.")
    return 0


def _rm(a: argparse.Namespace) -> int:
    account_id = resolve(call("accounts.list"), a.provider, a.account)
    if account_id is None:
        print("pepo: System default is your own sign-in; pepo does not remove it", file=sys.stderr)
        return 2
    call("accounts.remove", {"provider": a.provider, "account_id": account_id})
    print("Removed the account and its folder.")
    return 0


def _sessions(a: argparse.Namespace) -> int:
    if a.restart is not None:
        res = call(
            "accounts.restart-sessions",
            {"provider": a.provider, "agent_session_ids": a.restart or None},
        )
        if a.json:
            return _json(res)
        _switch_report(res, a.provider)
        if not res["restarted"] and not res["held"]:
            print("Every session is on the selected account.")
        return 0
    res = call("accounts.sessions", {"provider": a.provider})
    if a.json:
        return _json(res)
    if not res["sessions"]:
        print("Every session is on the selected account.")
        return 0
    print("\n".join(held_lines(res["sessions"])))
    return 0


def register(subparsers: Any) -> None:
    # one command with a second name: `pepo --help` lists it once
    p = subparsers.add_parser(
        "account", aliases=["accounts"], help="AI provider accounts: add, select, remove"
    )
    p.set_defaults(func=_list, json=False)
    sub = p.add_subparsers(dest="account_cmd", metavar="<command>")
    c = sub.add_parser("list", help="accounts and the one new agents use")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_list)
    c = sub.add_parser("add", help="add an account by signing in with the agent's own login")
    c.add_argument("provider", choices=PROVIDERS)
    c.add_argument("--print", action="store_true", help="print the command instead of running it")
    c.set_defaults(func=_add)
    c = sub.add_parser("finish", help="finish a sign-in started with --print")
    c.add_argument("provider", choices=PROVIDERS)
    c.add_argument("account", help="the account id `add --print` gave")
    c.set_defaults(func=_finish)
    c = sub.add_parser("select", help="select the account new agents use")
    c.add_argument("provider", choices=PROVIDERS)
    c.add_argument("account", help="an account, or `default` for your own sign-in")
    g = c.add_mutually_exclusive_group()
    g.add_argument("--restart", action="store_true", help="restart every running agent on it")
    g.add_argument("--idle", action="store_true", help="restart idle agents only")
    g.add_argument("--keep", action="store_true", help="leave running agents where they are")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_select)
    c = sub.add_parser("rename", help="give an account a name of your own")
    c.add_argument("provider", choices=PROVIDERS)
    c.add_argument("account")
    c.add_argument("name", nargs="?", help="leave out to go back to the email")
    c.set_defaults(func=_rename)
    c = sub.add_parser("signin", help="sign in to a saved account again")
    c.add_argument("provider", choices=PROVIDERS)
    c.add_argument("account")
    c.add_argument("--print", action="store_true")
    c.set_defaults(func=_signin)
    c = sub.add_parser("rm", aliases=["remove"], help="remove an account and its folder")
    c.add_argument("provider", choices=PROVIDERS)
    c.add_argument("account")
    c.set_defaults(func=_rm)
    c = sub.add_parser("auto", help="switch accounts automatically at a limit: status, on, off")
    c.add_argument("action", nargs="?", default="status", choices=["status", "on", "off"])
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_auto)
    c = sub.add_parser("order", help="the order automatic switching tries accounts in")
    c.add_argument("provider", choices=SWITCHED)
    c.add_argument("accounts", nargs="+", metavar="account")
    c.set_defaults(func=_order)
    for name in ("pause", "unpause"):
        c = sub.add_parser(name, help=f"{name} an account for automatic switching")
        c.add_argument("provider", choices=SWITCHED)
        c.add_argument("account")
        c.set_defaults(func=_pause)
    c = sub.add_parser("sessions", help="running agents that are not on the selected account")
    c.add_argument("provider", choices=PROVIDERS)
    c.add_argument("--restart", nargs="*", metavar="AGENT_SESSION_ID",
                   help="restart them on the selected account (all, or the ones named)")  # fmt: skip
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_sessions)
