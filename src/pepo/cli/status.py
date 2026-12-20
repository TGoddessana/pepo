"""`pepo status`: daemon summary plus the Needs you list (starts nothing).

`pepo status --needs-count` prints only the Needs you count, for a tmux status-right that runs it
every few seconds: stdlib only, one socket round trip, prints nothing when the daemon is down.
`pepo.cli.main` routes it here before building the parser (which imports every CLI group).
"""

from __future__ import annotations

import argparse
import json

NEEDS_COUNT_TIMEOUT_S = 0.5


def needs_count() -> int | None:
    """The daemon's Needs you count, or None when it is not reachable. Read only."""
    import os
    import socket

    path = os.environ.get("PEPO_SOCKET")
    if not path:  # mirrors pepo.contracts.paths.PepoPaths.socket without importing pydantic
        home = os.environ.get("PEPO_HOME") or os.path.join(os.path.expanduser("~"), ".pepo")
        path = os.path.join(os.path.expanduser(home), "run", "pepo.sock")
    req = {"jsonrpc": "2.0", "id": 1, "method": "system.status", "params": {}}
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(NEEDS_COUNT_TIMEOUT_S)
    try:
        s.connect(path)
        s.sendall(json.dumps(req).encode() + b"\n")
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                return None
            buf += chunk
        return int(json.loads(buf.partition(b"\n")[0])["result"]["needs_you"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    finally:
        s.close()


def print_needs_count() -> int:
    n = needs_count()
    print("" if n is None else n)
    return 0


def _status(args: argparse.Namespace) -> int:
    if args.needs_count:
        return print_needs_count()
    from pepo.cli._common import call

    st = call("system.status", {})
    try:
        needs = call("needs_you.list", {}).get("entries", [])
    except SystemExit:
        needs = []
    if args.json:
        print(json.dumps({"status": st, "needs_you": needs}, indent=2, ensure_ascii=False))
        return 0
    print(
        f"projects {st['projects']}  terminals {st['terminals_running']}  "
        f"agents working {st['agents_working']}  needs you {st['needs_you']}"
    )
    for e in needs:
        detail = f"  {e['detail']}" if e.get("detail") else ""
        print(f"  ! {e['title']}{detail}")
    return 0


def register(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    p = sub.add_parser("status", help="what is running and what needs you")
    p.add_argument("--json", action="store_true")
    p.add_argument(
        "--needs-count",
        action="store_true",
        help="print only the Needs you count (empty when the daemon is down); for tmux status-right",
    )
    p.set_defaults(func=_status)
