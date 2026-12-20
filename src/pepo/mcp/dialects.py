"""Where each agent keeps its MCP servers and how it spells one.

Locations are orca's (stablyai/orca @ 19f0a42, tmp/orca/src/main/mcp-servers/agent-configs/
agent-mcp-config-locations.ts:82-155, 220-262); the spellings are orca's dialects
(tmp/orca/src/shared/mcp/agent-mcp-config-entry.ts:10-20, 106-262):

- mcp-json     `mcpServers`: {command, args, env} or {type: "http", url, headers}
               (Claude Code, Cursor, Copilot, Droid, Amp, Antigravity, Pi)
- gemini       like mcp-json, but streamable HTTP is `httpUrl` (a bare `url` is SSE there)
- opencode     `mcp`: {type: "local", command: [program, ...args], environment} or
               {type: "remote", url, headers}; 2.x keeps them under `mcp.servers`
- codex-toml   `[mcp_servers.<name>]` command / args / env, or url / http_headers
- grok-toml    `[mcp_servers.<name>]` command / args / env, or url / headers

A server is read back only when pepo could write it again without losing anything: an entry
with a key pepo would drop (tool filters, OAuth client, working folder), an SSE address, or a
value the agent fills in itself (`${VAR}`, `{env:VAR}`) is listed, and marked as not importable.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pepo.accounts import homes
from pepo.contracts.paths import PepoPaths

# orca BOT_TOOL_NAME_PATTERN: what every agent accepts as a server name
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


@dataclass
class Server:
    """A server as pepo holds it."""

    name: str
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def transport(self) -> str:
        return "http" if self.url else "command"

    @property
    def detail(self) -> str:
        if self.url:
            return self.url
        return " ".join([self.command or "", *self.args]).strip()

    def merge_key(self) -> str:
        """One server across agents: the same name and the whole definition
        (agent-mcp-config-entry.ts agentMcpServerMergeKey)."""
        if self.url:
            return json.dumps([self.name, "url", self.url, sorted(self.headers.items())])
        return json.dumps([self.name, "command", self.command, self.args, sorted(self.env.items())])


@dataclass(frozen=True)
class AgentSpec:
    id: str
    name: str
    format: str  # json | toml
    dialect: str
    key: tuple[str, ...]  # where the servers sit in the parsed file
    user_file: Callable[[PepoPaths], Path]
    project_file: str | None = None  # relative to the project folder
    # folders or files that show the agent is used on this computer
    signs: Callable[[PepoPaths], list[Path]] | None = None
    claude_lock: bool = False


def _env_dir(name: str, default: Path) -> Path:
    own = (homes.agent_env().get(name) or "").strip()
    return Path(own).expanduser() if own else default


def _home(paths: PepoPaths) -> Path:
    return paths.agent_home


AGENTS: dict[str, AgentSpec] = {
    spec.id: spec
    for spec in (
        AgentSpec(
            "claude",
            "Claude",
            "json",
            "mcp-json",
            ("mcpServers",),
            lambda p: homes.claude_state_file(p),
            ".mcp.json",
            lambda p: [homes.claude_home(p), homes.claude_state_file(p)],
            claude_lock=True,
        ),
        AgentSpec(
            "codex",
            "Codex",
            "toml",
            "codex-toml",
            ("mcp_servers",),
            lambda p: homes.codex_home(p) / "config.toml",
            ".codex/config.toml",
            lambda p: [homes.codex_home(p)],
        ),
        AgentSpec(
            "opencode",
            "OpenCode",
            "json",
            "opencode",
            ("mcp",),
            lambda p: (
                _env_dir("OPENCODE_CONFIG_DIR", homes.xdg_config_home(p) / "opencode")
                / "opencode.json"
            ),
            "opencode.json",
        ),
        AgentSpec(
            "gemini",
            "Gemini",
            "json",
            "gemini",
            ("mcpServers",),
            lambda p: _home(p) / ".gemini" / "settings.json",
            ".gemini/settings.json",
        ),
        AgentSpec(
            "copilot",
            "GitHub Copilot",
            "json",
            "copilot",
            ("mcpServers",),
            lambda p: _env_dir("COPILOT_HOME", _home(p) / ".copilot") / "mcp-config.json",
        ),
        AgentSpec(
            "pi",
            "Pi",
            "json",
            "mcp-json",
            ("mcpServers",),
            lambda p: _env_dir("PI_CODING_AGENT_DIR", _home(p) / ".pi" / "agent") / "mcp.json",
            ".pi/mcp.json",
        ),
        AgentSpec(
            "grok",
            "Grok",
            "toml",
            "grok-toml",
            ("mcp_servers",),
            lambda p: _env_dir("GROK_HOME", _home(p) / ".grok") / "config.toml",
            ".grok/config.toml",
        ),
        AgentSpec(
            "cursor",
            "Cursor",
            "json",
            "mcp-json",
            ("mcpServers",),
            lambda p: _env_dir("CURSOR_CONFIG_DIR", _home(p) / ".cursor") / "mcp.json",
            ".cursor/mcp.json",
        ),
        AgentSpec(
            "droid",
            "Droid",
            "json",
            "droid",
            ("mcpServers",),
            lambda p: _env_dir("FACTORY_HOME_OVERRIDE", _home(p)) / ".factory" / "mcp.json",
            ".factory/mcp.json",
        ),
        AgentSpec(
            "amp",
            "Amp",
            "json",
            "mcp-json",
            ("amp.mcpServers",),
            lambda p: homes.xdg_config_home(p) / "amp" / "settings.json",
        ),
        AgentSpec(
            "antigravity",
            "Antigravity",
            "json",
            "mcp-json",
            ("mcpServers",),
            lambda p: _home(p) / ".gemini" / "config" / "mcp_config.json",
        ),
    )
}


def present(spec: AgentSpec, paths: PepoPaths) -> bool:
    """The agent is used here: its config file or its folder exists. pepo writes only into the
    files of agents that are present, so it never leaves a ~/.grok behind for someone without
    Grok."""
    signs = spec.signs(paths) if spec.signs else [spec.user_file(paths).parent]
    return spec.user_file(paths).exists() or any(s.exists() for s in signs)


def servers_key(spec: AgentSpec, parsed: dict[str, Any]) -> tuple[str, ...]:
    """OpenCode 2.x nests servers under `mcp.servers`; 1.x keys them straight under `mcp`, where
    a 1.x server named "servers" still carries its own `type` (locations.ts:240-246)."""
    if spec.dialect == "opencode":
        mcp = parsed.get("mcp")
        servers = mcp.get("servers") if isinstance(mcp, dict) else None
        if isinstance(servers, dict) and not isinstance(servers.get("type"), str):
            return ("mcp", "servers")
    return spec.key


# ------------------------------------------------------------------ writing


def to_entry(spec: AgentSpec, server: Server, key: tuple[str, ...] | None = None) -> dict[str, Any]:
    """The server as this agent's file spells it."""
    d = spec.dialect
    if d == "opencode":
        v2 = key == ("mcp", "servers")
        flag: dict[str, Any] = {} if v2 else {"enabled": True}
        if server.url:
            out: dict[str, Any] = {"type": "remote", "url": server.url}
            if server.headers:
                out["headers"] = dict(server.headers)
            return {**out, **flag}
        out = {"type": "local", "command": [server.command, *server.args]}
        if server.env:
            out["environment"] = dict(server.env)
        return {**out, **flag}
    if server.url:
        if d == "gemini":
            out = {"httpUrl": server.url}
        elif d == "codex-toml":
            out = {"url": server.url}
        elif d == "grok-toml":
            out = {"url": server.url}
        else:
            out = {"type": "http", "url": server.url}
        if server.headers:
            out["http_headers" if d == "codex-toml" else "headers"] = dict(server.headers)
        if d == "copilot":
            out["tools"] = ["*"]
        return out
    out = {"command": server.command, "args": list(server.args)}
    if d == "droid":
        out = {"type": "stdio", **out}
    if d == "copilot":
        out = {"type": "local", **out, "tools": ["*"]}
    if server.env:
        out["env"] = dict(server.env)
    return out


