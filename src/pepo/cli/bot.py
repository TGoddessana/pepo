"""`pepo bot ...` (orca: `orca bot ...`). Integrator skeleton so P2 lanes do not edit one file.

Each lane adds a module `pepo/cli/bot_<part>.py` with `register_bot(bot_subparsers)` that adds its
own subcommands under `pepo bot`:
  lane F: bot_core.py  -> create, list, get, update, pause, delete, chat (open/send), reply
  lane G: bot_item.py  -> item add|set|done|cancel|comment|link|list|show|answer
  lane H: bot_group.py -> group create|post|stop|members|list
Command and flag names follow orca's CLI so skill and preamble text written for orca keeps working
(docs/04 section 9). Those modules must not define `register` (that would add a top-level group).
"""

from __future__ import annotations

import argparse
import importlib
import pkgutil

import pepo.cli as cli_pkg


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("bot", help="bots: chats, items, groups")
    bsub = p.add_subparsers(dest="bot_command", metavar="<bot command>")
    p.set_defaults(func=lambda args: (p.print_help(), 0)[1])
    for mod in sorted(pkgutil.iter_modules(cli_pkg.__path__), key=lambda m: m.name):
        if not mod.name.startswith("bot_"):
            continue
        m = importlib.import_module(f"pepo.cli.{mod.name}")
        reg = getattr(m, "register_bot", None)
        if reg:
            reg(bsub)
