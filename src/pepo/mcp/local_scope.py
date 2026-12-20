"""Claude's local-scope MCP servers: the ones `claude mcp add` (without --scope) keeps for one
folder, inside Claude's own state file at projects["<folder>"].mcpServers.

orca lists them with the folder they are limited to (DiscoveredMcpServer.projectNames, "Empty for
a user-level server; for a local-scope one, the repos or folders it's limited to":
tmp/orca/src/shared/mcp-servers/mcp-servers.ts:163-166; read in main/mcp-servers/agent-configs/
agent-mcp-config-read.ts). pepo reads the same place and never writes a local-scope server:
Move takes one out of Claude's file through the same locked, exact-entry removal as a
user-level server (pepo.mcp.files), only for the folder it was read from.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pepo.accounts import jsonfile

MAX_PROJECTS = 2000


def read(state_file: Path) -> dict[str, dict[str, Any]]:
    """folder -> its mcpServers entries. Empty when the file is not there or not readable."""
    data = jsonfile.read_object(state_file)
    if not isinstance(data, dict):
        return {}
    projects = data.get("projects")
    if not isinstance(projects, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for folder, entry in list(projects.items())[:MAX_PROJECTS]:
        servers = entry.get("mcpServers") if isinstance(entry, dict) else None
        if isinstance(folder, str) and isinstance(servers, dict) and servers:
            out[folder] = {k: v for k, v in servers.items() if isinstance(v, dict)}
    return out


def remove(state_file: Path, folder: str, name: str, expected: Any) -> bool:
    """Take one local-scope entry out of Claude's state file, only if it still is exactly what
    was read. Through the same writer as every other change to an agent's JSON file
    (jsonfile.update_object: Claude's own lock, an atomic write, the file's mode kept); every
    other key is untouched."""
    done = {"ok": False}

    def change(data: dict[str, Any]) -> dict[str, Any] | None:
        try:
            servers = data["projects"][folder]["mcpServers"]
        except (KeyError, TypeError):
            return None
        if not isinstance(servers, dict) or servers.get(name) != expected:
            return None
        del servers[name]
        done["ok"] = True
        return data

    jsonfile.update_object(state_file, change, claude_lock=True, backup=True)
    return done["ok"]
