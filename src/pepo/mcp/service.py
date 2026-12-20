"""service('mcp'): pepo's list of MCP servers and its copy in every agent's own config.

Decisions (docs/11 section 5):
- One list for every agent, as in orca's Settings > MCP servers. A server is on for every agent
  unless it is turned off for some (`agents_off`, orca's `agentsOff`), and can be switched off
  whole without losing its definition.
- orca hands most agents its servers through a bridge command at launch; pepo writes the server
  itself into each agent's own file (what orca does for the agents that read only their own
  file: Grok, Cursor, Droid, Antigravity). So an agent started outside pepo sees the same servers,
  and nothing has to run in between.
- Scope: "user" is the agent's own file (every folder); "project" is the repo's own file in one
  pepo project (`.mcp.json`, `.codex/config.toml` ...), the file the agents themselves share with
  a team. Commit it to reach other worktrees and teammates. Agents without a project file skip a
  project server ("no-project-file").
- A server already in an agent's config and not written by pepo is listed apart ("discovered").
  Importing copies it into pepo's list; "move" also takes it out of the agents' own user files,
  so pepo's copy is the only one (orca mcpServers.copy / move; a repo's own file is never moved
  out of, mcp-servers.ts:163-164).
- Values of env and headers stay in PEPO_HOME/mcp/servers.json (0600). Lists carry key names.

Round 2 (docs/11, "MCP 2차"):
- The bridge. A server marked `bridge` reaches the agents as the command `pepo mcp connect <id>`
  (pepo.mcp.bridge, orca's `orca mcp connect`): its definition, env, headers and token stay with
  pepo. Round 1's delivery (the definition in the file) stays the default for a server the
  person adds by hand, so an agent started outside pepo still sees it without pepo running.
- pepo's own sign-in (OAuth, pepo.mcp.oauth) for a server that asks for one. Such a server is
  always bridged: only pepo has its token.
- Workspaces (orca McpServerWorkspaces): a bridged server can be on for some projects only; the
  bridge asks at start and is a server with no tools where it is off.
- The catalog of well-known servers (pepo.mcp.catalog), and Claude's local-scope servers
  (pepo.mcp.local_scope) among the discovered ones.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import uuid
from pathlib import Path
from typing import Any

from pepo.accounts import jsonfile
from pepo.contracts import p5_data as c
from pepo.contracts import r2_data as r2
from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import DaemonContext

from . import catalog, files, local_scope, oauth
from .dialects import AGENTS, NAME, AgentSpec, Server, describe, entry_disabled, from_entry, present

log = logging.getLogger("pepo.mcp")

STORE_VERSION = 1
ALL_WORKSPACES = {"later": True, "on": [], "off": []}


class McpService:
    def __init__(self, daemon: DaemonContext):
        self.daemon = daemon
        self.paths = daemon.paths
        self.store_path: Path = self.paths.mcp / "servers.json"
        self.ledger = files.Ledger(self.paths.mcp / "ledger.json")
        self._lock = asyncio.Lock()
        self._status: dict[str, dict[str, str]] = {}  # server id -> agent -> status
        self._keys: dict[str, dict[str, Any]] = {}  # discovered key -> what import needs
        self._synced = False
        # round 2: pepo's own sign-ins (pepo.mcp.oauth); server id -> the sign-in under way
        self._pending: dict[str, oauth.Pending] = {}
        self._tokens: Any = None
        self._tasks: set[asyncio.Task[Any]] = set()

    # ------------------------------------------------------------------ pepo's list

    def _load(self) -> list[dict[str, Any]]:
        data = jsonfile.read_object(self.store_path)
        if data == "unreadable":
            raise RpcError(
                ErrorCode.BAD_STATE, f"{self.store_path} cannot be read; fix or remove it first"
            )
        if not isinstance(data, dict) or not isinstance(data.get("servers"), list):
            return []
        return [s for s in data["servers"] if isinstance(s, dict) and s.get("id")]

    def _save(self, servers: list[dict[str, Any]]) -> None:
        self.paths.mcp.mkdir(parents=True, exist_ok=True)
        os.chmod(self.paths.mcp, 0o700)
        jsonfile.write_text_atomic(
            self.store_path, jsonfile.dump({"version": STORE_VERSION, "servers": servers}), 0o600
        )

    @staticmethod
    def _server(raw: dict[str, Any]) -> Server:
        return Server(
            name=raw["name"],
            command=raw.get("command"),
            args=list(raw.get("args") or []),
            env=dict(raw.get("env") or {}),
            url=raw.get("url"),
            headers=dict(raw.get("headers") or {}),
        )

    def _delivered(self, raw: dict[str, Any]) -> Server:
        """What the agents' files get for this server. Bridged: the command `pepo mcp connect
        <id>` and nothing else, so no env value, header or token leaves pepo (orca's bridge
        entry, tmp/orca/src/main/mcp-servers/agent-files/mcp-agent-file-entry.ts). Else the
        definition itself (round 1)."""
        if not raw.get("bridge"):
            return self._server(raw)
        return Server(
            name=raw["name"],
            command=str(self.paths.home / "bin" / "pepo"),
            args=["mcp", "connect", raw["id"]],
            # which pepo to ask: an agent started outside pepo has no PEPO_HOME of its own
            env={"PEPO_HOME": str(self.paths.home)},
            url=None,
            headers={},
        )

    def token_store(self) -> Any:
        if self._tokens is None:
            from pepo.connectors.tokens import make_token_store

            self._tokens = make_token_store(self.paths)
        return self._tokens

    def _project_path(self, project_id: str | None) -> Path | None:
        if not project_id:
            return None
        row = self.daemon.store.conn.execute(
            "SELECT path FROM projects WHERE id=?", (project_id,)
        ).fetchone()
        return Path(row[0]) if row else None

    def _file(self, spec: AgentSpec, scope: str, project_id: str | None) -> Path | None:
        if scope == "user":
            return spec.user_file(self.paths)
        root = self._project_path(project_id)
        if root is None or spec.project_file is None:
            return None
        return root / spec.project_file

    def _validate(self, raw: dict[str, Any], others: list[dict[str, Any]]) -> None:
        name = raw.get("name") or ""
        if not NAME.match(name):
            raise RpcError(
                ErrorCode.INVALID_PARAMS,
                "A server name is 1 to 64 letters, digits, - or _, starting with a letter or digit.",
            )
        has_command, has_url = (
            bool((raw.get("command") or "").strip()),
            bool((raw.get("url") or "").strip()),
        )
        if has_command == has_url:
            raise RpcError(ErrorCode.INVALID_PARAMS, "Give a command, or a URL, not both.")
        if has_url and not raw["url"].startswith(("http://", "https://")):
            raise RpcError(ErrorCode.INVALID_PARAMS, "The URL must start with http:// or https://.")
        for label, mapping in (
            ("env", raw.get("env") or {}),
            ("headers", raw.get("headers") or {}),
        ):
            for key, value in mapping.items():
                if not key or "\n" in key or "=" in key or any(ord(ch) < 0x20 for ch in value):
                    raise RpcError(
                        ErrorCode.INVALID_PARAMS, f"{label}: {key!r} is not a usable entry"
                    )
        unknown = [a for a in raw.get("agents_off") or [] if a not in AGENTS]
        if unknown:
            raise RpcError(ErrorCode.INVALID_PARAMS, f"unknown agent: {', '.join(unknown)}")
        if raw.get("scope") == "project" and self._project_path(raw.get("project_id")) is None:
            raise RpcError(ErrorCode.NOT_FOUND, "A project server needs one of pepo's projects.")
        for other in others:
            same_place = (other.get("scope"), other.get("project_id")) == (
                raw.get("scope"),
                raw.get("project_id"),
            )
            if (
                other["id"] != raw.get("id")
                and same_place
                and other["name"].lower() == name.lower()
            ):
                raise RpcError(
                    ErrorCode.CONFLICT, f'There is already a server named "{other["name"]}".'
                )

    # ------------------------------------------------------------------ sync

    def _sync(self, servers: list[dict[str, Any]]) -> None:
        """Make every agent file say what the list says. Runs in a worker thread."""
        records = self.ledger.read()
        before = dict(records)
        status: dict[str, dict[str, str]] = {s["id"]: {} for s in servers}
        targets: dict[tuple[str, str], tuple[AgentSpec, Path, dict[str, tuple[str, Server]]]] = {}
        # every file pepo wrote before is visited again, so entries of removed servers go
        for path, rec in records.items():
            spec = AGENTS.get(rec.agent)
            if spec:
                targets[(spec.id, path)] = (spec, Path(path), {})
        for raw in servers:
            for spec in AGENTS.values():
                if spec.id in (raw.get("agents_off") or []) or not raw.get("enabled", True):
                    status[raw["id"]][spec.id] = "off"
                    continue
                path = self._file(spec, raw.get("scope", "user"), raw.get("project_id"))
                if path is None:
                    status[raw["id"]][spec.id] = "no-project-file"
                    continue
                if not present(spec, self.paths):
                    status[raw["id"]][spec.id] = "missing"
                    continue
                entry = targets.setdefault((spec.id, str(path)), (spec, path, {}))
                entry[2][raw["name"]] = (raw["id"], self._delivered(raw))
        for (_agent, path_text), (spec, path, wanted) in sorted(targets.items()):
            record = records.get(path_text)
            plain = {name: server for name, (_sid, server) in wanted.items()}
            try:
                if spec.format == "toml":
                    new, result = files.sync_toml(spec, path, plain, record, self.paths)
                else:
                    user = path == spec.user_file(self.paths)
                    new, result = files.sync_json(
                        spec, path, plain, record, claude_lock=spec.claude_lock and user
                    )
            except OSError as e:
                log.warning("could not update %s: %s", path, e)
                new, result = record, dict.fromkeys(plain, "unreadable")
            if new is None:
                records.pop(path_text, None)
            else:
                records[path_text] = new
            for name, (sid, _server) in wanted.items():
                status[sid][spec.id] = result.get(name, "unreadable")
        if records != before:  # nothing changed: no write, and no ledger for an empty list
            self.ledger.write(records)
        self._status = status
        self._synced = True

    # ------------------------------------------------------------------ discovery

    def _discover(self, project_id: str | None) -> list[c.DiscoveredMcpServer]:
        records = self.ledger.read()
        merged: dict[str, c.DiscoveredMcpServer] = {}
        keys: dict[str, dict[str, Any]] = {}
        places: list[tuple[str, str | None]] = [("user", None)]
        if project_id and self._project_path(project_id):
            places.append(("project", project_id))
        for scope, pid in places:
            for spec in AGENTS.values():
                path = self._file(spec, scope, pid)
                if path is None:
                    continue
                entries = files.read_entries(spec, path, records.get(str(path)), self.paths)
                for name, entry in (entries or {}).items():
                    if not isinstance(entry, dict):
                        continue
                    server = from_entry(spec, name, entry)
                    transport, detail = (
                        (server.transport, server.detail) if server else describe(entry)
                    )
                    identity = (
                        server.merge_key()
                        if server
                        else json.dumps([name, spec.id, entry], sort_keys=True, default=str)
                    )
                    key = uuid.uuid5(uuid.NAMESPACE_URL, f"{scope}|{pid}|{identity}").hex[:16]
                    found = merged.get(key)
                    if found is None:
                        found = merged[key] = c.DiscoveredMcpServer(
                            key=key,
                            name=name,
                            transport=transport,  # type: ignore[arg-type]
                            detail=detail,
                            scope=scope,  # type: ignore[arg-type]
                            project_id=pid,
                            disabled=entry_disabled(entry),
                            importable=server is not None,
                        )
                        keys[key] = {
                            "server": server,
                            "scope": scope,
                            "project_id": pid,
                            "sources": [],
                        }
                    found.agents.append(spec.id)
                    found.files.append(str(path))
                    keys[key]["sources"].append((spec.id, str(path), entry))
        # Claude's local-scope servers: kept per folder inside Claude's own state file
        # (pepo.mcp.local_scope; orca lists them with the folders they are limited to)
        claude = AGENTS.get("claude")
        if claude is not None:
            state_file = claude.user_file(self.paths)
            for folder, entries in sorted(local_scope.read(state_file).items()):
                for name, entry in entries.items():
                    server = from_entry(claude, name, entry)
                    transport, detail = (
                        (server.transport, server.detail) if server else describe(entry)
                    )
                    identity = (
                        server.merge_key()
                        if server
                        else json.dumps([name, entry], sort_keys=True, default=str)
                    )
                    key = uuid.uuid5(uuid.NAMESPACE_URL, f"local|{identity}").hex[:16]
                    found = merged.get(key)
                    if found is None:
                        found = merged[key] = c.DiscoveredMcpServer(
                            key=key,
                            name=name,
                            transport=transport,  # type: ignore[arg-type]
                            detail=detail,
                            scope="user",
                            agents=["claude"],
                            files=[str(state_file)],
                            disabled=entry_disabled(entry),
                            importable=server is not None,
                        )
                        keys[key] = {
                            "server": server,
                            "scope": "user",
                            "project_id": None,
                            "sources": [],
                            "local": [],
                        }
                    found.project_names.append(folder)
                    keys[key]["local"].append((str(state_file), folder, name, entry))
        self._keys = keys
        return sorted(merged.values(), key=lambda s: (s.scope, s.name.lower(), s.key))

    # ------------------------------------------------------------------ answers

    def _public(self, raw: dict[str, Any]) -> c.McpServer:
        server = self._server(raw)
        return c.McpServer(
            id=raw["id"],
            name=raw["name"],
            transport=server.transport,  # type: ignore[arg-type]
            detail=server.detail,
            command=server.command,
            args=server.args,
            env_keys=sorted(server.env),
            url=server.url,
            header_keys=sorted(server.headers),
            scope=raw.get("scope", "user"),
            project_id=raw.get("project_id"),
            enabled=raw.get("enabled", True),
            agents_off=sorted(raw.get("agents_off") or []),
            status=self._status.get(raw["id"], {}),
            created_at=raw.get("created_at", 0),
            updated_at=raw.get("updated_at", 0),
            bridge=bool(raw.get("bridge")),
            workspaces=c.McpWorkspaces(**(raw.get("workspaces") or ALL_WORKSPACES)),
            sign_in=self._sign_in_state(raw),
            catalog=raw.get("catalog"),
        )

    def _sign_in_state(self, raw: dict[str, Any]) -> str | None:
        if not raw.get("oauth"):
            return None
        if raw["id"] in self._pending and not self._pending[raw["id"]].done.is_set():
            return "signing-in"
        try:
            return "signed-in" if oauth.load(self.token_store(), raw["id"]) else "signed-out"
        except Exception:
            return "signed-out"

    def _agents(self) -> list[c.McpAgent]:
        return [
            c.McpAgent(
                id=spec.id,
                name=spec.name,
                user_file=str(spec.user_file(self.paths)),
                project_file=spec.project_file,
                format=spec.format,  # type: ignore[arg-type]
                present=present(spec, self.paths),
            )
            for spec in AGENTS.values()
        ]

    async def state(self, project_id: str | None = None, *, sync: bool = False) -> c.McpState:
        async with self._lock:
            servers = self._load()
            if sync or not self._synced:
                await asyncio.to_thread(self._sync, servers)
            discovered = await asyncio.to_thread(self._discover, project_id)
        return c.McpState(
            servers=[self._public(s) for s in sorted(servers, key=lambda s: s["name"].lower())],
            discovered=discovered,
            agents=self._agents(),
        )

    async def _commit(self, servers: list[dict[str, Any]], project_id: str | None) -> c.McpState:
        self._save(servers)
        await asyncio.to_thread(self._sync, servers)
        discovered = await asyncio.to_thread(self._discover, project_id)
        self.daemon.publish("mcp.changed", c.McpChangedEvent())
        return c.McpState(
            servers=[self._public(s) for s in sorted(servers, key=lambda s: s["name"].lower())],
            discovered=discovered,
            agents=self._agents(),
        )

    # ------------------------------------------------------------------ changes

    async def add(self, p: c.McpAddParams) -> c.McpState:
        async with self._lock:
            servers = self._load()
            if p.agents is not None:
                unknown = [a for a in p.agents if a not in AGENTS]
                if unknown:
                    raise RpcError(ErrorCode.INVALID_PARAMS, f"unknown agent: {', '.join(unknown)}")
            if (p.command or "").strip() and (p.url or "").strip():
                raise RpcError(ErrorCode.INVALID_PARAMS, "Give a command, or a URL, not both.")
            at = now_ms()
            name, url, wants_sign_in = p.name.strip(), (p.url or "").strip() or None, False
            if p.catalog:
                entry = catalog.BY_ID.get(p.catalog)
                if entry is None:
                    raise RpcError(ErrorCode.NOT_FOUND, "That server is not in the catalog.")
                missing = [k for k, _v in entry.headers if not (p.headers.get(k) or "").strip()]
                if missing:
                    raise RpcError(
                        ErrorCode.INVALID_PARAMS,
                        f"{entry.name} takes a token: give its {missing[0]} header.",
                    )
                name = name or entry.id
                url = entry.url_for((p.variable or "").strip() or None)
                wants_sign_in = entry.sign_in == "browser"
            raw: dict[str, Any] = {
                "id": "mcp_" + uuid.uuid4().hex[:12],
                "name": name,
                "command": None if p.catalog else (p.command or "").strip() or None,
                "args": list(p.args),
                "env": dict(p.env),
                "url": url,
                "headers": dict(p.headers),
                # a server pepo signs in to is always bridged: only pepo has its token
                "bridge": wants_sign_in or bool(p.bridge),
                "oauth": wants_sign_in,
                "catalog": p.catalog,
                "workspaces": dict(ALL_WORKSPACES),
                "scope": p.scope,
                "project_id": p.project_id if p.scope == "project" else None,
                "enabled": True,
                "agents_off": [] if p.agents is None else [a for a in AGENTS if a not in p.agents],
                "created_at": at,
                "updated_at": at,
            }
            if raw["url"]:
                raw["command"], raw["args"], raw["env"] = None, [], {}
            else:
                raw["headers"] = {}
            self._validate(raw, servers)
            return await self._commit([*servers, raw], p.project_id)

    async def update(self, p: c.McpUpdateParams) -> c.McpState:
        async with self._lock:
            servers = self._load()
            raw = next((s for s in servers if s["id"] == p.id), None)
            if raw is None:
                raise RpcError(ErrorCode.NOT_FOUND, "That MCP server is no longer in pepo's list.")
            changes = p.model_dump(exclude={"id", "project_id"}, exclude_none=True)
            if "workspaces" in changes:
                known = {r[0] for r in self.daemon.store.conn.execute("SELECT id FROM projects")}
                ws = changes["workspaces"]
                on = [k for k in dict.fromkeys(ws["on"]) if k in known]
                off = [k for k in dict.fromkeys(ws["off"]) if k in known and k not in on]
                changes["workspaces"] = {"later": bool(ws["later"]), "on": on, "off": off}
            if changes.get("bridge") is False and raw.get("oauth"):
                raise RpcError(
                    ErrorCode.REFUSED,
                    "pepo signs in to this server, so it reaches agents through pepo only.",
                )
            if "url" in changes and changes["url"].strip():
                changes = {**changes, "command": None, "args": [], "env": {}}
            elif "command" in changes and changes["command"].strip():
                changes = {**changes, "url": None, "headers": {}}
            new = {**raw, **changes, "updated_at": now_ms()}
            new["name"] = new["name"].strip()
            self._validate(new, servers)
            return await self._commit(
                [new if s["id"] == p.id else s for s in servers], p.project_id
            )

    async def remove(self, p: c.McpRef) -> c.McpState:
        async with self._lock:
            servers = self._load()
            if not any(s["id"] == p.id for s in servers):
                raise RpcError(ErrorCode.NOT_FOUND, "That MCP server is no longer in pepo's list.")
            pending = self._pending.pop(p.id, None)
            if pending is not None:
                pending.cancel()
            with contextlib.suppress(Exception):  # its sign-in goes with it
                await asyncio.to_thread(oauth.forget, self.token_store(), p.id)
            return await self._commit([s for s in servers if s["id"] != p.id], p.project_id)

    async def import_(self, p: c.McpImportParams) -> c.McpState:
        async with self._lock:
            await asyncio.to_thread(self._discover, p.project_id)
            found = self._keys.get(p.key)
            if found is None:
                raise RpcError(
                    ErrorCode.NOT_FOUND, "That server is no longer in the agents' configs."
                )
            server: Server | None = found["server"]
            if server is None:
                raise RpcError(
                    ErrorCode.REFUSED,
                    "pepo cannot carry this server over exactly (it uses a setting or a value only"
                    " its own agent understands), so it stays in that agent.",
                )
            servers = self._load()
            at = now_ms()
            raw: dict[str, Any] = {
                "id": "mcp_" + uuid.uuid4().hex[:12],
                "name": server.name,
                "command": server.command,
                "args": server.args,
                "env": server.env,
                "url": server.url,
                "headers": server.headers,
                "scope": found["scope"],
                "project_id": found["project_id"],
                "enabled": True,
                "agents_off": [],
                "created_at": at,
                "updated_at": at,
            }
            local = found.get("local") or []
            if local and not found["sources"]:
                # a Claude local-scope server was for some folders only: it comes over bridged,
                # on in the pepo projects those folders are and off everywhere else (a folder
                # that is no pepo project is named in the refusal instead of widened silently)
                projects = self._projects_of([folder for _f, folder, _n, _e in local])
                if not projects:
                    raise RpcError(
                        ErrorCode.REFUSED,
                        "This server is for a folder that is not one of pepo's projects. Add"
                        " the folder as a project first, so it can stay limited to it.",
                    )
                raw["bridge"] = True
                raw["workspaces"] = {"later": False, "on": sorted(projects), "off": []}
            self._validate(raw, servers)
            if p.mode == "move" and found["scope"] == "user":
                # a repo's own file is the team's: never moved out of
                await asyncio.to_thread(self._take_out, found["sources"], server.name)
                for state_file, folder, name, entry in local:
                    await asyncio.to_thread(
                        local_scope.remove, Path(state_file), folder, name, entry
                    )
            return await self._commit([*servers, raw], p.project_id)

    def _projects_of(self, folders: list[str]) -> set[str]:
        """The pepo projects these folders are (a project's own folder or one of its worktrees)."""
        conn = self.daemon.store.conn
        places = [
            (r["path"].rstrip("/"), r["id"]) for r in conn.execute("SELECT id, path FROM projects")
        ]
        places += [
            (r["path"].rstrip("/"), r["project_id"])
            for r in conn.execute("SELECT path, project_id FROM worktrees")
        ]
        out = set()
        for folder in folders:
            real = os.path.realpath(folder)
            for path, pid in places:
                if folder.rstrip("/") == path or real == os.path.realpath(path):
                    out.add(pid)
        return out

    # ------------------------------------------------------------------ the bridge (round 2)

    def _find(self, servers: list[dict[str, Any]], ref: str) -> dict[str, Any] | None:
        by_id = next((s for s in servers if s["id"] == ref), None)
        if by_id is not None:
            return by_id
        named = [s for s in servers if s["name"].lower() == ref.lower()]
        return named[0] if len(named) == 1 else None

    def _project_of_worktree(self, worktree_id: str | None) -> str | None:
        if not worktree_id:
            return None
        row = self.daemon.store.conn.execute(
            "SELECT project_id FROM worktrees WHERE id=?", (worktree_id,)
        ).fetchone()
        return row[0] if row else None

    @staticmethod
    def on_in(workspaces: dict[str, Any] | None, project_id: str | None) -> bool:
        """isMcpServerOnInWorkspace (mcp-servers.ts:200-212): a project named nowhere, and an
        agent in no pepo project at all, follows `later`."""
        ws = workspaces or ALL_WORKSPACES
        if project_id is not None and project_id in ws.get("on", []):
            return True
        if project_id is not None and project_id in ws.get("off", []):
            return False
        return bool(ws.get("later", True))

    async def connection(self, p: r2.McpConnectParams) -> r2.McpConnection:
        """What the bridge connects to; `on: False` when the server is off for this agent or
        this workspace, or is gone. An OAuth server gets pepo's token, refreshed when it expired."""
        raw = self._find(self._load(), p.server)
        if raw is None or not raw.get("enabled", True):
            return r2.McpConnection(on=False, name=p.server)
        if p.agent and p.agent in (raw.get("agents_off") or []):
            return r2.McpConnection(on=False, name=raw["name"])
        if not self.on_in(raw.get("workspaces"), self._project_of_worktree(p.worktree_id)):
            return r2.McpConnection(on=False, name=raw["name"])
        if raw.get("command"):
            return r2.McpConnection(
                on=True,
                name=raw["name"],
                command=raw["command"],
                args=list(raw.get("args") or []),
                env=dict(raw.get("env") or {}),
            )
        headers = dict(raw.get("headers") or {})
        if raw.get("oauth"):
            token = await asyncio.to_thread(self._access_token, raw)
            if token:
                headers["Authorization"] = f"Bearer {token}"
        return r2.McpConnection(on=True, name=raw["name"], url=raw["url"], headers=headers)

    def _access_token(self, raw: dict[str, Any]) -> str | None:
        """Worker thread. The token of pepo's sign-in to this server, refreshed when it expired;
        None when there is no sign-in (the server then answers 401 and the bridge says so)."""
        store = self.token_store()
        try:
            saved = oauth.load(store, raw["id"])
        except Exception:
            return None
        if saved is None:
            return None
        if oauth.expired(saved):
            try:
                saved = oauth.refresh(saved, raw["url"])
                oauth.save(store, raw["id"], saved)
            except oauth.SignInError:
                oauth.forget(store, raw["id"])  # signed out: the row says so at the next list
                return None
            except Exception:
                return None
        return str(saved["access_token"])

    def _changed(self) -> None:
        self.daemon.publish("mcp.changed", c.McpChangedEvent(reason="sign-in"))

    def catalog(self) -> r2.McpCatalog:
        try:
            urls = {s.get("url") for s in self._load()}
            added = {s.get("catalog") for s in self._load()}
        except RpcError:
            urls, added = set(), set()
        entries = []
        for e in catalog.CATALOG:
            variable = None
            if e.variable is not None:
                v = e.variable
                variable = r2.McpCatalogVariable(
                    key=v.key,
                    label=v.label,
                    default=v.default,
                    choices=[{"name": n, "place": pl, "value": val} for n, pl, val in v.choices],
                    placeholder=v.placeholder,
                    hint=v.hint,
                )
            entries.append(
                r2.McpCatalogEntry(
                    id=e.id,
                    name=e.name,
                    line=e.line,
                    url=e.url,
                    sign_in=e.sign_in,  # type: ignore[arg-type]
                    category=e.category,
                    variable=variable,
                    header_keys=[k for k, _v in e.headers],
                    added=e.id in added or e.url_for() in urls,
                )
            )
        return r2.McpCatalog(categories=list(catalog.CATEGORIES), entries=entries)

    # ------------------------------------------------------------------ pepo's sign-in (round 2)

    async def sign_in(self, server_id: str) -> r2.McpSignIn:
        """Start pepo's own sign-in to an HTTP server: the address to open in a browser. The
        answer comes to a listener on 127.0.0.1; mcp.changed says when it is done."""
        async with self._lock:
            servers = self._load()
            raw = self._find(servers, server_id)
            if raw is None:
                raise RpcError(ErrorCode.NOT_FOUND, "That MCP server is no longer in pepo's list.")
            if not raw.get("url"):
                raise RpcError(ErrorCode.REFUSED, "pepo doesn't sign in to this server.")
            if raw.get("headers"):
                raise RpcError(
                    ErrorCode.REFUSED,
                    "This server has a saved token. Remove its headers to sign in with pepo.",
                )
            old = self._pending.pop(raw["id"], None)
            if old is not None:
                old.cancel()
            try:
                endpoints = await asyncio.to_thread(oauth.discover, raw["url"])
                pending = await asyncio.to_thread(oauth.Pending, raw["url"], endpoints)
            except oauth.SignInError as e:
                raise RpcError(ErrorCode.BAD_STATE, str(e)) from None
            self._pending[raw["id"]] = pending
            if not raw.get("oauth") or not raw.get("bridge"):
                # from now on pepo holds this server's sign-in: it is delivered through pepo
                raw["oauth"], raw["bridge"] = True, True
                raw["updated_at"] = now_ms()
                await self._commit(servers, None)
            task = asyncio.get_running_loop().create_task(self._await_sign_in(raw["id"], pending))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return r2.McpSignIn(
                server_id=raw["id"],
                name=raw["name"],
                url=pending.authorize_url,
                expires_in_s=oauth.SIGN_IN_WAIT_S,
            )

    async def _await_sign_in(self, server_id: str, pending: oauth.Pending) -> None:
        await asyncio.to_thread(pending.done.wait, oauth.SIGN_IN_WAIT_S + 5)
        if self._pending.get(server_id) is pending:
            del self._pending[server_id]
        if pending.result is not None:
            try:
                await asyncio.to_thread(oauth.save, self.token_store(), server_id, pending.result)
            except Exception:
                log.warning("pepo could not keep an MCP sign-in in its token store")
                pending.result, pending.error = None, "pepo could not save the sign-in."
        reason = "signed-in" if pending.result is not None else "sign-in-failed"
        self.daemon.publish(
            "mcp.changed",
            c.McpChangedEvent(reason=reason if not pending.error else f"{reason}: {pending.error}"),
        )

    async def sign_in_cancel(self, server_id: str) -> c.McpState:
        raw = self._find(self._load(), server_id)
        pending = self._pending.pop(raw["id"] if raw else server_id, None)
        if pending is not None:
            pending.cancel()
        return await self.state()

    async def sign_out(self, server_id: str) -> c.McpState:
        raw = self._find(self._load(), server_id)
        if raw is None:
            raise RpcError(ErrorCode.NOT_FOUND, "That MCP server is no longer in pepo's list.")
        if not raw.get("oauth"):
            raise RpcError(ErrorCode.REFUSED, "pepo doesn't sign in to this server.")
        pending = self._pending.pop(raw["id"], None)
        if pending is not None:
            pending.cancel()
        await asyncio.to_thread(oauth.forget, self.token_store(), raw["id"])
        self._changed()
        return await self.state()

    def _take_out(self, sources: list[tuple[str, str, Any]], name: str) -> None:
        for agent, path_text, entry in sources:
            spec, path = AGENTS[agent], Path(path_text)
            try:
                if spec.format == "toml":
                    # without pepo's own block, which the sync that follows writes again
                    text = files.strip_block(
                        path.read_text(encoding="utf-8"), files.markers(self.paths)
                    )
                    new = files.remove_toml_tables(text, name)
                    if new is not None:
                        jsonfile.write_text_atomic(path, new)
                else:
                    files.remove_json_entry(spec, path, name, entry, claude_lock=spec.claude_lock)
            except OSError as e:
                log.warning("could not take %s out of %s: %s", name, path, e)

    def has_servers(self) -> bool:
        try:
            return bool(self._load()) or bool(self.ledger.read())
        except RpcError:
            return False

    def start_sync(self) -> None:
        self._task = asyncio.get_running_loop().create_task(self.state(sync=True))

    def shutdown(self) -> None:
        for pending in self._pending.values():
            pending.cancel()
        for running in list(self._tasks):
            running.cancel()
        task = getattr(self, "_task", None)
        if task is not None and not task.done():
            task.cancel()
