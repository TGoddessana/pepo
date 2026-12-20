"""`pepo usage | sessions | search | account | mcp` against a real in-process daemon: the CLI
process, the socket, the handlers and the files, end to end. Everything lives under tmp_path;
the "agents" are synthetic records and a stand-in login script."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
import tomllib
from pathlib import Path

from pepo.daemon.testing import running_daemon
from pepo.settings import update_settings

from . import fixtures as fx

PEPO = [sys.executable, "-m", "pepo.cli.main"]
MODULES = ["store", "accounts", "usage", "sessions", "mcp"]
NOW = int(time.time() * 1000)
HOUR = 3_600_000
CODEX_ID = "0199cccc-0000-7000-8000-00000000000b"

FAKE_LOGIN = """#!/bin/sh
# stands in for `claude auth login` / `codex login`: leaves what the real one leaves
if [ -n "$CLAUDE_CONFIG_DIR" ]; then
  printf '%s' '{"oauthAccount": {"emailAddress": "work@example.test", "organizationName": "Work Inc", "organizationUuid": "org-1"}}' > "$CLAUDE_CONFIG_DIR/.claude.json"
  exit 0
fi
exit 7
"""


async def pepo(*args: str, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    base = {k: v for k, v in os.environ.items() if k not in ("PEPO_CALLER", "PEPO_CALLER_TOKEN")}
    proc = await asyncio.create_subprocess_exec(
        *PEPO, *args, env={**base, **(env or {})},
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    out, err = await asyncio.wait_for(proc.communicate(), 60)
    return proc.returncode or 0, out.decode(), err.decode()


async def ok(*args: str, env: dict[str, str] | None = None) -> str:
    code, out, err = await pepo(*args, env=env)
    assert code == 0, (args, out, err)
    return out


async def test_usage_cli(tmp_path):
    async with running_daemon(tmp_path, modules=MODULES) as (daemon, _sock):
        home = daemon.paths.agent_home
        # the clock is read here, not when the file was imported: in the whole suite that is
        # minutes earlier, and the "resets in" below counts minutes
        now = int(time.time() * 1000)
        fx.claude_session(home / ".claude", "s1", "/work/app", now - HOUR, [("a", "b"), ("c", "d")])
        fx.codex_session(
            home / ".codex",
            CODEX_ID,
            "/work/api",
            now - HOUR,
            [("a", "b")],
            limits={
                "primary": {"used_percent": 61, "window_minutes": 300, "resets_in_seconds": 5400},
                "plan_type": "plus",
            },
        )
        assert "Usage tracking is off" in await ok("usage")
        assert await ok("usage", "enable", "claude") == "Claude usage tracking: Enabled\n"
        await ok("usage", "enable", "codex")
        out = await ok("usage", "--by", "model")
        assert "Usage Overview  All providers  Range 30d  Scope all" in out
        assert "Sessions / Turns          2 / 3" in out and "Est. API-equivalent cost" in out
        assert (
            "By model" in out
            and "Claude  claude-sonnet-4-5-20250929" in out
            and "Codex  gpt-5.1-codex" in out
        )
        out = await ok("usage", "show", "--provider", "claude", "--by", "project", "--range", "7d")
        assert "By project" in out and "app" in out and "api" not in out
        assert "Recent sessions" in await ok("usage", "--no-refresh")
        data = json.loads(await ok("usage", "--json", "--provider", "codex"))
        assert data["summary"]["turns"] == 1 and data["summary"]["input_tokens"] == 1000
        assert "Start your first agent to begin tracking" in await ok("usage", "stats")
        out = await ok("usage", "limits")
        assert "Codex  System default  (plus)" in out
        # 90 minutes from a record written an hour ago
        assert re.search(r"5h   \[######\.{4}\] 61%  resets in (29|30)m", out), out
        assert "Updated" in await ok("usage", "refresh", "--force")
        assert await ok("usage", "disable", "codex") == "Codex usage tracking: Off\n"
        # an agent pepo launched cannot switch tracking
        code, _out, err = await pepo(
            "usage", "enable", "codex", env={"PEPO_CALLER": "terminal:t1", "PEPO_CALLER_TOKEN": "x"}
        )
        assert code != 0


async def test_sessions_cli(tmp_path):
    async with running_daemon(tmp_path, modules=MODULES) as (daemon, _sock):
        home = daemon.paths.agent_home
        wt = tmp_path / "ws" / "fix"
        wt.mkdir(parents=True)
        conn = daemon.store.conn
        conn.execute(
            "INSERT INTO projects(id,name,path,created_at) VALUES('p1','acme/web',?,1)",
            (str(tmp_path / "web"),),
        )
        conn.execute(
            "INSERT INTO worktrees(id,project_id,name,path,branch,created_at) VALUES('w1','p1','fix',?,'fix',1)",
            (str(wt),),
        )
        fx.claude_session(
            home / ".claude",
            "aaaa-1",
            str(wt),
            NOW - 2 * HOUR,
            [("fix the login timeout", "Raised the loginTimeout to 30 seconds.")],
        )
        fx.codex_session(
            home / ".codex",
            CODEX_ID,
            "/other/place",
            NOW - HOUR,
            [("why does the importer crash", "It divides by zero.")],
        )
        out = await ok("sessions")
        lines = out.splitlines()
        assert lines[0].startswith(f"codex:{CODEX_ID}  Codex") and lines[0].endswith(
            "place  why does the importer crash"
        )
        assert (
            lines[1].startswith("claude:aaaa-1  Claude")
            and "acme/web  fix the login timeout" in lines[1]
        )
        assert (await ok("sessions", "list", "--project", "p1")).count("\n") == 1
        assert "importer" in await ok("sessions", "--query", "path:/other")
        code, out, _err = await pepo("search", "timeout")
        assert code == 1 and "Search inside sessions is off" in out
        assert "Search inside sessions: Off  (2 sessions listed)" in await ok("sessions", "index")
        out = await ok("sessions", "index", "on")
        assert "Search inside sessions: On  2 of 2 sessions, 4 messages, all history" in out
        out = await ok("search", "login", "timeout")
        assert (
            "claude:aaaa-1" in out
            and "«login» «timeout»" in out
            and "Next: pepo sessions show" in out
        )
        assert "No sessions match." in await ok("sessions", "search", "zebra")
        assert f"codex:{CODEX_ID}" in await ok(
            "sessions", "search", "divides", "--agent", "codex", "--sort", "newest"
        )
        out = await ok("sessions", "show", "claude:aaaa-1")
        assert out.startswith("fix the login timeout\n") and "Resume: claude --resume aaaa-1" in out
        assert (
            "[0] user\nfix the login timeout" in out
            and "[1] assistant\nRaised the loginTimeout" in out
        )
        assert json.loads(await ok("sessions", "show", "aaaa-1", "--json"))["total"] == 2
        assert "last 7 days" in await ok("sessions", "index", "--days", "7")
        assert "Search turned off and search data cleared" in await ok("sessions", "index", "clear")
        # resume needs agents and terminals, which this daemon does not run: said plainly
        code, _out, err = await pepo("sessions", "resume", "claude:aaaa-1")
        assert code == 2 and "not running" in err
        code, _out, err = await pepo("sessions", "resume", f"codex:{CODEX_ID}")
        assert code == 2 and "not a pepo workspace" in err and f"codex resume {CODEX_ID}" in err


async def test_account_cli(tmp_path):
    async with running_daemon(tmp_path, modules=MODULES) as (daemon, _sock):
        login = tmp_path / "fake-login"
        login.write_text(FAKE_LOGIN)
        login.chmod(0o755)
        update_settings(
            daemon.paths, {"agent_cmd_overrides": {"claude": str(login), "codex": str(login)}}
        )
        out = await ok("account")
        assert out.splitlines()[:2] == ["Claude", "  * System default  not signed in"]
        code, out, err = await pepo("account", "add", "claude")
        assert code == 0, err
        assert (
            out.startswith("Added work@example.test  ")
            and "Next: pepo account select claude" in out
        )
        assert "auth login --claudeai" in err and "CLAUDE_CONFIG_DIR=" in err
        account = json.loads(await ok("accounts", "list", "--json"))["providers"][0]["accounts"][0]
        assert account["email"] == "work@example.test" and account["home"].startswith(
            str(daemon.paths.accounts)
        )
        # a login that fails adds nothing and leaves no folder
        code, _out, err = await pepo("account", "add", "codex")
        assert code == 2 and "ended with 7" in err
        assert not (daemon.paths.accounts / "codex").exists() or not any(
            (daemon.paths.accounts / "codex").iterdir()
        )
        # the two-step way, for a login that has to run somewhere else
        out = await ok("account", "add", "codex", "--print")
        assert "CODEX_HOME=" in out and "login" in out
        pending = out.strip().splitlines()[-1].split()[-1]
        code, _out, err = await pepo("account", "finish", "codex", pending)
        assert code == 2 and "has not finished signing in" in err
        fx.codex_auth(
            daemon.paths.accounts / "codex" / pending / "home", "team@example.test", plan="team"
        )
        assert "Added team@example.test" in await ok("account", "finish", "codex", pending)
        # select by email, by the start of the id, back to default
        assert (
            await ok("account", "select", "claude", "work@example.test")
            == "New claude agents use work@example.test\n"
        )
        assert "  * work@example.test" in await ok("account", "list")
        await ok("account", "rename", "claude", account["id"][:8], "Work laptop")
        out = await ok("account")
        assert f"  * Work laptop  {account['id'][:8]}  work@example.test  Work Inc" in out
        assert (
            await ok("account", "select", "claude", "default", "--keep")
            == "New claude agents use System default\n"
        )
        assert "Every session is on the selected account." in await ok(
            "account", "sessions", "claude"
        )
        code, _out, err = await pepo("account", "select", "claude", "nobody")
        assert code == 2 and "is not an account" in err
        code, _out, err = await pepo("account", "rm", "claude", "default")
        assert code == 2 and "your own sign-in" in err
        assert "Removed the account and its folder." in await ok(
            "account", "rm", "claude", "Work laptop"
        )
        assert not (daemon.paths.accounts / "claude" / account["id"]).exists()
        # an agent pepo launched cannot touch accounts
        code, _out, err = await pepo(
            "account",
            "select",
            "codex",
            "team@example.test",
            env={"PEPO_CALLER": "terminal:t1", "PEPO_CALLER_TOKEN": "x"},
        )
        assert code != 0


async def test_mcp_cli(tmp_path):
    async with running_daemon(tmp_path, modules=MODULES) as (daemon, _sock):
        home = daemon.paths.agent_home
        (home / ".claude").mkdir(parents=True)
        (home / ".codex").mkdir()
        (home / ".codex" / "config.toml").write_text('[mcp_servers.mine]\ncommand = "my-server"\n')
        project = tmp_path / "web"
        project.mkdir()
        daemon.store.conn.execute(
            "INSERT INTO projects(id,name,path,created_at) VALUES('p1','acme/web',?,1)",
            (str(project),),
        )
        assert "No MCP servers in pepo's list yet" in await ok("mcp")
        out = await ok(
            "mcp",
            "add",
            "docs",
            "--env",
            "DOCS_TOKEN=secret-value",
            "--",
            "npx",
            "-y",
            "docs-mcp",
            "--verbose",
        )
        assert out.splitlines()[:3] == [
            "docs  npx -y docs-mcp --verbose  [user]",
            "  on: claude, codex",
            "  keys: DOCS_TOKEN",
        ]
        assert "secret-value" not in out
        claude = json.loads((home / ".claude.json").read_text())
        assert claude["mcpServers"]["docs"] == {
            "command": "npx",
            "args": ["-y", "docs-mcp", "--verbose"],
            "env": {"DOCS_TOKEN": "secret-value"},
        }
        assert (
            tomllib.loads((home / ".codex" / "config.toml").read_text())["mcp_servers"]["docs"][
                "command"
            ]
            == "npx"
        )
        out = await ok(
            "mcp",
            "add",
            "linear",
            "--url",
            "https://mcp.example.test/mcp",
            "--header",
            "Authorization=Bearer t",
            "--agent",
            "claude",
        )
        assert "linear  https://mcp.example.test/mcp  [user]" in out and "  on: claude" in out
        out = await ok("mcp", "list")
        assert "In your agents' own configs" in out and "mine  my-server  codex" in out
        assert "secret-value" not in out and "Bearer t" not in out
        assert "secret-value" not in await ok("mcp", "list", "--json")
        out = await ok("mcp", "disable", "docs", "--agent", "codex")
        assert "  on: claude\n" in out and "codex: off" in out
        assert (
            "docs"
            not in tomllib.loads((home / ".codex" / "config.toml").read_text())["mcp_servers"]
        )
        await ok("mcp", "enable", "docs", "--agent", "codex")
        assert "docs  npx -y docs-mcp --verbose  [user]  off" in await ok("mcp", "disable", "docs")
        assert "docs" not in json.loads((home / ".claude.json").read_text())["mcpServers"]
        await ok("mcp", "enable", "docs")
        out = await ok("mcp", "edit", "docs", "--name", "docs2", "--", "uvx", "docs-mcp")
        assert out.startswith("docs2  uvx docs-mcp  [user]")
        assert "docs2" in json.loads((home / ".claude.json").read_text())["mcpServers"]
        out = await ok("mcp", "import", "mine", "--move")
        assert out.startswith("mine  my-server  [user]") and "  on: claude, codex" in out
        out = await ok("mcp", "add", "db", "--project", "p1", "--", "db-mcp")
        assert (
            "db  db-mcp  [project]" in out
            and json.loads((project / ".mcp.json").read_text())["mcpServers"]["db"]["command"]
            == "db-mcp"
        )
        assert "Removed docs2" in await ok("mcp", "rm", "docs2")
        assert "docs2" not in (home / ".codex" / "config.toml").read_text()
        assert "db  db-mcp  [project]" in await ok("mcp", "sync")
        code, _out, err = await pepo("mcp", "add", "bad name", "--", "x")
        assert code == 2 and "server name" in err
        code, _out, err = await pepo("mcp", "rm", "nope")
        assert code == 2 and "is not in pepo's list" in err
        assert Path(daemon.paths.mcp / "servers.json").stat().st_mode & 0o777 == 0o600
