"""Use a workspace's tools from the command line, through the same RPC methods as the TUI.

Reads run for anyone who may call the daemon. Changes that only move things forward (stage,
commit, pull, push, sync, link an issue, move a card, run the cleanup rules) run too. What
destroys or overrides (discard, force push, abort, merge, forced removal, archive) answers
"Confirm this action in pepo": the daemon only takes those from a person in the app
(docs/07 section 4, docs/09).
"""

import json

from ._common import call, out

SOURCE = [
    "status",
    "diff",
    "notes",
    "remotes",
    "note_add",
    "note_edit",
    "note_delete",
    "send",
    "stage",
    "unstage",
    "resolve",
    "commit",
    "generate",
    "fetch",
    "pull",
    "fast_forward",
    "sync",
    "push",
    "force_push",
    "rebase_base",
    "refresh_base",
    "publish",
    "op_continue",
    "op_abort",
    "rename_branch",
    "discard",
]
REVIEW = [
    "view",
    "summary",
    "checks",
    "threads",
    "diff",
    "files",
    "viewed",
    "labels",
    "label",
    "assignees",
    "assign",
    "react",
    "resolve",
    "unresolve",
    "issue",
    "link_issue",
    "push_target",
    "generate",
    "create",
    "comment",
    "logs",
    "rerun",
    "failed",
    "merge",
    "squash",
    "rebase",
]
LOCAL = ["ports", "tree", "search", "trashed", "trash", "restore"]
BOARD = [
    "list",
    "scan",
    "columns",
    "column_add",
    "column_rename",
    "column_remove",
    "column_move",
    "move",
    "pin",
    "raise",
    "link",
    "sync",
    "dismiss",
    "undismiss",
    "archived",
    "archive",
    "unarchive",
    "remove",
    "run",
    "report",
    "preview",
]


def run(args):
    if args.domain == "assist":
        params = {"action": args.action}
        if args.agent:
            params["agent"] = args.agent
        if args.refresh:
            params["refresh"] = True
        out(call("workspace.assist", params))
        return
    p = {"action": args.action}
    if args.domain != "board":
        p.update(worktree_id=args.worktree_id, data=args.data)
    else:
        # --data carries the board fields: ids, lane, label, issue, filters, confirmed ...
        p.update(args.data)
        if args.worktree_id:
            p["worktree_id"] = args.worktree_id
    out(call("workspace." + args.domain, p))


def register(subparsers):
    p = subparsers.add_parser(
        "workspace",
        help="Source control, pull request, ports, files, board and cleanup of a workspace",
    )
    sub = p.add_subparsers(dest="domain", required=True)
    for domain, actions in {
        "source": SOURCE,
        "review": REVIEW,
        "local": LOCAL,
        "board": BOARD,
    }.items():
        child = sub.add_parser(domain)
        child.add_argument("action", choices=actions)
        if domain != "board":
            child.add_argument("worktree_id")
        else:
            child.add_argument("worktree_id", nargs="?")
        child.add_argument(
            "--data", type=json.loads, default={}, help="the action's fields as a JSON object"
        )
        child.set_defaults(func=run)
    assist = sub.add_parser("assist", help="generation agents and the models each one offers")
    assist.add_argument("action", choices=["agents", "models"])
    assist.add_argument("agent", nargs="?")
    assist.add_argument("--refresh", action="store_true", help="ask the agent again now")
    assist.set_defaults(func=run)
