"""`pepo` entry point. Command groups are discovered: every module in pepo.cli (not starting with
'_' and not 'main') that defines `register(subparsers)` adds its own group, so lanes never edit
this file. Each registered parser sets `func=<callable(args) -> int | None>`.

Group names follow orca's CLI (worktree, terminal, agent, orchestration, bot, skills ...) so that
skill text written for orca keeps working (docs/04 section 9).
"""

from __future__ import annotations

import argparse
import importlib
import json
import pkgutil
import sys

import pepo.cli as cli_pkg


def _cmd_rpc(args: argparse.Namespace) -> int:
    from pepo.cli._common import call, out

    out(call(args.method, json.loads(args.params) if args.params else {}))
    return 0


def version_line() -> str:
    import pepo
    from pepo.contracts import CONTRACT_VERSION

    return f"pepo {pepo.__version__} (contracts {CONTRACT_VERSION})"


def _cmd_version(args: argparse.Namespace) -> int:
    print(version_line())
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pepo", description="Terminal-first agent orchestrator")
    parser.add_argument("-V", "--version", action="store_true", help="print version and exit")
    sub = parser.add_subparsers(dest="command", metavar="<command>")
    p = sub.add_parser("rpc", help="call a daemon method directly (debugging)")
    p.add_argument("method")
    p.add_argument("params", nargs="?", help="JSON object")
    p.set_defaults(func=_cmd_rpc)
    p = sub.add_parser("version", help="print version")
    p.set_defaults(func=_cmd_version)
    for mod in pkgutil.iter_modules(cli_pkg.__path__):
        if mod.name.startswith("_") or mod.name == "main":
            continue
        m = importlib.import_module(f"pepo.cli.{mod.name}")
        reg = getattr(m, "register", None)
        if reg:
            reg(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    given = sys.argv[1:] if argv is None else argv
    if given == ["status", "--needs-count"]:
        # tmux status-right runs this every few seconds: skip build_parser (imports every group)
        from pepo.cli.status import print_needs_count

        return print_needs_count()
    if given in (["--version"], ["-V"]):
        # what install scripts and bug reports ask for: no parser, no command groups
        print(version_line())
        return 0
    parser = build_parser()
    args = parser.parse_args(argv)
    func = getattr(args, "func", None)
    if getattr(args, "version", False):
        print(version_line())
        return 0
    if func is None:
        # bare `pepo`: open the TUI when lane D has provided it
        try:
            from pepo.tui.app import run as run_tui
        except ImportError:
            parser.print_help()
            return 0
        return run_tui() or 0
    return func(args) or 0


if __name__ == "__main__":
    sys.exit(main())
