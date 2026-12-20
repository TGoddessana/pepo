"""Round 2 through the real CLI: `pepo sessions delete | subagents`, `pepo usage polling | limits
--refresh`, `pepo account auto | order | pause`, `pepo mcp catalog | add --catalog | workspaces`,
and `pepo mcp connect` run as the process an agent would start, against a real in-process daemon
and stand-in providers. Everything lives under tmp_path."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

from pepo.daemon.testing import running_daemon

from . import agent_fixtures as af
from . import fixtures as fx
from .test_cli_daemon import MODULES, ok, pepo
from .test_mcp_r2 import ACCESS, INIT, LIST, StandIn
from .test_usage_r2 import Provider

NOW = int(time.time() * 1000)


async def test_sessions_of_other_agents_subagents_and_delete(tmp_path):
    async with running_daemon(tmp_path, modules=MODULES) as (daemon, _sock):
        home = daemon.paths.agent_home
        af.rovo(home)
        af.kimi(home)
        parent = fx.claude_session(
            home / ".claude", "pppp-1", "/Users/me/acme/web", NOW - 9000, [("plan it", "ok")]
        )
        sub = parent.parent / "pppp-1" / "subagents"
        sub.mkdir(parents=True)
        (sub / "agent-a1.jsonl").write_text(
            json.dumps(
                fx.claude_user("a1", "/Users/me/acme/web", NOW - 8000, "audit the changelog")
            )
            + "\n"
        )
        listed = await ok("sessions", "list")
        assert "Rovo Dev" in listed and "Kimi" in listed and "Rovo board sync" in listed
        assert "Rovo board sync" in await ok("sessions", "list", "--agent", "rovo")
        subs = await ok("sessions", "subagents", "claude:pppp-1")
        assert "a1" in subs and "audit the changelog" in subs and "[running]" in subs
        shown = await ok("sessions", "show", "claude:pppp-1", "--subagent", "a1")
        assert "audit the changelog" in shown and "Resume:" not in shown
        # delete asks first (no terminal here: the answer is no), --yes deletes to the Trash
        code, out, _err = await pepo(
            "sessions", "delete", "rovo:20f00001-0000-4000-8000-00000000000f"
        )
        assert code == 1 and "Not deleted." in out and (home / ".rovodev" / "sessions").is_dir()
        out = await ok("sessions", "delete", "rovo:20f00001-0000-4000-8000-00000000000f", "--yes")
        assert "moved to the Trash" in out and not any((home / ".rovodev" / "sessions").iterdir())
        code, out, _err = await pepo("sessions", "delete", "kimi:session_c1a10001", "--yes")
        assert code == 1 and "cannot delete this agent's sessions" in out
        assert "Rovo" not in await ok("sessions", "list")


async def test_usage_polling_and_limits_refresh(tmp_path, monkeypatch):
    stand_in = Provider()
    monkeypatch.setenv("PEPO_CLAUDE_USAGE_URL", stand_in.base + "/api/oauth/usage")
    monkeypatch.setenv("PEPO_CODEX_USAGE_URL", stand_in.base + "/backend-api/wham/usage")
    try:
        async with running_daemon(tmp_path, modules=MODULES) as (daemon, _sock):
            home = daemon.paths.agent_home
            (home / ".claude").mkdir(parents=True)
            (home / ".claude" / ".credentials.json").write_text(
                json.dumps({"claudeAiOauth": {"accessToken": "sk-test-NEVER-SHOWN", "subscriptionType": "pro",
                                              "expiresAt": NOW + 3_600_000}})
            )  # fmt: skip
            stand_in.answers["/api/oauth/usage"] = (
                200,
                {"five_hour": {"utilization": 41, "resets_at": NOW // 1000 + 3600}},
                {},
            )
            out = await ok("usage", "polling")
            assert (
                "Claude usage polling: On" in out
                and "Asked every 15 minutes: Claude, Codex, Grok" in out
            )
            out = await ok("usage", "limits", "--refresh")
            assert (
                "Claude  System default  (pro)" in out
                and "41%" in out
                and "asked with your sign-in" in out
            )
            assert "NEVER-SHOWN" not in out
            assert "Claude usage polling: Off" in await ok("usage", "polling", "off")
            sent = len(stand_in.requests)
            await ok("usage", "limits", "--refresh", "--provider", "claude")
            assert len(stand_in.requests) == sent  # off: Claude is not asked
            log = daemon.paths.home / "daemon.log"
            assert not log.exists() or "NEVER-SHOWN" not in log.read_text()
    finally:
        stand_in.close()


async def test_account_auto_order_and_pause(tmp_path):
    async with running_daemon(tmp_path, modules=MODULES) as (daemon, _sock):
        home = daemon.paths.agent_home
        (home / ".grok").mkdir(parents=True)
        (home / ".grok" / "auth.json").write_text(
            json.dumps(
                {"https://auth.x.ai": {"key": "x-test-NEVER-SHOWN", "email": "g@example.test"}}
            )
        )
        ids = []
        for email in ("a@example.test", "b@example.test"):
            out = await ok("account", "add", "claude", "--print")
            account = out.split("pepo account finish claude ")[1].split()[0]
            fx.claude_login(Path(daemon.paths.accounts / "claude" / account / "home"), email)
            await ok("account", "finish", "claude", account)
            ids.append(account)
        listed = await ok("account", "list")
        assert "OpenCode" in listed and "Devin" in listed
        assert "Signed in on this computer" in listed and "Grok  g@example.test" in listed
        assert "Switch accounts automatically: Off" in listed and "NEVER-SHOWN" not in listed
        assert "Switch accounts automatically: On" in await ok("account", "auto", "on")
        assert (await ok("account", "order", "claude", "b@example.test")).split() == [
            "b@example.test",
            "a@example.test",
        ]
        assert "b@example.test" in await ok("account", "pause", "claude", "b@example.test")
        assert "Paused" in await ok("account", "list")
        assert "Paused" not in await ok("account", "unpause", "claude", "b@example.test")
        out = await ok("account", "add", "opencode", "--print")
        assert "XDG_DATA_HOME=" in out and "opencode auth login" in out


async def test_mcp_catalog_bridge_and_workspaces(tmp_path):
    stand_in = StandIn()
    stand_in.valid = set()  # this stand-in asks for no sign-in
    try:
        async with running_daemon(tmp_path, modules=MODULES) as (daemon, _sock):
            home = daemon.paths.agent_home
            (home / ".claude").mkdir(parents=True)
            (home / ".claude.json").write_text("{}\n")
            cat = await ok("mcp", "catalog")
            assert (
                "Sentry" in cat
                and "sign in with pepo" in cat
                and "needs --header Authorization" in cat
            )
            out = await ok("mcp", "add", "sentry", "--catalog", "sentry")
            assert (
                "through pepo" in out
                and "Not signed in" in out
                and "Next: pepo mcp signin sentry" in out
            )
            assert "added" in await ok("mcp", "catalog")
            # a bridged HTTP server with a header pepo keeps
            await ok(
                "mcp",
                "add",
                "tracker",
                "--url",
                stand_in.base + "/mcp",
                "--header",
                "X-Key=k-1",
                "--bridge",
            )
            state = json.loads(await ok("mcp", "list", "--json"))
            tracker = next(s for s in state["servers"] if s["name"] == "tracker")
            entry = json.loads((home / ".claude.json").read_text())["mcpServers"]["tracker"]
            assert entry["args"] == ["mcp", "connect", tracker["id"]] and "k-1" not in json.dumps(
                entry
            )
            # the bridge as the process an agent starts: stdin in, the server's answers out
            env = {
                k: v for k, v in os.environ.items() if k not in ("PEPO_CALLER", "PEPO_CALLER_TOKEN")
            }
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "pepo.cli.main", "mcp", "connect", tracker["id"], env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )  # fmt: skip
            feed = "".join(json.dumps(m) + "\n" for m in (INIT, LIST)).encode()
            out_b, err_b = await asyncio.wait_for(proc.communicate(feed), 30)
            answers = [json.loads(line) for line in out_b.splitlines()]
            assert proc.returncode == 0 and err_b == b"", err_b
            assert answers[0]["result"]["serverInfo"]["name"] == "stand-in"
            assert answers[1]["result"]["tools"][0]["name"] == "echo"
            sent = [r for r in stand_in.requests if r[0] == "POST" and r[1] == "/mcp"]
            assert (
                sent[0][2]["x-key"] == "k-1"
            )  # the header came from pepo, not from the agent's file
            # workspaces: off everywhere but one project -> an agent elsewhere gets an empty server
            daemon.store.conn.execute(
                "INSERT INTO projects(id,name,path,created_at) VALUES('p1','web',?,1)",
                (str(tmp_path / "web"),),
            )
            out = await ok("mcp", "workspaces", "tracker", "--only", "p1")
            assert "workspaces: only p1" in out
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "pepo.cli.main", "mcp", "connect", "tracker", env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )  # fmt: skip
            out_b, _err = await asyncio.wait_for(
                proc.communicate(json.dumps(LIST).encode() + b"\n"), 30
            )
            assert json.loads(out_b.splitlines()[0])["result"] == {"tools": []}
            assert ACCESS not in (home / ".claude.json").read_text()
    finally:
        stand_in.close()
