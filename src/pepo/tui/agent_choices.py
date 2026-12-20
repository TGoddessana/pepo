"""Which agents the pickers offer and which one is picked (docs/08 section 4 "Default agent").

New workspace and New bot call load() when they open: agent.detect says what is on the PATH,
settings.get says the default. Auto is the first agent found, Blank Terminal means a plain shell
(only where a shell is an answer: New workspace). PEPO_DEFAULT_AGENT still wins over the setting."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any

from pepo.agents.catalog import CATALOG
from pepo.agents.detect import CHAT_AGENTS

log = logging.getLogger("pepo.tui")

# The list a picker shows when agent.detect cannot answer: the two agents pepo always has rows
# for. With an answer, the picker lists whatever of the whole catalog is on this computer.
CATALOG_AGENTS = [(a, CATALOG[a].name) for a in ("claude", "codex")]


@dataclass
class AgentChoices:
    agents: list[tuple[str, str]] = field(default_factory=lambda: list(CATALOG_AGENTS))
    default: str | None = None  # an id of `agents`, or "blank"
    surface: str = "terminal"  # "chat" opens agents that can chat as chats

    def pick(self, *, blank_ok: bool) -> str | None:
        """The agent the picker starts on: the default, else Auto (the first of `agents`)."""
        ids = [a for a, _ in self.agents]
        if self.default == "blank":
            return "blank" if blank_ok else (ids[0] if ids else None)
        return self.default if self.default in ids else (ids[0] if ids else None)

    def chat_ok(self, agent: str) -> bool:
        return self.surface == "chat" and agent in CHAT_AGENTS


async def load(client: Any) -> AgentChoices:
    """Best effort: a daemon or a test client that cannot answer leaves the built-in list."""
    out = AgentChoices()
    try:
        settings = await client.call("settings.get", {})
        out.surface = settings.get("agent_default_surface") or "terminal"
        out.default = os.environ.get("PEPO_DEFAULT_AGENT") or settings.get("default_agent")
    except Exception as e:
        log.info("settings.get for the agent pickers failed: %s", e)
        settings = {}
    try:
        found = (await client.call("agent.detect", {})).get("agents", [])
    except Exception as e:
        log.info("agent.detect for the agent pickers failed: %s", e)
        return out
    on = [(a["id"], a["name"]) for a in found if a.get("path") and not a.get("disabled")]
    if on:
        out.agents = on
    elif found:  # nothing found: still list what is on, so a start can say what is missing
        out.agents = [(a["id"], a["name"]) for a in found if not a.get("disabled")] or out.agents
    return out
