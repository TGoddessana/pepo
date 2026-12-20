"""The whole daemon with the P5 data services in it: a stand-in `claude` on a real PTY gets the
selected account's folder and the usage status line, its status line reaches usage.limits through
the real script and socket, and an account switch restarts the idle agent with --resume.

The stand-in only records how it was started; no real agent, account or sign-in is involved."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import time
from pathlib import Path
from typing import Any

from pepo.client import AsyncClient
from pepo.contracts import rpc
from pepo.contracts.ids import now_ms
from pepo.daemon.testing import running_daemon
from pepo.settings import update_settings

from . import fixtures as fx

STUB = """#!/bin/sh
# stands in for claude: writes how it was started, then waits like an idle agent
out="{log}/start-$$.json"
{python} - "$@" > "$out.tmp" <<'PY'
import json, os, sys
print(json.dumps({{"argv": sys.argv[1:], "config_dir": os.environ.get("CLAUDE_CONFIG_DIR"),
                  "account": os.environ.get("PEPO_ACCOUNT"), "session": os.environ.get("PEPO_AGENT_SESSION_ID"),
                  "sign_in_vars": sorted(k for k in os.environ if k in ("ANTHROPIC_API_KEY", "PEPO_ENV_REMOVE"))}}))
PY
mv "$out.tmp" "$out"
exec sleep 600
"""


async def wait_until(check: Any, timeout: float = 15.0) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = check()
        if found:
            return found
        await asyncio.sleep(0.05)
    raise AssertionError("not reached")


def starts(log: Path) -> dict[str, dict[str, Any]]:
    out = {}
    for f in sorted(log.glob("start-*.json")):
        data = json.loads(f.read_text())
        out[data["session"]] = data
    return out


async def test_account_reaches_a_real_launch_and_a_switch_resumes_it(tmp_path, monkeypatch):
    import sys

    # a sign-in variable in the shell pepo was started from (a made-up value)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-NEVER-SHOWN")
    log = tmp_path / "starts"
    log.mkdir()
    stub = tmp_path / "claude-stub"
    stub.write_text(STUB.format(log=log, python=shlex.quote(sys.executable)))
    stub.chmod(0o755)
    async with running_daemon(tmp_path) as (daemon, sock):
        assert {"accounts", "usage", "sessions", "mcp"} <= set(daemon.services)
        update_settings(
            daemon.paths,
            {"agent_cmd_overrides": {"claude": str(stub)}, "agent_workspace_trust": False},
        )
        wt = tmp_path / "wt"
        wt.mkdir()
        with daemon.store.tx() as conn:
            conn.execute(
                "INSERT INTO projects(id,name,path,created_at) VALUES('prj_1','demo',?,?)",
                (str(tmp_path / "repo"), now_ms()),
            )
            conn.execute(
                "INSERT INTO worktrees(id,project_id,name,path,branch,created_at) VALUES('wt_1','prj_1','wt',?,'wt',?)",
                (str(wt), now_ms()),
            )
        client = await AsyncClient(socket_path=sock, client="tui").connect()
        try:
            hello = await client.call("system.hello", {"client": "tui"})
            assert hello["contract_version"] == rpc.CONTRACT_VERSION

            # 1. System default: pepo adds no folder; the usage status line rides in --settings
            first = await client.call(
                "agent.launch", {"worktree_id": "wt_1", "agent": "claude", "prompt": None}
            )
            started = await wait_until(lambda: starts(log).get(first["id"]))
            assert started["config_dir"] is None and started["account"] is None
            # System default takes nothing away: the variable is what that agent signs in with
            assert started["sign_in_vars"] == ["ANTHROPIC_API_KEY"]
            settings = json.loads(started["argv"][started["argv"].index("--settings") + 1])
            command = settings["statusLine"]["command"]
            assert settings["statusLine"]["type"] == "command" and "hooks" in settings
            assert (
                started["argv"][started["argv"].index("--session-id") + 1]
                == first["provider_session_id"]
            )

            # 2. the status line command itself: Claude's payload reaches usage.limits
            payload = json.dumps(
                {
                    "session_id": first["provider_session_id"],
                    "rate_limits": {
                        "five_hour": {"used_percentage": 33, "resets_at": int(time.time()) + 3600}
                    },
                }
            )
            proc = await asyncio.create_subprocess_shell(
                command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                env={**os.environ, "PEPO_SOCKET": str(sock), "PEPO_AGENT_SESSION_ID": first["id"]},
            )  # fmt: skip
            out, _ = await asyncio.wait_for(proc.communicate(payload.encode()), 20)
            assert proc.returncode == 0 and out == b""  # it prints nothing: no status line is drawn

            async def claude_limits() -> Any:
                state = await client.call("usage.limits", {})
                return [p for p in state["limits"] if p["provider"] == "claude"]

            deadline = time.monotonic() + 20
            limits: list[Any] = []
            while not limits and time.monotonic() < deadline:
                limits = await claude_limits()
                await asyncio.sleep(0.1)
            assert limits and limits[0]["account_id"] is None
            assert [(w["name"], w["used_percent"]) for w in limits[0]["windows"]] == [
                ("session", 33.0)
            ]

            # 3. an account: added through the same RPCs the TUI and CLI use, with a synthetic login
            sign_in = await client.call("accounts.add", {"provider": "claude"})
            fx.claude_login(Path(sign_in["home"]), "work@example.test")
            await client.call(
                "accounts.finish", {"provider": "claude", "account_id": sign_in["account_id"]}
            )
            # the agent sits idle after a turn (its hooks would say so; the stand-in has none)
            daemon.store.conn.execute(
                "UPDATE agent_sessions SET state='done' WHERE id=?", (first["id"],)
            )
            sessions = await client.call("accounts.sessions", {"provider": "claude"})
            assert sessions["sessions"] == []  # still on the selected account (System default)

            # 4. switch: the idle agent is stopped and started again on the account, same conversation
            res = await client.call(
                "accounts.select", {"provider": "claude", "account_id": sign_in["account_id"]}
            )
            assert len(res["restarted"]) == 1 and res["held"] == []
            again = await wait_until(lambda: starts(log).get(res["restarted"][0]))
            assert again["config_dir"] == sign_in["home"]
            assert again["account"] == f"claude:{sign_in['account_id']}"
            # on a managed account the terminal starts without the variable (the launch
            # environment's remove list, pepo.contracts.launchenv), and without the list itself
            assert again["sign_in_vars"] == []
            assert (
                again["argv"][again["argv"].index("--resume") + 1] == first["provider_session_id"]
            )
            assert "--session-id" not in again["argv"]
            agents = (await client.call("agent.list", {"include_ended": True}))["agents"]
            by_id = {a["id"]: a for a in agents}
            assert (
                by_id[first["id"]]["ended_at"] is not None
                and by_id[res["restarted"][0]]["ended_at"] is None
            )
            # history is shared: the account's folder links to the person's own projects folder
            assert os.path.realpath(Path(sign_in["home"]) / "projects") == os.path.realpath(
                daemon.paths.agent_home / ".claude" / "projects"
            )
            # a new launch gets the account too; back on System default it gets nothing again
            third = await client.call(
                "agent.launch", {"worktree_id": "wt_1", "agent": "claude", "prompt": None}
            )
            assert (await wait_until(lambda: starts(log).get(third["id"])))[
                "config_dir"
            ] == sign_in["home"]
            await client.call(
                "accounts.select", {"provider": "claude", "account_id": None, "running": "keep"}
            )
            fourth = await client.call(
                "agent.launch", {"worktree_id": "wt_1", "agent": "claude", "prompt": None}
            )
            back = await wait_until(lambda: starts(log).get(fourth["id"]))
            assert back["config_dir"] is None and back["sign_in_vars"] == ["ANTHROPIC_API_KEY"]
            held = (await client.call("accounts.sessions", {"provider": "claude"}))["sessions"]
            assert {s["agent_session_id"] for s in held} == {res["restarted"][0], third["id"]}

            # the other three services answer on the same socket
            assert (await client.call("usage.stats", {}))["total_prs_created"] == 0
            assert (await client.call("sessions.list", {"refresh": True}))["total"] == 0
            assert [a["id"] for a in (await client.call("mcp.list", {}))["agents"]][:2] == [
                "claude",
                "codex",
            ]
        finally:
            for a in (await client.call("agent.list", {}))["agents"]:
                await client.call("agent.stop", {"agent_session_id": a["id"]})
            await client.close()


async def test_a_cancelled_call_does_not_end_the_connection(tmp_path):
    """Searching as you type cancels the call for the previous letter. The answer to a cancelled
    call used to stop the client's read loop, which dropped every other call ("connection
    closed") and sent the TUI offline."""
    async with running_daemon(tmp_path, modules=["store", "accounts", "usage", "sessions"]) as (
        _daemon,
        sock,
    ):
        client = await AsyncClient(socket_path=sock, client="tui").connect()
        try:
            for _ in range(20):
                task = asyncio.ensure_future(client.call("sessions.list", {"refresh": True}))
                await asyncio.sleep(0)  # the request is on its way
                task.cancel()
            await asyncio.sleep(0.3)  # the answers to the cancelled calls arrive
            status = await asyncio.wait_for(client.call("sessions.status", {}), 10)
            assert status["sessions"] == 0
            stats = await asyncio.wait_for(client.call("usage.stats", {}), 10)
            assert stats["total_agents_spawned"] == 0
            assert client._pending == {}
        finally:
            await client.close()
