"""`pepo worktree create|list|rm`.

Flags follow orca's CLI so orca skill text keeps working (tmp/orca/src/cli/specs/worktree-create.ts:9,
tmp/orca/src/cli/specs/core.ts:48-52 and 84-108):

    pepo worktree create --name <name> [--project <p>|--repo <p>] [--branch <b>]
                         [--base-branch <ref>] [--comment <text>] [--setup run|skip|inherit]
    pepo worktree list [--project <p>|--repo <p>]
    pepo worktree rm --worktree <selector> [--force] [--delete-branch]

Short forms are accepted too: `pepo worktree create <project> <name>`, `--base`, `--no-setup`,
`pepo worktree rm <selector>`. Without a project, the project containing the current directory is
used (orca infers the repo the same way). Selectors: an id, `id:<id>`, `name:<n>`, `branch:<b>`,
`path:<p>`, or a bare name / branch / path.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any

from pepo.cli._common import call, out
from pepo.cli.project import resolve_project


def _die(msg: str) -> SystemExit:
    print(f"pepo: {msg}", file=sys.stderr)
    return SystemExit(2)


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def project_for_cwd(cwd: str | None = None) -> dict[str, Any]:
    here = os.path.realpath(cwd or os.getcwd())
    wts = call("worktree.list")["worktrees"]
    best = max(
        (w for w in wts if _inside(here, w["path"])), key=lambda w: len(w["path"]), default=None
    )
    if best is None:
        raise _die("not inside a pepo project; pass --project")
    return {"id": best["project_id"]}


def resolve_worktree(selector: str, project_id: str | None = None) -> dict[str, Any]:
    kind, _, value = selector.partition(":")
    if kind not in ("id", "name", "branch", "path") or not value:
        kind, value = "", selector
    if kind == "id" or (not kind and value.startswith("wt_")):
        return {"id": value}
    params = {"project_id": project_id} if project_id else {}
    wts = call("worktree.list", params)["worktrees"]
    path = os.path.realpath(os.path.expanduser(value))
    keys = [kind] if kind else ["name", "branch", "path"]
    for key in keys:
        hits = [w for w in wts if (w["path"] == path if key == "path" else w[key] == value)]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            ids = ", ".join(w["id"] for w in hits)
            raise _die(f"{selector!r} matches several worktrees ({ids}); use an id")
    raise _die(f"no worktree matches {selector!r}")


def _plain_wt(w: dict[str, Any]) -> str:
    tag = " [main]" if w.get("is_main") else ""
    return f"{w['id']}  {w['name']}{tag}  {w['branch']}  {w['path']}"


def _create(args: argparse.Namespace) -> int:
    pos = list(args.args or [])
    name = args.name
    project_ref = args.project or args.repo
    if len(pos) > 2:
        raise _die("too many arguments: expected [<project>] <name>")
    if len(pos) == 2:
        if project_ref or name:
            raise _die("give the project and name either as arguments or as flags")
        project_ref, name = pos
    elif len(pos) == 1:
        if name:
            project_ref = project_ref or pos[0]
        else:
            name = pos[0]
    if not name:
        raise _die("a worktree name is required (--name)")
    project = resolve_project(project_ref) if project_ref else project_for_cwd()
    params: dict[str, Any] = {"project_id": project["id"], "name": name}
    if args.no_setup or args.setup == "skip":
        params["run_setup"] = False
    elif args.setup == "run":
        params["run_setup"] = True
    # else the project's "When to run" decides (v2.9)
    for key, val in (("branch", args.branch), ("base", args.base), ("comment", args.comment)):
        if val:
            params[key] = val
    res = call("worktree.create", params)
    if args.plain:
        print(_plain_wt(res))
        setup = res.get("setup") or {}
        if setup.get("status") == "running":
            print(f"setup running, log: {setup.get('log_path')}")
    else:
        out(res)
    return 0


def _list(args: argparse.Namespace) -> int:
    ref = args.project or args.repo
    params = {"project_id": resolve_project(ref)["id"]} if ref else {}
    res = call("worktree.list", params)
    if args.limit is not None:
        res["worktrees"] = res["worktrees"][: args.limit]
    if args.plain:
        for w in res["worktrees"]:
            print(_plain_wt(w))
    else:
        out(res)
    return 0


def _remove(args: argparse.Namespace) -> int:
    selector = args.worktree or args.selector
    if not selector:
        raise _die("name the worktree to remove (--worktree <selector>)")
    if selector in ("current", "active"):
        # orca refuses these too (tmp/orca/src/cli/specs/core.ts:99): removal needs an exact target
        raise _die("name the worktree explicitly; 'current' and 'active' are refused")
    wt = resolve_worktree(selector)
    res = call(
        "worktree.remove",
        {"worktree_id": wt["id"], "force": args.force, "delete_branch": args.delete_branch},
    )
    if args.plain:
        print(f"removed {wt.get('name', wt['id'])}")
        if res.get("branch_deleted") is False:
            print(f"branch kept: {res.get('branch_note')}")
    else:
        out(res)
    return 0


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--json", action="store_true", help="JSON output (the default)")
    p.add_argument("--plain", action="store_true", help="short human-readable output")


def register(sub: argparse._SubParsersAction) -> None:
    grp = sub.add_parser("worktree", help="git worktrees of a project")
    wsub = grp.add_subparsers(dest="worktree_cmd", metavar="<subcommand>")
    grp.set_defaults(func=lambda a: (grp.print_help(), 0)[1])

    p = wsub.add_parser("create", help="create a worktree on a new branch")
    p.add_argument("args", nargs="*", metavar="[project] name")
    p.add_argument("--name", help="worktree name (also the default branch name)")
    p.add_argument("--project", help="project id, name or path (default: current directory)")
    p.add_argument("--repo", help="same as --project (orca spelling)")
    p.add_argument("--branch", help="branch name (default: the name)")
    p.add_argument(
        "--base-branch",
        "--base",
        dest="base",
        help="start point (default: the project default base)",
    )
    p.add_argument("--comment", help="a note shown with the worktree")
    p.add_argument("--setup", choices=["run", "skip", "inherit"], default="inherit")
    p.add_argument("--no-setup", action="store_true", help="do not run the setup hook")
    _common(p)
    p.set_defaults(func=_create)

    p = wsub.add_parser("list", aliases=["ls"], help="list worktrees")
    p.add_argument("--project", help="only this project")
    p.add_argument("--repo", help="same as --project (orca spelling)")
    p.add_argument("--limit", type=int)
    _common(p)
    p.set_defaults(func=_list)

    p = wsub.add_parser("rm", aliases=["remove", "delete"], help="remove a worktree")
    p.add_argument("selector", nargs="?", help="id, name, branch or path")
    p.add_argument("--worktree", help="same as the positional selector")
    p.add_argument("--force", action="store_true", help="remove even if dirty or busy")
    p.add_argument("--delete-branch", action="store_true", help="also delete a merged branch")
    _common(p)
    p.set_defaults(func=_remove)
