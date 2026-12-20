"""`pepo automations ...` against a real in-process daemon (store, chat, bots, automations): the
CLI, the socket, the handlers and a bot run on the fake agent, end to end. No tokens."""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

from pepo.daemon.testing import running_daemon
from tests.chat.conftest import wait_until

PEPO = [sys.executable, "-m", "pepo.cli.main"]
pytestmark = pytest.mark.filterwarnings("ignore::claude_agent_sdk.CanUseToolShadowedWarning")


async def pepo(*args: str) -> tuple[int, str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("PEPO_CALLER", "PEPO_CALLER_TOKEN")}
    proc = await asyncio.create_subprocess_exec(
        *PEPO, *args, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await asyncio.wait_for(proc.communicate(), 30)
    return proc.returncode or 0, out.decode(), err.decode()


async def test_cli_create_run_show_on_a_real_daemon(tmp_path, monkeypatch):
    monkeypatch.delenv("PEPO_CHAT_FAKE", raising=False)
    mods = ["store", "attention", "chat", "bots", "automations"]
    async with running_daemon(tmp_path, modules=mods) as (daemon, _sock):
        code, out, err = await pepo("bot", "create", "--name", "scout", "--agent", "fake")
        assert code == 0, err
        code, out, err = await pepo(
            "automations", "create", "--name", "Morning digest", "--bot", "scout",
            "--trigger", "weekdays", "--time", "08:30", "--timezone", "Asia/Seoul",
            "--prompt", "!say all quiet", "--results-to", "none",
        )  # fmt: skip
        assert code == 0, err
        assert out.startswith("created Morning digest  auto_")
        assert "Weekdays at 08:30 (Asia/Seoul)" in out and "results to: nowhere" in out
        aid = out.split()[3]
        code, out, err = await pepo("automations", "run", aid, "--json")
        assert code == 0, err
        run = json.loads(out)
        assert run["trigger"] == "manual" and run["status"] in ("dispatched", "completed")

        def finished():
            r = daemon.service("automations").store.run(run["id"])
            return r.status == "completed" and r

        r = await wait_until(finished, timeout=15)
        assert r.result_text == "all quiet"
        code, out, err = await pepo("automations", "show", aid)
        assert code == 0, err
        assert "✓" in out and "manual" in out and "completed" in out
        code, out, err = await pepo("automations", "create", "--name", "x", "--prompt", "p",
                                    "--bot", "scout", "--trigger", "every day")  # fmt: skip
        assert code == 2 and "five fields" in err
        code, out, err = await pepo("automations", "remove", aid)
        assert code == 0 and out.strip() == f"removed {aid}"
        code, out, err = await pepo("automations", "list")
        assert out.strip() == "no automations"
