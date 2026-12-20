"""`pepo terminal ...`: daemon terminals (create, list, send, resize, close, snapshot, attach).

Module level imports stay light: every CLI group is imported when `pepo` starts.
"""

from __future__ import annotations

import argparse
from typing import Any


def _call(method: str, params: dict[str, Any]) -> Any:
    from pepo.cli._common import call

    return call(method, params)


def _out(res: Any) -> None:
    from pepo.cli._common import out

    out(res)


def _create(a: argparse.Namespace) -> int:
    from pepo.cli._common import drop_none

    env = dict(kv.split("=", 1) for kv in a.env or [])
    argv = [x for x in (a.argv or []) if x != "--"] or None
    params = drop_none(
        {
            "worktree_id": a.worktree,
            "cwd": a.cwd,
            "argv": argv,
            "title": a.title,
            "cols": a.cols,
            "rows": a.rows,
            "env": env or None,
        }
    )
    _out(_call("terminal.create", params))
    return 0


def _list(a: argparse.Namespace) -> int:
    params: dict[str, Any] = {"include_exited": a.all}
    if a.worktree:
        params["worktree_id"] = a.worktree
    res = _call("terminal.list", params)
    if a.json:
        _out(res)
        return 0
    for t in res["terminals"]:
        code = "" if t["exit_code"] is None else f" ({t['exit_code']})"
        print(
            f"{t['id']}  {t['status']}{code}  {t['cols']}x{t['rows']}  "
            f"clients={t['attached_clients']}  {t['title']}  {t['cwd']}"
        )
    return 0


def _send(a: argparse.Namespace) -> int:
    text = a.text + ("\r" if a.enter else "")
    _call("terminal.send", {"terminal_id": a.terminal_id, "text": text})
    return 0


def _resize(a: argparse.Namespace) -> int:
    _call("terminal.resize", {"terminal_id": a.terminal_id, "cols": a.cols, "rows": a.rows})
    return 0


def _close(a: argparse.Namespace) -> int:
    _call("terminal.close", {"terminal_id": a.terminal_id})
    return 0


def _snapshot(a: argparse.Namespace) -> int:
    res = _call("terminal.snapshot", {"terminal_id": a.terminal_id})
    if a.json:
        _out(res)
    elif a.ansi:
        import sys

        sys.stdout.write(res["ansi"] or "")
    else:
        lines = list(res["lines"])
        while lines and not lines[-1]:
            lines.pop()
        print("\n".join(lines))
    return 0


def _attach(a: argparse.Namespace) -> int:
    from pepo.cli.attach import run_attach

    return run_attach(a.terminal_id, readonly=a.readonly, redraw=a.redraw)


def register(subparsers: Any) -> None:
    p = subparsers.add_parser("terminal", help="daemon terminals")
    sub = p.add_subparsers(dest="terminal_cmd", metavar="<action>", required=True)

    c = sub.add_parser("create", help="start a terminal (default: $SHELL -l)")
    c.add_argument("--worktree", help="worktree id (cwd defaults to its path)")
    c.add_argument("--cwd")
    c.add_argument("--title")
    c.add_argument("--cols", type=int, default=120)
    c.add_argument("--rows", type=int, default=36)
    c.add_argument("--env", action="append", metavar="KEY=VALUE")
    c.add_argument("argv", nargs=argparse.REMAINDER, help="command (after --)")
    c.set_defaults(func=_create)

    c = sub.add_parser("list", help="list terminals")
    c.add_argument("--worktree")
    c.add_argument("--all", action="store_true", help="include exited terminals")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=_list)

    c = sub.add_parser("send", help="type text into a terminal")
    c.add_argument("terminal_id")
    c.add_argument("text")
    c.add_argument("--enter", action="store_true", help="press Enter after the text")
    c.set_defaults(func=_send)

    c = sub.add_parser("resize")
    c.add_argument("terminal_id")
    c.add_argument("cols", type=int)
    c.add_argument("rows", type=int)
    c.set_defaults(func=_resize)

    c = sub.add_parser("close", help="hang up a terminal (SIGHUP, then SIGKILL)")
    c.add_argument("terminal_id")
    c.set_defaults(func=_close)

    c = sub.add_parser("snapshot", help="print the terminal's screen")
    c.add_argument("terminal_id")
    g = c.add_mutually_exclusive_group()
    g.add_argument("--json", action="store_true")
    g.add_argument("--ansi", action="store_true", help="the attach redraw bytes")
    c.set_defaults(func=_snapshot)

    from pepo.cli.attach import add_arguments

    c = sub.add_parser("attach", help="same as `pepo attach`")
    add_arguments(c)
    c.set_defaults(func=_attach)
