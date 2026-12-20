"""`pepo skills list|get|show|install` (orca: tmp/orca/src/cli/specs/skills.ts:46-108).

These read the bundled skills locally, without the daemon, as orca's do:

  pepo skills list [--json]
  pepo skills get <name> [--full | --reference <file> | --references] [--json]   (alias: show)
  pepo skills install [<name>...] [--skill <name>]... [--all] [--agent claude|codex|all[,...]]
                      [--json]

install copies a skill's stub to PEPO_SKILLS_HOME/<name> and links it into each agent's skills
folder under PEPO_AGENT_HOME (see pepo.skills.library).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from pepo.contracts.rpc import ErrorCode, RpcError


def _paths() -> Any:
    from pepo.contracts.paths import PepoPaths

    return PepoPaths.from_env()


def _fail(e: RpcError) -> int:
    print(f"pepo: {e.message}", file=sys.stderr)
    return 2


def _list(a: argparse.Namespace) -> int:
    from pepo.skills import library

    skills = library.list_skills(_paths())
    if a.json:
        print(json.dumps({"skills": [s.model_dump(mode="json") for s in skills]}, indent=2))
        return 0
    for s in skills:
        on = [k for k, v in s.installed.items() if v]
        tag = f"  (installed: {', '.join(on)})" if on else ""
        print(f"{s.name}{tag}")
        print(f"  {s.description}")
    return 0


def _get(a: argparse.Namespace) -> int:
    from pepo.skills import library

    try:
        if a.references:
            refs = library.references(a.name)
            if a.json:
                print(json.dumps({"name": a.name, "references": refs}, indent=2))
            else:
                print("\n".join(refs) if refs else "No references.")
            return 0
        body = library.guide(a.name, reference=a.reference, full=a.full)
    except RpcError as e:
        return _fail(e)
    if a.json:
        print(json.dumps({"name": a.name, "body": body}, ensure_ascii=False))
    else:
        sys.stdout.write(body if body.endswith("\n") else body + "\n")
    return 0


def _install(a: argparse.Namespace) -> int:
    from pepo.skills import library

    names = list(a.names or []) + list(a.skill or [])
    if a.all:
        names = []
    caller = os.environ.get("PEPO_CALLER", "")
    if a.replace and caller and caller != "owner":
        # moving someone's own skill folder aside is the person's call (docs/08 s4, like the
        # person-only skills.install RPC); an agent asks them instead
        return _fail(
            RpcError(
                ErrorCode.REFUSED,
                "--replace moves the user's own skill folder aside; ask the user to press"
                ' "Replace with pepo\'s" in Settings > Orchestration.',
            )
        )
    try:
        done = library.install(_paths(), names or None, a.agent or ["claude"], replace=a.replace)
    except RpcError as e:
        return _fail(e)
    if a.json:
        print(json.dumps({"installed": done}, indent=2))
    else:
        for p in done:
            print(p)
    return 0


def register(subparsers: Any) -> None:
    p = subparsers.add_parser("skills", help="agent skills bundled with pepo")
    sub = p.add_subparsers(dest="skills_cmd", metavar="<command>", required=True)

    c = sub.add_parser("list", help="list bundled skills")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_list)

    for name in ("get", "show"):
        c = sub.add_parser(name, help="print a skill's guide as Markdown")
        c.add_argument("name")
        c.add_argument("--full", action="store_true", help="the guide with every reference")
        c.add_argument("--reference", help="one reference, e.g. references/coordinator-loop.md")
        c.add_argument("--references", action="store_true", help="list the references")
        c.add_argument("--json", action="store_true")
        c.set_defaults(func=_get)

    c = sub.add_parser("install", help="install skills for your agents")
    c.add_argument("names", nargs="*", help="skill names (default: all)")
    c.add_argument("--skill", action="append", help="a skill name (repeatable)")
    c.add_argument("--all", action="store_true", help="every bundled skill")
    c.add_argument(
        "--agent", action="append", help="claude | codex | all (comma-separated or repeated)"
    )
    c.add_argument(
        "--replace",
        action="store_true",
        help="move a same-named folder pepo did not make to ~/.agents/.pepo-skill-backups first",
    )
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_install)
