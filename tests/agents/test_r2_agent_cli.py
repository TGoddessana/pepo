"""`pepo agent models` and `pepo agent teams` against a real daemon (contracts v2.14)."""

from __future__ import annotations

import asyncio
import json

from pepo.agents import acp_models
from pepo.cli.main import main
from pepo.contracts import rpc
from pepo.daemon.testing import running_daemon


async def run(capsys, *argv: str, rc: int = 0) -> str:
    got = await asyncio.to_thread(main, list(argv))
    assert got == rc, capsys.readouterr()
    return capsys.readouterr().out


async def test_agent_models_and_teams(tmp_path, capsys, monkeypatch):
    acp_models._cache.clear()
    async with running_daemon(tmp_path, modules=["store", "attention", "pty", "agents"]) as (d, _):
        out = await run(capsys, "agent", "models", "fake-acp")
        lines = out.splitlines()
        assert lines[0].startswith("* fake-1") and lines[1].strip().startswith("fake-2")
        assert "Use an id with --model" in lines[-1]
        listed = json.loads(await run(capsys, "agent", "models", "fake-acp", "--json"))
        assert listed["current"] == "fake-1" and listed["cached"] is True
        assert [m["id"] for m in listed["models"]] == ["fake-1", "fake-2"]
        fresh = json.loads(await run(capsys, "agent", "models", "fake-acp", "--refresh", "--json"))
        assert fresh["cached"] is False
        # an agent with no ACP chat, and one that is not installed, say so
        import pytest

        for agent in ("aider", "kiro"):
            with pytest.raises(SystemExit):
                await run(capsys, "agent", "models", agent)
        err = capsys.readouterr().err
        assert "aider has no ACP chat" in err and "Kiro is not installed" in err
        assert "no Claude Code Agent Teams" in await run(capsys, "agent", "teams")
        assert json.loads(await run(capsys, "agent", "teams", "--json")) == {"teams": []}
    assert tuple(int(n) for n in rpc.CONTRACT_VERSION.split(".")) >= (2, 14, 0)
    assert {"agent.models", "agent.teams.tmux", "agent.teams.list"} <= set(rpc.METHODS)
    assert rpc.Settings().acp_shared_servers == []
