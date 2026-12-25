"""Round 2 of MCP server management: the bridge (`pepo mcp connect`), pepo's own OAuth sign-in,
the catalog, Claude local-scope servers and per-workspace on/off.

Verified against stand-ins: a local MCP server (streamable HTTP, with the OAuth endpoints of the
MCP authorization spec) and tokens that are made up. No real server is reached and nothing
outside the test's folders is read or written.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import io
import json
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from pepo.contracts.rpc import RpcError
from pepo.contracts.testing import FakeDaemon
from pepo.mcp import bridge, catalog, local_scope, oauth
from tests.waiting import patience

ACCESS = "at-test-NEVER-SHOWN-1"
REFRESHED = "at-test-NEVER-SHOWN-2"


async def daemon(tmp_path) -> FakeDaemon:
    d = FakeDaemon.open(tmp_path)
    conn = d.store.conn
    for pid, name in (("p1", "web"), ("p2", "api")):
        (tmp_path / name).mkdir(exist_ok=True)
        conn.execute(
            "INSERT INTO projects(id,name,path,created_at) VALUES(?,?,?,1)",
            (pid, name, str(tmp_path / name)),
        )
        conn.execute(
            "INSERT INTO worktrees(id,project_id,name,path,branch,created_at) VALUES(?,?,?,?,?,1)",
            (f"w-{pid}", pid, "main", str(tmp_path / name / "wt"), "main"),
        )
    home = d.paths.agent_home
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    (home / ".claude.json").write_text(json.dumps({"numStartups": 3}, indent=2) + "\n")
    await d.setup_modules("mcp")
    return d


class StandIn:
    """One process that is an MCP server (POST /mcp) and its authorization server."""

    def __init__(self, *, expires_in: int = 3600) -> None:
        self.requests: list[tuple[str, str, dict[str, str], Any]] = []
        self.valid = {ACCESS}
        self.codes: dict[str, str] = {}  # code -> code_challenge
        self.registered: list[dict[str, Any]] = []
        self.expires_in = expires_in
        self.sse = False
        self.push: list[dict[str, Any]] | None = None
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _json(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                base = outer.base
                outer.requests.append(("GET", self.path, dict(self.headers), None))
                if self.path.startswith("/.well-known/oauth-protected-resource"):
                    self._json(
                        200,
                        {
                            "resource": base + "/mcp",
                            "authorization_servers": [base],
                            "scopes_supported": ["mcp"],
                        },
                    )
                elif self.path.startswith("/.well-known/oauth-authorization-server"):
                    self._json(
                        200,
                        {
                            "issuer": base,
                            "authorization_endpoint": base + "/authorize",
                            "token_endpoint": base + "/token",
                            "registration_endpoint": base + "/register",
                            "code_challenge_methods_supported": ["S256"],
                        },
                    )
                elif self.path == "/mcp" and outer.push is not None:
                    # the standalone event stream: what the server sends by itself, then it
                    # stays open until the client goes
                    headers = {k.lower(): v for k, v in self.headers.items()}
                    outer.requests[-1] = ("GET", self.path, headers, None)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    for n, message in enumerate(outer.push, 1):
                        self.wfile.write(f"id: ev-{n}\ndata: {json.dumps(message)}\n\n".encode())
                    self.wfile.flush()
                    outer.push = []  # a stream opened again has nothing new
                    try:
                        while self.rfile.read(1):
                            pass
                    except OSError:
                        pass
                elif self.path == "/mcp":
                    self._json(405, {})  # no standalone stream: the MCP way to say so
                else:
                    self._json(404, {})

            def do_DELETE(self) -> None:  # noqa: N802
                outer.requests.append(
                    ("DELETE", self.path, {k.lower(): v for k, v in self.headers.items()}, None)
                )
                self._json(200, {})

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                headers = {k.lower(): v for k, v in self.headers.items()}
                if self.path == "/register":
                    body = json.loads(raw)
                    outer.registered.append(body)
                    self._json(201, {"client_id": "client-1"})
                elif self.path == "/token":
                    form = dict(urllib.parse.parse_qsl(raw.decode()))
                    outer.requests.append(("POST", self.path, headers, form))
                    if form.get("grant_type") == "authorization_code":
                        challenge = outer.codes.pop(form.get("code", ""), None)
                        digest = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
                        if challenge != base64.urlsafe_b64encode(digest).rstrip(b"=").decode():
                            return self._json(400, {"error": "invalid_grant"})
                        self._json(
                            200,
                            {
                                "access_token": ACCESS,
                                "refresh_token": "rt-test-NEVER-SHOWN",
                                "expires_in": outer.expires_in,
                            },
                        )
                    elif form.get("refresh_token") == "rt-test-NEVER-SHOWN":
                        outer.valid = {REFRESHED}
                        self._json(200, {"access_token": REFRESHED, "expires_in": 3600})
                    else:
                        self._json(400, {"error": "invalid_grant"})
                elif self.path == "/mcp":
                    message = json.loads(raw) if raw else None
                    outer.requests.append(("POST", self.path, headers, message))
                    token = headers.get("authorization", "").removeprefix("Bearer ")
                    if outer.valid and token not in outer.valid and headers.get("x-key") != "k-1":
                        return self._json(
                            401,
                            {},
                            {
                                "WWW-Authenticate": f'Bearer resource_metadata="{outer.base}/.well-known/oauth-protected-resource/mcp"'
                            },
                        )
                    if "id" not in message:
                        self.send_response(202)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if message["method"] == "initialize":
                        result: Any = {
                            "protocolVersion": "2025-06-18",
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "stand-in", "version": "1"},
                        }
                    elif message["method"] == "tools/list":
                        result = {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
                    else:
                        result = {}
                    answer = {"jsonrpc": "2.0", "id": message["id"], "result": result}
                    if outer.sse:
                        body = f"event: message\ndata: {json.dumps(answer)}\n\n".encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    else:
                        self._json(200, answer, {"Mcp-Session-Id": "sess-9"})
                else:
                    self._json(404, {})

            def log_message(self, *a) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def approve(self, authorize_url: str) -> None:
        """What the browser does after the person agrees: the redirect back to pepo."""
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(authorize_url).query))
        assert q["response_type"] == "code" and q["code_challenge_method"] == "S256"
        self.codes["code-1"] = q["code_challenge"]
        back = (
            q["redirect_uri"]
            + "?"
            + urllib.parse.urlencode({"code": "code-1", "state": q["state"]})
        )
        urllib.request.urlopen(back, timeout=5).read()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stand_in():
    s = StandIn()
    yield s
    s.close()


def talk(connect, *messages: dict[str, Any], **kw: Any) -> list[dict[str, Any]]:
    stdin = io.BytesIO(b"".join(json.dumps(m).encode() + b"\n" for m in messages))
    stdout = io.BytesIO()
    assert bridge.run(connect, stdin, stdout, **kw) == 0
    return [json.loads(line) for line in stdout.getvalue().splitlines()]


INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18"},
}
LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
NOTE = {"jsonrpc": "2.0", "method": "notifications/initialized"}


# ---------------------------------------------------------------- the bridge


def test_bridge_is_an_empty_server_where_the_server_is_off():
    out = talk(
        lambda: {"on": False},
        INIT,
        NOTE,
        LIST,
        {"jsonrpc": "2.0", "id": 3, "method": "resources/read"},
    )
    assert out[0]["result"]["capabilities"] == {"tools": {}} and out[1]["result"] == {"tools": []}
    assert out[2]["error"]["code"] == -32601 and len(out) == 3

    def no_daemon():
        raise ConnectionError("no daemon")

    assert talk(no_daemon, LIST)[0]["result"] == {"tools": []}  # the agent still starts


def test_bridge_becomes_a_command_server_with_the_env_pepo_keeps():
    seen: list[Any] = []
    talk(
        lambda: {
            "on": True,
            "command": "npx",
            "args": ["-y", "docs-mcp"],
            "env": {"DOCS_TOKEN": "t-1"},
        },
        execvpe=lambda file, argv, env: seen.append(
            (file, argv, env.get("DOCS_TOKEN"), "PATH" in env)
        ),
    )
    assert seen == [("npx", ["npx", "-y", "docs-mcp"], "t-1", True)]


def test_bridge_relays_to_an_http_server_and_asks_once_for_a_fresh_token(stand_in):
    calls = []

    def connect():
        calls.append(1)
        token = "stale" if len(calls) == 1 else ACCESS
        return {
            "on": True,
            "name": "docs",
            "url": stand_in.base + "/mcp",
            "headers": {"Authorization": f"Bearer {token}"},
        }

    out = talk(connect, INIT, NOTE, LIST)
    assert [m["id"] for m in out] == [1, 2] and out[1]["result"]["tools"][0]["name"] == "echo"
    assert len(calls) == 2  # the 401 on the first message asked the daemon again, once
    posts = [r for r in stand_in.requests if r[0] == "POST" and r[1] == "/mcp"]
    assert (
        posts[-1][2]["mcp-session-id"] == "sess-9"
        and posts[-1][2]["mcp-protocol-version"] == "2025-06-18"
    )
    assert "text/event-stream" in posts[0][2]["accept"]
    assert stand_in.requests[-1][0] == "DELETE"  # the session is closed when the agent goes
    # an event-stream answer is relayed the same way
    stand_in.sse = True
    assert talk(connect, LIST)[0]["result"]["tools"][0]["name"] == "echo"
    # no sign-in at all: the agent is told what to do, in the protocol
    out = talk(
        lambda: {"on": True, "name": "docs", "url": stand_in.base + "/mcp", "headers": {}}, LIST
    )
    assert "pepo mcp signin" in out[0]["error"]["message"]


def test_bridge_passes_on_what_the_server_sends_by_itself(stand_in):
    """The standalone event stream (a GET after the handshake): a list-changed notice and a
    request of the server's own reach the agent, and the agent's answer goes back as a POST."""
    changed = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
    ask = {"jsonrpc": "2.0", "id": "srv-1", "method": "roots/list"}
    stand_in.push = [changed, ask]
    stdout = io.BytesIO()

    def lines():
        return [json.loads(x) for x in stdout.getvalue().splitlines()]

    def stdin():
        yield json.dumps(INIT).encode() + b"\n"
        yield json.dumps(NOTE).encode() + b"\n"
        deadline = time.monotonic() + 10
        while ask not in lines() and time.monotonic() < deadline:
            time.sleep(0.02)
        # the agent answers the server's request, then asks for the tools again
        yield (
            json.dumps({"jsonrpc": "2.0", "id": "srv-1", "result": {"roots": []}}).encode() + b"\n"
        )
        yield json.dumps(LIST).encode() + b"\n"

    def connect():
        return {
            "on": True,
            "name": "docs",
            "url": stand_in.base + "/mcp",
            "headers": {"Authorization": f"Bearer {ACCESS}"},
        }

    assert bridge.run(connect, stdin(), stdout) == 0
    out = lines()
    assert out[0]["id"] == 1 and out[1:3] == [changed, ask] and out[3]["id"] == 2
    (get,) = [r for r in stand_in.requests if r[0] == "GET" and r[1] == "/mcp"]
    assert get[2]["accept"] == "text/event-stream" and get[2]["mcp-session-id"] == "sess-9"
    assert get[2]["authorization"] == f"Bearer {ACCESS}"
    posts = [r[3] for r in stand_in.requests if r[0] == "POST" and r[1] == "/mcp"]
    assert {"jsonrpc": "2.0", "id": "srv-1", "result": {"roots": []}} in posts
    assert stand_in.requests[-1][0] == "DELETE"
    # nothing is written once the agent has gone
    before = stdout.getvalue()
    time.sleep(0.1)
    assert stdout.getvalue() == before


# ---------------------------------------------------------------- delivery through the bridge


async def test_a_bridged_server_keeps_its_values_with_pepo(tmp_path):
    d = await daemon(tmp_path)
    state = await d.invoke(
        "mcp.add",
        {
            "name": "docs",
            "command": "npx",
            "args": ["-y", "docs-mcp"],
            "env": {"DOCS_TOKEN": "t-test-NEVER-SHOWN"},
            "bridge": True,
        },
    )
    server = state.servers[0]
    assert server.bridge and server.env_keys == ["DOCS_TOKEN"]
    written = json.loads((d.paths.agent_home / ".claude.json").read_text())
    entry = written["mcpServers"]["docs"]
    assert entry["args"] == ["mcp", "connect", server.id] and entry["command"].endswith("/bin/pepo")
    assert (
        "NEVER-SHOWN" not in (d.paths.agent_home / ".claude.json").read_text()
    )  # nothing secret in the agent's file
    assert written["numStartups"] == 3
    conn = await d.invoke(
        "mcp.connect", {"server": server.id}, caller="terminal:t1"
    )  # an agent's bridge may ask
    assert (conn.on, conn.command, conn.args, conn.env) == (
        True,
        "npx",
        ["-y", "docs-mcp"],
        {"DOCS_TOKEN": "t-test-NEVER-SHOWN"},
    )
    assert (await d.invoke("mcp.connect", {"server": "docs"})).on  # by name too
    assert "NEVER-SHOWN" not in json.dumps(d.events)
    # switching the bridge off writes the definition itself again (round 1's delivery)
    await d.invoke("mcp.update", {"id": server.id, "bridge": False})
    entry = json.loads((d.paths.agent_home / ".claude.json").read_text())["mcpServers"]["docs"]
    assert entry["command"] == "npx" and entry["env"] == {"DOCS_TOKEN": "t-test-NEVER-SHOWN"}
    assert not (await d.invoke("mcp.connect", {"server": "gone"})).on


async def test_workspaces_decide_where_a_bridged_server_is_on(tmp_path):
    d = await daemon(tmp_path)
    sid = (
        (await d.invoke("mcp.add", {"name": "docs", "command": "docs-mcp", "bridge": True}))
        .servers[0]
        .id
    )

    async def on(worktree: str | None) -> bool:
        return (
            await d.invoke(
                "mcp.connect", {"server": sid, **({"worktree_id": worktree} if worktree else {})}
            )
        ).on

    assert await on("w-p1") and await on("w-p2") and await on(None)  # "All workspaces"
    with pytest.raises(RpcError, match="only the owner"):
        await d.invoke(
            "mcp.update",
            {"id": sid, "workspaces": {"later": True, "on": [], "off": ["p2"]}},
            caller="chat:c1",
        )
    state = await d.invoke(
        "mcp.update", {"id": sid, "workspaces": {"later": True, "on": [], "off": ["p2", "nope"]}}
    )
    assert state.servers[0].workspaces.off == ["p2"]  # an id that is no project is dropped
    assert await on("w-p1") and not await on("w-p2") and await on(None)
    await d.invoke(
        "mcp.update", {"id": sid, "workspaces": {"later": False, "on": ["p2"], "off": []}}
    )
    assert not await on("w-p1") and await on("w-p2")
    assert not await on(None)  # an agent in no pepo project follows `later`
    # off for an agent, or switched off whole: the bridge has nothing
    await d.invoke("mcp.update", {"id": sid, "enabled": False})
    assert not await on("w-p2")


# ---------------------------------------------------------------- pepo's own sign-in


async def test_pepo_signs_in_and_hands_its_token_to_the_bridge(tmp_path, stand_in):
    import asyncio

    d = await daemon(tmp_path)
    state = await d.invoke("mcp.add", {"name": "tracker", "url": stand_in.base + "/mcp"})
    sid = state.servers[0].id
    assert state.servers[0].sign_in is None and not state.servers[0].bridge
    with pytest.raises(RpcError, match="only the owner"):
        await d.invoke("mcp.sign-in", {"id": sid}, caller="terminal:t1")
    started = await d.invoke("mcp.sign-in", {"id": sid})
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(started.url).query))
    assert started.url.startswith(stand_in.base + "/authorize?") and q["client_id"] == "client-1"
    assert (
        q["redirect_uri"].startswith("http://127.0.0.1:")
        and q["resource"] == stand_in.base + "/mcp"
    )
    assert stand_in.registered[0]["token_endpoint_auth_method"] == "none"
    listed = (await d.invoke("mcp.list", {})).servers[0]
    assert (
        listed.sign_in == "signing-in" and listed.bridge
    )  # from now on only pepo holds its sign-in
    # an answer with the wrong state is not this sign-in's
    with pytest.raises(Exception):  # noqa: B017  (HTTP 400 from the listener)
        await asyncio.to_thread(
            urllib.request.urlopen, q["redirect_uri"] + "?code=x&state=wrong", None, 5
        )
    await asyncio.to_thread(stand_in.approve, started.url)
    for _ in patience():
        await asyncio.sleep(0.02)
        if (await d.invoke("mcp.list", {})).servers[0].sign_in == "signed-in":
            break
    assert (await d.invoke("mcp.list", {})).servers[0].sign_in == "signed-in"
    assert d.events_of("mcp.changed")[-1]["reason"] == "signed-in"
    # the token is in pepo's token store only: not in servers.json, an agent file, a list or an event
    conn = await d.invoke("mcp.connect", {"server": sid})
    assert (
        conn.headers == {"Authorization": f"Bearer {ACCESS}"} and conn.url == stand_in.base + "/mcp"
    )
    everywhere = (d.paths.mcp / "servers.json").read_text() + (
        d.paths.agent_home / ".claude.json"
    ).read_text()
    everywhere += json.dumps(d.events) + (await d.invoke("mcp.list", {})).model_dump_json()
    assert "NEVER-SHOWN" not in everywhere
    assert oct((d.paths.secrets / "tokens.json").stat().st_mode & 0o777) == "0o600"
    entry = json.loads((d.paths.agent_home / ".claude.json").read_text())["mcpServers"]["tracker"]
    assert entry["args"] == ["mcp", "connect", sid]
    # and it works end to end: the agent's bridge reaches the server with pepo's token
    answers = await asyncio.to_thread(talk, lambda: conn.model_dump(), INIT, LIST)
    assert answers[1]["result"]["tools"][0]["name"] == "echo"
    with pytest.raises(RpcError, match="reaches agents through pepo only"):
        await d.invoke("mcp.update", {"id": sid, "bridge": False})
    # an expired token is refreshed when the bridge asks
    store = d.service("mcp").token_store()
    saved = oauth.load(store, sid)
    oauth.save(store, sid, {**saved, "expires_at": 1})
    conn = await d.invoke("mcp.connect", {"server": sid})
    assert conn.headers["Authorization"] == f"Bearer {REFRESHED}"
    # sign out: the token is gone, the row says so, the bridge connects without one
    state = await d.invoke("mcp.sign-out", {"id": sid})
    assert state.servers[0].sign_in == "signed-out" and oauth.load(store, sid) is None
    assert (await d.invoke("mcp.connect", {"server": sid})).headers == {}
    # removing a signed-in server removes its token too
    await d.invoke("mcp.sign-in", {"id": sid})
    await d.invoke("mcp.remove", {"id": sid})
    assert oauth.load(store, sid) is None


async def test_sign_in_says_why_it_cannot_start(tmp_path):
    d = await daemon(tmp_path)
    state = await d.invoke("mcp.add", {"name": "local", "command": "x"})
    with pytest.raises(RpcError, match="doesn't sign in to this server"):
        await d.invoke("mcp.sign-in", {"id": state.servers[0].id})
    state = await d.invoke("mcp.add", {"name": "nowhere", "url": "http://127.0.0.1:9/mcp"})
    sid = next(s.id for s in state.servers if s.name == "nowhere")
    with pytest.raises(RpcError, match="could not be reached"):
        await d.invoke("mcp.sign-in", {"id": sid})
    with pytest.raises(RpcError, match="doesn't sign in"):
        await d.invoke("mcp.sign-out", {"id": sid})


# ---------------------------------------------------------------- catalog


async def test_catalog_is_orcas_and_adds_by_name(tmp_path):
    assert [e.id for e in catalog.CATALOG][:3] == ["github", "vercel", "sentry"] and len(
        catalog.CATALOG
    ) == 21
    assert catalog.BY_ID["datadog"].url_for("datadoghq.eu") == "https://mcp.datadoghq.eu/v1/mcp"
    assert catalog.BY_ID["gitlab"].url_for() == "https://gitlab.com/api/v4/mcp"
    assert {e.category for e in catalog.CATALOG} <= set(catalog.CATEGORIES)
    ids = [e.id for e in catalog.CATALOG]
    assert ids.index("linear") + 1 == ids.index("atlassian")  # orca's order
    d = await daemon(tmp_path)
    cat = await d.invoke("mcp.catalog", {})
    assert len(cat.entries) == 21 and not any(e.added for e in cat.entries)
    # a server with a browser sign-in is added bridged, waiting for pepo's sign-in
    state = await d.invoke("mcp.add", {"name": "sentry", "catalog": "sentry"})
    sentry = state.servers[0]
    assert (sentry.url, sentry.bridge, sentry.sign_in, sentry.catalog) == (
        "https://mcp.sentry.dev/mcp",
        True,
        "signed-out",
        "sentry",
    )
    state = await d.invoke(
        "mcp.add", {"name": "dd", "catalog": "datadog", "variable": "us3.datadoghq.com"}
    )
    assert (
        next(s for s in state.servers if s.name == "dd").url
        == "https://mcp.us3.datadoghq.com/v1/mcp"
    )
    # GitHub takes a token the person pastes: refused without it, a plain server with it
    with pytest.raises(RpcError, match="takes a token"):
        await d.invoke("mcp.add", {"name": "github", "catalog": "github"})
    state = await d.invoke(
        "mcp.add",
        {
            "name": "github",
            "catalog": "github",
            "headers": {"Authorization": "Bearer ghp-test-NEVER-SHOWN"},
        },
    )
    gh = next(s for s in state.servers if s.name == "github")
    assert (
        gh.sign_in is None
        and gh.header_keys == ["Authorization"]
        and "NEVER-SHOWN" not in state.model_dump_json()
    )
    added = {e.id for e in (await d.invoke("mcp.catalog", {})).entries if e.added}
    assert added == {"sentry", "datadog", "github"}
    with pytest.raises(RpcError, match="not in the catalog"):
        await d.invoke("mcp.add", {"name": "x", "catalog": "nope"})


# ---------------------------------------------------------------- Claude local scope


async def test_claude_local_scope_servers_are_listed_and_come_over_limited(tmp_path):
    d = await daemon(tmp_path)
    state_file = d.paths.agent_home / ".claude.json"
    web, other = str(tmp_path / "web"), "/Users/me/elsewhere"
    entry = {
        "type": "stdio",
        "command": "npx",
        "args": ["-y", "notes-mcp"],
        "env": {"NOTES_KEY": "n-test-NEVER-SHOWN"},
    }
    state_file.write_text(
        json.dumps(
            {
                "numStartups": 3,
                "projects": {
                    web: {"allowedTools": [], "mcpServers": {"notes": entry}},
                    other: {"mcpServers": {"scratch": {"command": "scratch-mcp"}}},
                },
            },
            indent=2,
        )
        + "\n"
    )
    assert local_scope.read(state_file) == {
        web: {"notes": entry},
        other: {"scratch": {"command": "scratch-mcp"}},
    }
    found = {s.name: s for s in (await d.invoke("mcp.list", {})).discovered}
    assert found["notes"].project_names == [web] and found["notes"].agents == ["claude"]
    assert "NEVER-SHOWN" not in found["notes"].model_dump_json()
    # a folder that is no pepo project: not widened to everywhere, refused with the reason
    with pytest.raises(RpcError, match="not one of pepo's projects"):
        await d.invoke("mcp.import", {"key": found["scratch"].key})
    # Move: bridged, on in that project only, and out of Claude's file (the rest untouched)
    state = await d.invoke("mcp.import", {"key": found["notes"].key, "mode": "move"})
    notes = next(s for s in state.servers if s.name == "notes")
    assert notes.bridge and notes.workspaces.model_dump() == {
        "later": False,
        "on": ["p1"],
        "off": [],
    }
    after = json.loads(state_file.read_text())
    assert (
        after["projects"][web] == {"allowedTools": [], "mcpServers": {}}
        and after["numStartups"] == 3
    )
    assert after["projects"][other]["mcpServers"] == {"scratch": {"command": "scratch-mcp"}}
    assert after["mcpServers"]["notes"]["args"] == ["mcp", "connect", notes.id]
    assert (await d.invoke("mcp.connect", {"server": notes.id, "worktree_id": "w-p1"})).env == {
        "NOTES_KEY": "n-test-NEVER-SHOWN"
    }
    assert not (await d.invoke("mcp.connect", {"server": notes.id, "worktree_id": "w-p2"})).on
    assert "notes" not in {s.name for s in state.discovered}
    # an entry that changed since it was read is left alone
    assert local_scope.remove(state_file, other, "scratch", {"command": "something-else"}) is False


def test_oauth_helpers_never_put_a_secret_in_an_error(tmp_path):
    with pytest.raises(oauth.SignInError) as e:
        oauth.refresh(
            {"refresh_token": "rt-test-NEVER-SHOWN", "token_endpoint": "http://127.0.0.1:9/token"},
            "http://x",
        )
    assert "NEVER-SHOWN" not in str(e.value)
    assert oauth.expired({"expires_at": 10}, now=100) and not oauth.expired({"expires_at": None})
    assert Path(tmp_path).exists()


def test_bridge_never_follows_a_redirect_to_another_host(stand_in):
    """urllib would follow it with every header, the person's keys and pepo's token included."""

    class Redirect(http.server.BaseHTTPRequestHandler):
        def _go(self) -> None:
            self.send_response(302)
            self.send_header("Location", stand_in.base.replace("127.0.0.1", "localhost") + "/mcp")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST = do_DELETE = _go  # noqa: N815

        def log_message(self, *a: Any) -> None:
            pass

    front = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    threading.Thread(target=front.serve_forever, daemon=True).start()
    try:
        out = talk(
            lambda: {
                "on": True,
                "name": "docs",
                "url": f"http://127.0.0.1:{front.server_port}/mcp",
                "headers": {"Authorization": f"Bearer {ACCESS}", "X-Api-Key": "k-NEVER-SHOWN"},
            },
            LIST,
        )
        assert "redirects to another host" in out[0]["error"]["message"]
        assert stand_in.requests == []  # the other host was never asked, with or without headers
    finally:
        front.shutdown()
        front.server_close()


def test_bridge_follows_a_redirect_on_the_servers_own_address_with_the_request_as_it_was():
    """A server that moves /mcp to /mcp/ answers a POST with 307: the same request again, there.
    fetch() under orca's transport does that; urllib does not by itself (pepo.httpguard)."""
    seen: list[tuple[str, str, str | None, Any]] = []

    class Moved(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            message = json.loads(raw) if raw else None
            seen.append(("POST", self.path, self.headers.get("X-Api-Key"), message))
            if self.path == "/mcp":
                self.send_response(307)
                self.send_header("Location", "/mcp/")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif self.path == "/loop":
                self.send_response(308)
                self.send_header("Location", "/loop")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                body = json.dumps(
                    {"jsonrpc": "2.0", "id": message["id"], "result": {"tools": []}}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def do_DELETE(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Moved)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        connect = {"on": True, "name": "docs", "url": base + "/mcp", "headers": {"X-Api-Key": "k"}}
        out = talk(lambda: connect, LIST)
        assert out == [{"jsonrpc": "2.0", "id": 2, "result": {"tools": []}}]
        assert seen == [("POST", "/mcp", "k", LIST), ("POST", "/mcp/", "k", LIST)]
        # a redirect that never ends is an error for the agent, in words that do not blame a host
        out = talk(lambda: {**connect, "url": base + "/loop"}, LIST)
        assert "redirect" in out[0]["error"]["message"]
        assert "another host" not in out[0]["error"]["message"]
    finally:
        server.shutdown()
        server.server_close()


def test_sign_in_metadata_cannot_name_a_local_file(tmp_path):
    secret = tmp_path / "meta.json"
    secret.write_text(json.dumps({"authorization_endpoint": "x", "token_endpoint": "y"}))
    with pytest.raises(oauth.SignInError, match="will not open"):
        oauth._request(secret.as_uri())
    with pytest.raises(oauth.SignInError, match="will not open"):
        oauth.Pending(
            "http://127.0.0.1:9/mcp", oauth.Endpoints(authorization="javascript:1", token="t")
        )