# ------------------------------------------------------------------ reading

# agent-mcp-config-entry.ts:106-160: keys read into pepo's shape, and keys that change nothing
_JSON_READ = {"command", "args", "env", "url", "httpUrl", "serverUrl", "headers"}
_JSON_HARMLESS = {"type", "transport", "enabled", "disabled", "timeout", "description"}
_READ = {
    "mcp-json": _JSON_READ,
    "copilot": _JSON_READ,
    "droid": _JSON_READ,
    "gemini": {"command", "args", "env", "url", "httpUrl", "headers"},
    "opencode": {"command", "environment", "url", "headers"},
    "codex-toml": {"command", "args", "env", "url", "http_headers"},
    "grok-toml": {"command", "args", "env", "url", "headers"},
}
_HARMLESS = {
    "mcp-json": _JSON_HARMLESS,
    "copilot": _JSON_HARMLESS,
    "droid": _JSON_HARMLESS,
    "gemini": {"type", "timeout", "description", "trust"},
    "opencode": {"type", "enabled", "disabled", "timeout"},
    "codex-toml": {"enabled", "startup_timeout_sec", "startup_timeout_ms", "tool_timeout_sec"},
    "grok-toml": {"type", "enabled", "startup_timeout_sec", "tool_timeout_sec", "tool_timeouts"},
}
_SUBSTITUTES = re.compile(r"\$\{[^}]*\}|\{(env|file):[^}]*\}")


