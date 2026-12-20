"""Shared ACP servers: several chats of one agent on one agent process (contracts v2.14,
docs/10-p5.html section 2).

The protocol lets one connection hold many sessions, and orca can multiplex chats onto one
process per "launch key" (tmp/orca/src/main/acp/shared-server/, the spec flag
acp-launch-contract.ts:251-260 `sharedServer`). In orca 19f0a42 no shipped launch spec turns the
flag on; the pool is there for agents that cannot run two processes against one conversation
store. pepo has the same pool behind the same kind of switch: settings `acp_shared_servers` names
the agents whose chats share, default none.

What is ported:
- the key (acp-shared-server-key.ts:76-140): chats share a process only when the program, its
  version (the file's size and modification time), its arguments and its environment match, with
  every per-chat variable taken out first (PER_CHAT_ENV_KEYS, :44-49);
- the folder (:58-74): the shared process starts in the person's home, never in a chat's
  worktree; each session passes its own folder over ACP;
- routing (acp-shared-server-session-router.ts): an update or a request goes to the chat whose
  session id it names; one that names none, while a session is being opened, to the chat opening
  it (sessions are opened one at a time);
- lifetime (acp-shared-server-lease.ts, -temp.ts idle timers): the process ends a few seconds
  after its last chat leaves, and a chat that comes in meanwhile keeps it.

What follows from the key: the shared process carries no chat's identity, so the `pepo` commands
an agent runs there are not any chat's (orca: "no chat's process carries caller identity ...
without it, Orca's CLI there refuses to guess one", acp-launch-contract.ts:261-269). pepo gives
the shared process a caller no token matches, so those commands are refused instead of running as
the person. That is why only chats the person starts share; a worker's or a bot's chat, which
must report through `pepo`, always gets a process of its own (AcpClient.shareable).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
from typing import Any

from pepo.agents.stdio_rpc import StdioPeer, method_not_found
from pepo.contracts import paths as P

log = logging.getLogger("pepo.chat.acp")

IDLE_CLOSE_S = 5.0
# acp-shared-server-key.ts:44-49 (CALLER_IDENTITY_ENV and the per-chat folders), pepo's names
PER_CHAT_ENV = (
    P.ENV_CALLER,
    P.ENV_CALLER_TOKEN,
    P.ENV_TERMINAL_ID,
    P.ENV_AGENT_SESSION_ID,
    P.ENV_WORKTREE_ID,
)
NO_CALLER = "shared-acp-server"  # a caller no token matches: `pepo` there is refused


def server_key(argv: list[str], env: dict[str, str]) -> tuple[str, dict[str, str]]:
    """(the launch key, the environment the shared process gets)."""
    shared = {k: v for k, v in env.items() if k not in PER_CHAT_ENV}
    shared[P.ENV_CALLER] = NO_CALLER
    try:
        st = os.stat(argv[0])
        generation = [st.st_size, st.st_mtime_ns]
    except OSError:
        generation = []
    material = json.dumps([argv, generation, sorted(shared.items())])
    return hashlib.sha256(material.encode()).hexdigest(), shared


def shared_cwd(env: dict[str, str]) -> str:
    home = env.get("HOME") or os.path.expanduser("~")
    return home if os.path.isdir(home) else os.getcwd()


class SharedServer:
    def __init__(self, key: str, argv: list[str], env: dict[str, str], name: str):
        self.key = key
        self.sessions: dict[str, Any] = {}  # session id -> AcpClient
        self.leases: set[Any] = set()
        self.opening: Any | None = None  # the chat whose session/new or session/load runs
        self.open_lock = asyncio.Lock()
        self.init: dict[str, Any] = {}
        self._idle: asyncio.TimerHandle | None = None
        self.peer = StdioPeer(
            argv,
            cwd=shared_cwd(env),
            env=env,
            on_request=self._on_request,
            on_notification=self._on_notification,
            name=name,
        )

    def _target(self, params: Any) -> Any | None:
        sid = params.get("sessionId") if isinstance(params, dict) else None
        if isinstance(sid, str) and sid in self.sessions:
            return self.sessions[sid]
        return self.opening

    async def _on_request(self, method: str, params: Any) -> Any:
        target = self._target(params)
        if target is None:
            raise method_not_found(method)
        return await target._on_request(method, params)

    async def _on_notification(self, method: str, params: Any) -> None:
        target = self._target(params)
        if target is not None:
            await target._on_notification(method, params)


class AcpServerPool:
    def __init__(self) -> None:
        self.servers: dict[str, SharedServer] = {}
        self.idle_close_s = IDLE_CLOSE_S

    async def lease(
        self, client: Any, argv: list[str], env: dict[str, str], name: str, initialize: Any
    ) -> SharedServer:
        """The server for this launch, started and initialized once. `initialize(peer)` does the
        handshake and returns its answer."""
        key, shared_env = server_key(argv, env)
        server = self.servers.get(key)
        if server is not None and not server.peer.running:
            self.servers.pop(key, None)
            server = None
        if server is None:
            server = SharedServer(key, argv, shared_env, name)
            self.servers[key] = server
            server.leases.add(client)
            try:
                await server.peer.start()
                server.init = await initialize(server.peer)
            except BaseException:
                self.servers.pop(key, None)
                server.leases.discard(client)
                with contextlib.suppress(Exception):
                    await server.peer.close()
                raise
        else:
            server.leases.add(client)
        if server._idle is not None:
            server._idle.cancel()
            server._idle = None
        return server

    async def release(self, server: SharedServer, client: Any) -> None:
        server.leases.discard(client)
        for sid in [s for s, c in server.sessions.items() if c is client]:
            del server.sessions[sid]
        if server.opening is client:
            server.opening = None
        if server.leases or not server.peer.running:
            if not server.leases:
                self.servers.pop(server.key, None)
            return
        loop = asyncio.get_running_loop()
        if self.idle_close_s <= 0:
            await self._close(server)
        else:
            server._idle = loop.call_later(
                self.idle_close_s, lambda: loop.create_task(self._close(server))
            )

    async def _close(self, server: SharedServer) -> None:
        if server.leases:
            return
        if self.servers.get(server.key) is server:
            del self.servers[server.key]
        with contextlib.suppress(Exception):
            await server.peer.close()

    async def close_all(self) -> None:
        for server in list(self.servers.values()):
            if server._idle is not None:
                server._idle.cancel()
            with contextlib.suppress(Exception):
                await server.peer.close()
        self.servers.clear()


POOL = AcpServerPool()
