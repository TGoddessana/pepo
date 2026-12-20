"""Daemon entry for the bots domain. Integrator skeleton: three P2 lanes share this package, so
each keeps its handlers and setup in its own module and this file only chains them.

  lane F: pepo.bots.core_rpc    (bot.create/list/get/update/pause/delete, bot.chat.*, bot.reply;
                                 registers service "bots" = runtime.BotService)
  lane G: pepo.bots.items_rpc   (bot.item.*; Needs you source "items")
  lane H: pepo.bots.groups_rpc  (bot.group.*)
  v2.3 lane N: access_rpc (service "access", bot.access.*), suggestions_rpc (bot.suggest,
                 bot.suggestion.*), look_around_rpc, tidy_up_rpc, templates.rpc

Order matters: core first, so items and groups find service "bots" in their setup().
A missing part (lane not merged yet) is skipped; an ImportError inside a part propagates.
"""

from __future__ import annotations

import importlib
from types import ModuleType

from pepo.contracts.runtime import DaemonContext

PARTS = [
    "activity_rpc",  # v2.6: service "bot_activity" first, so every part can record
    "core_rpc",
    "items_rpc",
    "groups_rpc",
    # v2.3 lane N: people (access), suggestions, look around (owns the tick), tidy up, templates
    "access_rpc",
    "suggestions_rpc",
    "look_around_rpc",
    "tidy_up_rpc",
    "templates.rpc",
    "overview_rpc",  # v2.6: bot.overview, after everything it reads
]


def _parts() -> list[ModuleType]:
    out = []
    for name in PARTS:
        modname = f"pepo.bots.{name}"
        try:
            out.append(importlib.import_module(modname))
        except ModuleNotFoundError as e:
            if e.name != modname:
                raise
    return out


# Import the parts now, not in setup(): the daemon picks the handlers it serves right after
# importing this module and before any setup() runs.
_PARTS = _parts()


async def setup(daemon: DaemonContext) -> None:
    for m in _parts():
        fn = getattr(m, "setup", None)
        if fn:
            await fn(daemon)


async def shutdown(daemon: DaemonContext) -> None:
    for m in reversed(_parts()):
        fn = getattr(m, "shutdown", None)
        if fn:
            await fn(daemon)