def _str_map(value: Any) -> dict[str, str] | None:
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
        return None
    return {str(k): v for k, v in value.items()}


def _str_list(value: Any) -> list[str] | None:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return None
    return list(value)


def entry_disabled(entry: dict[str, Any]) -> bool:
    return entry.get("enabled") is False or entry.get("disabled") is True


def describe(entry: Any) -> tuple[str, str]:
    """(transport, detail) of any entry, for showing one pepo cannot carry."""
    if not isinstance(entry, dict):
        return "command", ""
    for key in ("url", "httpUrl", "serverUrl"):
        if isinstance(entry.get(key), str):
            return "http", entry[key]
    command = entry.get("command")
    if isinstance(command, list):
        return "command", " ".join(str(c) for c in command)
    args = entry.get("args") if isinstance(entry.get("args"), list) else []
    return "command", " ".join(str(x) for x in [command or "", *args]).strip()


def from_entry(spec: AgentSpec, name: str, entry: Any) -> Server | None:
    """The entry as a pepo server; None when pepo could not write it back exactly
    (agent-mcp-config-entry.ts agentMcpConfigEntry)."""
    d = spec.dialect
    if not isinstance(entry, dict) or not NAME.match(name):
        return None
    for key, value in entry.items():
        if key in _READ[d] or key in _HARMLESS[d]:
            continue
        if key == "tools" and value == ["*"]:  # Copilot's "every tool"
            continue
        return None
    kind = entry.get("type", entry.get("transport"))
    server: Server | None = None
    if d == "opencode":
        if kind == "remote" and isinstance(entry.get("url"), str):
            headers = _str_map(entry.get("headers"))
            server = None if headers is None else Server(name, url=entry["url"], headers=headers)
        elif kind == "local":
            command = _str_list(entry.get("command"))
            env = _str_map(entry.get("environment"))
            if command and env is not None:
                server = Server(name, command=command[0], args=command[1:], env=env)
    elif isinstance(entry.get("command"), str):
        ok_kind = kind in (None, "stdio") or (kind == "local" and d in ("copilot", "mcp-json"))
        args, env = _str_list(entry.get("args")), _str_map(entry.get("env"))
        if ok_kind and args is not None and env is not None:
            server = Server(name, command=entry["command"], args=args, env=env)
    else:
        headers = _str_map(entry.get("http_headers" if d == "codex-toml" else "headers"))
        http = kind in (None, "http", "streamable-http")
        url: Any = None
        if d == "gemini":
            # a bare `url` is SSE for Gemini; pepo's servers speak streamable HTTP only
            url = entry.get("httpUrl") if kind in (None, "http") else None
            if url is None and kind == "http":
                url = entry.get("url")
        elif http:
            url = entry.get("url", entry.get("serverUrl"))
            if entry.get("httpUrl") is not None:
                url = entry["httpUrl"] if url is None else None
        if isinstance(url, str) and headers is not None:
            server = Server(name, url=url, headers=headers)
    if server is None:
        return None
    values = (
        [server.url or "", *server.headers.values()]
        if server.url
        else [server.command or "", *server.args, *server.env.values()]
    )
    if any(_SUBSTITUTES.search(v) for v in values):
        return None
    if d == "gemini" and any(re.search(r"\$[A-Za-z_]", v) for v in values):
        return None
    return server
