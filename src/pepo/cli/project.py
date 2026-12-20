"""`pepo project add|list|remove`.

orca has `orca repo add --path <path>` and `orca project list` (tmp/orca/src/cli/specs/repo.ts:14,
tmp/orca/src/cli/specs/project.ts:8); pepo has one notion, the project, and takes both spellings
of the path (positional or --path).
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any

from pepo.cli._common import call, out


def resolve_project(ref: str) -> dict[str, Any]:
    """A project by id, name or path (a path inside the checkout works too)."""
    projects = call("project.list")["projects"]
    for key in ("id", "name"):
        for p in projects:
            if p[key] == ref:
                return p
    path = os.path.realpath(os.path.expanduser(ref))
    for p in projects:
        if path == p["path"] or path.startswith(p["path"].rstrip("/") + "/"):
            return p
    print(f"pepo: no project matches {ref!r}", file=sys.stderr)
    raise SystemExit(2)


def _plain_project(p: dict[str, Any]) -> str:
    base = p.get("default_base") or "-"
    return f"{p['id']}  {p['name']}  {p['path']}  (base {base})"


def _add(args: argparse.Namespace) -> int:
    path = args.path_opt or args.path or "."
    params: dict[str, Any] = {"path": os.path.abspath(os.path.expanduser(path))}
    if args.name:
        params["name"] = args.name
    res = call("project.add", params)
    if args.plain:
        print(_plain_project(res))
    else:
        out(res)
    return 0


def _list(args: argparse.Namespace) -> int:
    res = call("project.list")
    if args.plain:
        for p in res["projects"]:
            print(_plain_project(p))
    else:
        out(res)
    return 0


def _remove(args: argparse.Namespace) -> int:
    ref = args.project_opt or args.project
    if not ref:
        print("pepo: name the project to remove", file=sys.stderr)
        return 2
    p = resolve_project(ref)
    res = call("project.remove", {"project_id": p["id"]})
    if args.plain:
        print(f"removed {p['name']} (files on disk are kept)")
    else:
        out(res)
    return 0


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--json", action="store_true", help="JSON output (the default)")
    p.add_argument("--plain", action="store_true", help="short human-readable output")


def register(sub: argparse._SubParsersAction) -> None:
    grp = sub.add_parser("project", help="projects (git repositories pepo manages)")
    psub = grp.add_subparsers(dest="project_cmd", metavar="<subcommand>")
    grp.set_defaults(func=lambda a: (grp.print_help(), 0)[1])

    p = psub.add_parser("add", help="add a git repository as a project")
    p.add_argument("path", nargs="?", help="repository path (default: current directory)")
    p.add_argument("--path", dest="path_opt", help="same as the positional path")
    p.add_argument("--name", help="display name (default: folder name)")
    _common(p)
    p.set_defaults(func=_add)

    p = psub.add_parser("list", help="list projects")
    _common(p)
    p.set_defaults(func=_list)

    p = psub.add_parser("remove", aliases=["rm"], help="forget a project (files are kept)")
    p.add_argument("project", nargs="?", help="project id, name or path")
    p.add_argument("--project", dest="project_opt", help="same as the positional project")
    _common(p)
    p.set_defaults(func=_remove)
