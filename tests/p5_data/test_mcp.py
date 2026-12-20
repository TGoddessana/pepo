"""MCP servers (docs/11 section 5): pepo's list written into each agent's own config, in that
agent's format, on temp config folders (PEPO_AGENT_HOME)."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import pytest

from pepo.contracts.rpc import RpcError
from pepo.contracts.testing import FakeDaemon
from pepo.mcp import files
from pepo.mcp.dialects import AGENTS, Server, from_entry, to_entry

CODEX_OWN = """# my codex settings
model = "gpt-5.1-codex"   # keep this comment

[mcp_servers.mine]
command = "my-server"
args = ["--flag"]

[projects."/work/app"]
trust_level = "trusted"
"""


async def daemon(tmp_path, *agents: str) -> FakeDaemon:
    """A home where the named agents are in use (their config folders exist)."""
    d = FakeDaemon.open(tmp_path)
    home = d.paths.agent_home
    home.mkdir(parents=True, exist_ok=True)
    for agent in agents:
        AGENTS[agent].user_file(d.paths).parent.mkdir(parents=True, exist_ok=True)
        if agent == "claude":
            (home / ".claude").mkdir(exist_ok=True)
    project = tmp_path / "web"
    project.mkdir()
    d.store.conn.execute(
        "INSERT INTO projects(id,name,path,created_at) VALUES('p1','acme/web',?,1)", (str(project),)
    )
    await d.setup_modules("mcp")
    return d


def claude_state(d: FakeDaemon) -> dict[str, Any]:
    return json.loads((d.paths.agent_home / ".claude.json").read_text())


def codex_text(d: FakeDaemon) -> str:
    return (d.paths.agent_home / ".codex" / "config.toml").read_text()


# ---------------------------------------------------------------- each agent's spelling


def test_every_dialect_round_trips():
    command = Server("docs", command="npx", args=["-y", "docs-mcp"], env={"TOKEN": "t"})
    http = Server(
        "linear", url="https://mcp.example.test/mcp", headers={"Authorization": "Bearer t"}
    )
    for spec in AGENTS.values():
        for server in (command, http):
            entry = to_entry(spec, server)
            assert from_entry(spec, server.name, entry) == server, (spec.id, entry)
    assert to_entry(AGENTS["claude"], command) == {
        "command": "npx",
        "args": ["-y", "docs-mcp"],
        "env": {"TOKEN": "t"},
    }
    assert to_entry(AGENTS["claude"], http) == {
        "type": "http",
        "url": "https://mcp.example.test/mcp",
        "headers": {"Authorization": "Bearer t"},
    }
    assert to_entry(AGENTS["gemini"], http) == {
        "httpUrl": "https://mcp.example.test/mcp",
        "headers": {"Authorization": "Bearer t"},
    }
    assert to_entry(AGENTS["codex"], http) == {
        "url": "https://mcp.example.test/mcp",
        "http_headers": {"Authorization": "Bearer t"},
    }
    assert to_entry(AGENTS["opencode"], command) == {
        "type": "local",
        "command": ["npx", "-y", "docs-mcp"],
        "environment": {"TOKEN": "t"},
        "enabled": True,
    }
    assert to_entry(AGENTS["opencode"], http, ("mcp", "servers")) == {
        "type": "remote",
        "url": "https://mcp.example.test/mcp",
        "headers": {"Authorization": "Bearer t"},
    }
    assert to_entry(AGENTS["droid"], command)["type"] == "stdio"
    assert to_entry(AGENTS["copilot"], command)["tools"] == ["*"]


def test_entries_pepo_cannot_carry_exactly_are_not_read_as_servers():
    claude, gemini, codex = AGENTS["claude"], AGENTS["gemini"], AGENTS["codex"]
    assert from_entry(claude, "ok", {"command": "x", "args": ["a"], "timeout": 5}) == Server(
        "ok", command="x", args=["a"]
    )
    assert from_entry(claude, "sse", {"type": "sse", "url": "https://x.test/sse"}) is None  # SSE
    assert (
        from_entry(claude, "filtered", {"command": "x", "allowedTools": ["a"]}) is None
    )  # a key pepo would drop
    assert (
        from_entry(claude, "subst", {"command": "x", "env": {"K": "${HOME}/k"}}) is None
    )  # the agent fills it in
    assert from_entry(claude, "bad name!", {"command": "x"}) is None
    assert from_entry(claude, "args", {"command": "x", "args": "not-a-list"}) is None
    assert (
        from_entry(gemini, "sse", {"url": "https://x.test/sse"}) is None
    )  # a bare url is SSE for Gemini
    assert from_entry(gemini, "env", {"command": "x", "env": {"K": "$HOME"}}) is None
    assert from_entry(
        codex, "ok", {"command": "x", "enabled": False, "startup_timeout_sec": 20}
    ) == Server("ok", command="x")
    assert from_entry(codex, "cwd", {"command": "x", "cwd": "/somewhere"}) is None
    assert from_entry(
        AGENTS["opencode"],
        "ok",
        {"type": "local", "command": ["bun", "x"], "environment": {"A": "1"}},
    ) == Server("ok", command="bun", args=["x"], env={"A": "1"})


def test_toml_text_helpers(tmp_path):
    d = FakeDaemon.open(tmp_path)
    marks = files.markers(d.paths)
    assert marks != files.markers(
        FakeDaemon.open(tmp_path / "other").paths
    )  # one tag per pepo home
    table = files.toml_table(
        "docs", {"command": 'say "hi"\\', "args": ["a\nb"], "env": {"K-1": "v", "odd key": "v"}}
    )
    parsed = tomllib.loads(table)["mcp_servers"]["docs"]
    assert parsed == {
        "command": 'say "hi"\\',
        "args": ["a\nb"],
        "env": {"K-1": "v", "odd key": "v"},
    }
    text = f'a = 1\n\n{marks[0]}\n[mcp_servers.x]\ncommand = "c"\n{marks[1]}\n'
    assert files.strip_block(text, marks) == "a = 1\n"
    assert files.strip_block(f"a = 1\n{marks[0]}\nno end", marks) == f"a = 1\n{marks[0]}\nno end"
    # taking the person's own table out exactly, sub-tables and all
    own = (
        CODEX_OWN
        + '\n[mcp_servers.mine.env]\nKEY = "v"\n\n[mcp_servers."other.one"]\ncommand = "o"\n'
    )
    out = files.remove_toml_tables(own, "mine")
    assert (
        out is not None
        and "# keep this comment" in out
        and "my-server" not in out
        and "KEY" not in out
    )
    assert tomllib.loads(out)["mcp_servers"] == {"other.one": {"command": "o"}}
    assert files.remove_toml_tables(own, "absent") is None
    # a comment line below the table is not the table's: pepo's own markers stay whole
    marked = f'[mcp_servers.mine]\ncommand = "m"\n\n{marks[0]}\n[mcp_servers.x]\ncommand = "c"\n{marks[1]}\n'
    assert (
        files.remove_toml_tables(marked, "mine")
        == f'{marks[0]}\n[mcp_servers.x]\ncommand = "c"\n{marks[1]}\n'
    )

    assert (
        files.remove_toml_tables('mcp_servers.mine.command = "inline"\n', "mine") is None
    )  # cannot be exact
    assert files.remove_toml_tables("not = [toml", "mine") is None


# ---------------------------------------------------------------- the list and the agents' files


async def test_add_writes_each_present_agent_in_its_own_format(tmp_path):
    d = await daemon(tmp_path, "claude", "codex", "gemini", "opencode", "cursor")
    home = d.paths.agent_home
    (home / ".claude.json").write_text(
        json.dumps({"theme": "dark", "mcpServers": {"own": {"command": "own-server"}}}, indent=2)
        + "\n"
    )
    (home / ".codex" / "config.toml").write_text(CODEX_OWN)
    (home / ".config" / "opencode" / "opencode.json").write_text(
        json.dumps({"$schema": "https://opencode.ai/config.json", "theme": "x"})
    )
    state = await d.invoke(
        "mcp.add",
        {
            "name": "docs",
            "command": "npx",
            "args": ["-y", "docs-mcp"],
            "env": {"DOCS_TOKEN": "secret-value"},
        },
    )
    server = state.servers[0]
    assert (server.name, server.transport, server.detail, server.env_keys, server.scope) == (
        "docs",
        "command",
        "npx -y docs-mcp",
        ["DOCS_TOKEN"],
        "user",
    )
    assert "secret-value" not in state.model_dump_json()  # values never leave the daemon
    assert {a: s for a, s in server.status.items() if s == "written"}.keys() == {
        "claude",
        "codex",
        "gemini",
        "opencode",
        "cursor",
    }
    assert (
        server.status["grok"] == "missing" and not (home / ".grok").exists()
    )  # no folders for agents not in use
    # Claude: beside the person's own server and settings
    assert claude_state(d) == {
        "theme": "dark",
        "mcpServers": {
            "own": {"command": "own-server"},
            "docs": {
                "command": "npx",
                "args": ["-y", "docs-mcp"],
                "env": {"DOCS_TOKEN": "secret-value"},
            },
        },
    }
    # Codex: a marked block at the end, every other byte as it was
    text = codex_text(d)
    marks = files.markers(d.paths)
    assert (
        text.startswith(CODEX_OWN)
        and text.count(marks[0]) == 1
        and text.rstrip().endswith(marks[1])
    )
    assert tomllib.loads(text)["mcp_servers"] == {
        "mine": {"command": "my-server", "args": ["--flag"]},
        "docs": {
            "command": "npx",
            "args": ["-y", "docs-mcp"],
            "env": {"DOCS_TOKEN": "secret-value"},
        },
    }
    assert json.loads((home / ".gemini" / "settings.json").read_text()) == {
        "mcpServers": {
            "docs": {
                "command": "npx",
                "args": ["-y", "docs-mcp"],
                "env": {"DOCS_TOKEN": "secret-value"},
            }
        }
    }
    opencode = json.loads((home / ".config" / "opencode" / "opencode.json").read_text())
    assert opencode["theme"] == "x" and opencode["mcp"]["docs"] == {
        "type": "local",
        "command": ["npx", "-y", "docs-mcp"],
        "environment": {"DOCS_TOKEN": "secret-value"},
        "enabled": True,
    }
    assert (
        json.loads((home / ".cursor" / "mcp.json").read_text())["mcpServers"]["docs"]["command"]
        == "npx"
    )
    # pepo's own files are owner-only
    assert (d.paths.mcp / "servers.json").stat().st_mode & 0o777 == 0o600 and (
        d.paths.mcp / "ledger.json"
    ).stat().st_mode & 0o777 == 0o600
    assert d.paths.mcp.stat().st_mode & 0o777 == 0o700
    assert d.events_of("mcp.changed")
    # the servers the agents already had are listed apart, pepo's own are not repeated there
    assert sorted((s.name, tuple(s.agents)) for s in state.discovered) == [
        ("mine", ("codex",)),
        ("own", ("claude",)),
    ]


async def test_edit_turn_off_and_remove_leave_the_persons_entries(tmp_path):
    d = await daemon(tmp_path, "claude", "codex", "gemini")
    home = d.paths.agent_home
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"own": {"command": "own-server"}}})
    )
    (home / ".codex" / "config.toml").write_text(CODEX_OWN)
    state = await d.invoke("mcp.add", {"name": "docs", "command": "npx", "args": ["docs-mcp"]})
    sid = state.servers[0].id
    # edit: an HTTP server now; renamed too
    state = await d.invoke(
        "mcp.update",
        {
            "id": sid,
            "name": "docs2",
            "url": "https://docs.example.test/mcp",
            "headers": {"X-Key": "k"},
        },
    )
    assert (state.servers[0].transport, state.servers[0].command, state.servers[0].header_keys) == (
        "http",
        None,
        ["X-Key"],
    )
    assert claude_state(d)["mcpServers"] == {
        "own": {"command": "own-server"},
        "docs2": {
            "type": "http",
            "url": "https://docs.example.test/mcp",
            "headers": {"X-Key": "k"},
        },
    }
    assert tomllib.loads(codex_text(d))["mcp_servers"]["docs2"] == {
        "url": "https://docs.example.test/mcp",
        "http_headers": {"X-Key": "k"},
    }
    assert "docs" not in tomllib.loads(codex_text(d))["mcp_servers"]
    assert json.loads((home / ".gemini" / "settings.json").read_text())["mcpServers"] == {
        "docs2": {"httpUrl": "https://docs.example.test/mcp", "headers": {"X-Key": "k"}}
    }
    # off for one agent: out of that agent's file only
    state = await d.invoke("mcp.update", {"id": sid, "agents_off": ["codex"]})
    assert (
        state.servers[0].status["codex"] == "off" and state.servers[0].status["claude"] == "written"
    )
    assert codex_text(d) == CODEX_OWN and "docs2" in claude_state(d)["mcpServers"]
    # switched off whole: out of every file, still in pepo's list
    state = await d.invoke("mcp.update", {"id": sid, "enabled": False})
    assert state.servers[0].enabled is False and claude_state(d)["mcpServers"] == {
        "own": {"command": "own-server"}
    }
    assert not (
        home / ".gemini" / "settings.json"
    ).exists()  # a file pepo made goes when nothing is left in it
    state = await d.invoke("mcp.update", {"id": sid, "enabled": True, "agents_off": []})
    assert "docs2" in tomllib.loads(codex_text(d))["mcp_servers"]
    # the person edited pepo's entry in Claude's file: it is theirs now, pepo leaves it
    data = claude_state(d)
    data["mcpServers"]["docs2"]["headers"]["X-Key"] = "changed-by-hand"
    (home / ".claude.json").write_text(json.dumps(data))
    state = await d.invoke("mcp.remove", {"id": sid})
    assert state.servers == [] and codex_text(d) == CODEX_OWN
    assert claude_state(d)["mcpServers"]["docs2"]["headers"]["X-Key"] == "changed-by-hand"
    assert not (home / ".gemini" / "settings.json").exists()
    assert json.loads((d.paths.mcp / "ledger.json").read_text())["files"] == {}
    with pytest.raises(RpcError, match="no longer in pepo's list"):
        await d.invoke("mcp.remove", {"id": sid})


async def test_a_name_the_person_uses_stays_theirs_and_broken_files_are_left(tmp_path):
    d = await daemon(tmp_path, "claude", "codex", "opencode", "gemini")
    home = d.paths.agent_home
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {"docs": {"command": "theirs"}}}))
    (home / ".codex" / "config.toml").write_text("this is = [not toml\n")
    (home / ".config" / "opencode" / "opencode.json").write_text(
        '{\n  // a comment\n  "theme": "x"\n}\n'
    )
    (home / ".gemini" / "settings.json").write_text(
        json.dumps({"mcpServers": ["not", "an", "object"]})
    )
    state = await d.invoke("mcp.add", {"name": "docs", "command": "ours"})
    status = state.servers[0].status
    assert (status["claude"], status["codex"], status["opencode"], status["gemini"]) == (
        "name-taken",
        "unreadable",
        "unreadable",
        "unreadable",
    )
    assert claude_state(d)["mcpServers"] == {"docs": {"command": "theirs"}}
    assert codex_text(d) == "this is = [not toml\n"
    assert "// a comment" in (home / ".config" / "opencode" / "opencode.json").read_text()
    # Claude holding its lock on its config: the write waits for the next sync
    (home / ".claude.json").write_text("{}")
    (home / ".claude.json.lock").mkdir()
    assert (await d.invoke("mcp.sync", {})).servers[0].status["claude"] == "locked"
    (home / ".claude.json.lock").rmdir()
    assert (await d.invoke("mcp.sync", {})).servers[0].status["claude"] == "written"


async def test_project_scope_writes_the_repos_own_file(tmp_path):
    d = await daemon(tmp_path, "claude", "codex", "cursor", "copilot")
    project = tmp_path / "web"
    state = await d.invoke(
        "mcp.add",
        {
            "name": "db",
            "command": "db-mcp",
            "scope": "project",
            "project_id": "p1",
            "agents": ["claude", "codex", "copilot"],
        },
    )
    server = state.servers[0]
    assert (
        server.scope == "project"
        and server.project_id == "p1"
        and set(server.agents_off) == set(AGENTS) - {"claude", "codex", "copilot"}
    )
    assert json.loads((project / ".mcp.json").read_text()) == {
        "mcpServers": {"db": {"command": "db-mcp", "args": []}}
    }
    assert tomllib.loads((project / ".codex" / "config.toml").read_text())["mcp_servers"] == {
        "db": {"command": "db-mcp", "args": []}
    }
    assert server.status["copilot"] == "no-project-file" and server.status["cursor"] == "off"
    assert not (project / ".cursor").exists() and not (d.paths.agent_home / ".claude.json").exists()
    # the same name may exist once per place
    await d.invoke("mcp.add", {"name": "db", "command": "user-db"})
    with pytest.raises(RpcError, match='already a server named "db"'):
        await d.invoke(
            "mcp.add", {"name": "DB", "command": "x", "scope": "project", "project_id": "p1"}
        )
    with pytest.raises(RpcError, match="needs one of pepo's projects"):
        await d.invoke(
            "mcp.add", {"name": "x", "command": "x", "scope": "project", "project_id": "nope"}
        )
    # the team's own entries in the repo file show up when the project is asked for
    data = json.loads((project / ".mcp.json").read_text())
    data["mcpServers"]["team"] = {"type": "http", "url": "https://team.example.test/mcp"}
    (project / ".mcp.json").write_text(json.dumps(data))
    found = (await d.invoke("mcp.list", {"project_id": "p1"})).discovered
    assert [(s.name, s.scope, s.project_id, s.transport) for s in found] == [
        ("team", "project", "p1", "http")
    ]
    assert (await d.invoke("mcp.list", {})).discovered == []
    removed = await d.invoke("mcp.remove", {"id": server.id, "project_id": "p1"})
    assert json.loads((project / ".mcp.json").read_text()) == {
        "mcpServers": {"team": {"type": "http", "url": "https://team.example.test/mcp"}}
    }
    assert not (project / ".codex" / "config.toml").exists() and len(removed.servers) == 1


async def test_validation_and_owner_only(tmp_path):
    d = await daemon(tmp_path, "claude")
    for params, message in [
        ({"name": "bad name", "command": "x"}, "server name"),
        ({"name": "x"}, "a command, or a URL"),
        ({"name": "x", "command": "c", "url": "https://x.test"}, "a command, or a URL"),
        ({"name": "x", "url": "ftp://x.test"}, "http://"),
        ({"name": "x", "command": "c", "env": {"A=B": "1"}}, "not a usable entry"),
        ({"name": "x", "command": "c", "agents": ["nope"]}, "unknown agent"),
    ]:
        with pytest.raises(RpcError, match=message):
            await d.invoke("mcp.add", params)
    for method, params in [
        ("mcp.add", {"name": "x", "command": "c"}),
        ("mcp.update", {"id": "x"}),
        ("mcp.remove", {"id": "x"}),
        ("mcp.import", {"key": "k"}),
        ("mcp.sync", {}),
    ]:
        with pytest.raises(RpcError, match="only the owner"):
            await d.invoke(method, params, caller="terminal:t1")
    assert (await d.invoke("mcp.list", {}, caller="terminal:t1")).servers == []
    # an empty list writes nothing anywhere, not even pepo's own folder
    assert not (d.paths.agent_home / ".claude.json").exists()
    assert not d.paths.mcp.exists()
    assert [a.id for a in (await d.invoke("mcp.list", {})).agents] == list(AGENTS)
    by = {a.id: a for a in (await d.invoke("mcp.list", {})).agents}
    assert (
        by["claude"].present is True
        and by["codex"].present is False
        and by["codex"].format == "toml"
    )
    assert by["claude"].project_file == ".mcp.json" and by["copilot"].project_file is None


# ---------------------------------------------------------------- servers the agents already have


async def test_discovered_servers_merge_across_agents_and_import(tmp_path):
    d = await daemon(tmp_path, "claude", "codex", "cursor")
    home = d.paths.agent_home
    same = {"command": "npx", "args": ["shared-mcp"]}
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "shared": same,
                    "sse": {"type": "sse", "url": "https://x.test/sse"},
                    "off": {"command": "c", "disabled": True},
                }
            }
        )
    )
    (home / ".cursor" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"shared": same, "other": {"command": "different"}}})
    )
    (home / ".codex" / "config.toml").write_text(
        'model = "m"\n\n[mcp_servers.shared]\ncommand = "npx"\nargs = ["shared-mcp"]\n\n[mcp_servers.shared.env]\n'
    )
    found = {s.name: s for s in (await d.invoke("mcp.list", {})).discovered}
    assert (
        sorted(found["shared"].agents) == ["claude", "codex", "cursor"]
        and len(found["shared"].files) == 3
    )
    assert (
        found["sse"].importable is False
        and found["sse"].transport == "http"
        and found["sse"].detail == "https://x.test/sse"
    )
    assert found["off"].disabled is True and found["other"].agents == ["cursor"]
    with pytest.raises(RpcError, match="cannot carry this server over exactly"):
        await d.invoke("mcp.import", {"key": found["sse"].key})
    with pytest.raises(RpcError, match="no longer in the agents' configs"):
        await d.invoke("mcp.import", {"key": "0000"})
    # copy: pepo's list has it; the agents keep their own entry, so the name is theirs there
    state = await d.invoke("mcp.import", {"key": found["other"].key})
    other = next(s for s in state.servers if s.name == "other")
    assert other.status["cursor"] == "name-taken" and other.status["claude"] == "written"
    assert json.loads((home / ".cursor" / "mcp.json").read_text())["mcpServers"]["other"] == {
        "command": "different"
    }
    assert claude_state(d)["mcpServers"]["other"] == {"command": "different", "args": []}
    # move: out of the agents' own configs, then written back as pepo's in every agent
    state = await d.invoke("mcp.import", {"key": found["shared"].key, "mode": "move"})
    shared = next(s for s in state.servers if s.name == "shared")
    assert {a for a, st in shared.status.items() if st == "written"} == {
        "claude",
        "codex",
        "cursor",
    }
    text = codex_text(d)
    marks = files.markers(d.paths)
    assert text.startswith('model = "m"\n') and text.index("[mcp_servers.shared]") > text.index(
        marks[0]
    )
    assert "shared" not in [s.name for s in state.discovered]
    assert (
        text.count(marks[0]) == 1 and text.count(marks[1]) == 1
    )  # the move left pepo's block whole
    assert text.count("[mcp_servers.shared]") == 1 and "[mcp_servers.shared.env]" not in text
    # removing it from pepo's list now removes it everywhere
    await d.invoke("mcp.remove", {"id": shared.id})
    assert "shared" not in claude_state(d)["mcpServers"] and "shared" not in codex_text(d)
    assert "shared" not in json.loads((home / ".cursor" / "mcp.json").read_text())["mcpServers"]


async def test_sync_at_start_only_when_pepo_has_servers(tmp_path):
    d = await daemon(tmp_path, "claude")
    assert d.service("mcp").has_servers() is False
    await d.invoke("mcp.add", {"name": "docs", "command": "c"})
    # the person deleted pepo's entry by hand; a new daemon puts it back at start
    (d.paths.agent_home / ".claude.json").write_text("{}")
    again = FakeDaemon.open(tmp_path)
    await again.setup_modules("mcp")
    svc = again.service("mcp")
    assert svc.has_servers() is True
    await svc._task
    assert json.loads((d.paths.agent_home / ".claude.json").read_text()) == {
        "mcpServers": {"docs": {"command": "c", "args": []}}
    }
    assert Path(svc.store_path).exists()


async def test_the_persons_file_keeps_one_earlier_version_and_pepos_own_file_none(tmp_path):
    """orca keeps a rolling .bak beside an agent config it changes (agent-config-file-write.ts)."""
    d = await daemon(tmp_path, "claude", "codex", "cursor")
    home = d.paths.agent_home
    claude_before = json.dumps({"theme": "dark"}, indent=2) + "\n"
    (home / ".claude.json").write_text(claude_before)
    (home / ".claude.json").chmod(0o600)
    (home / ".codex" / "config.toml").write_text(CODEX_OWN)
    state = await d.invoke("mcp.add", {"name": "docs", "command": "npx", "args": ["docs-mcp"]})
    # the person's files: the version before pepo's change is beside them, as private as they are
    assert (home / ".claude.json.bak").read_text() == claude_before
    assert (home / ".claude.json.bak").stat().st_mode & 0o777 == 0o600
    assert (home / ".codex" / "config.toml.bak").read_text() == CODEX_OWN
    # a file pepo made itself (Cursor had none): no backup, and nothing left when pepo's entry goes
    cursor = AGENTS["cursor"].user_file(d.paths)
    assert cursor.exists()
    await d.invoke("mcp.add", {"name": "more", "command": "more-mcp"})
    assert not cursor.with_name(cursor.name + ".bak").exists()
    for server in (await d.invoke("mcp.list", {})).servers:
        await d.invoke("mcp.remove", {"id": server.id})
    assert state.servers and not cursor.exists()
    assert [p.name for p in cursor.parent.iterdir()] == []
    assert json.loads((home / ".claude.json").read_text()) == {"theme": "dark"}
    assert (home / ".codex" / "config.toml").read_text() == CODEX_OWN
    # a backup path that is a link is never written through: the file is left as it is
    (home / ".claude.json.bak").unlink()
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_text("not a backup")
    (home / ".claude.json.bak").symlink_to(elsewhere)
    await d.invoke("mcp.add", {"name": "again", "command": "again-mcp"})
    assert json.loads((home / ".claude.json").read_text()) == {"theme": "dark"}
    assert elsewhere.read_text() == "not a backup"
