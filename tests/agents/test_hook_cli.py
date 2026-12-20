"""`python -m pepo.cli.hook claude`: wall time, and silence on errors (it must never block Claude)."""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import subprocess
import sys

from pepo.agents.hooks import hook_command
from tests.pty.conftest import wait_for


async def run_hook(payload: dict, env: dict[str, str]) -> tuple[int, float, bytes]:
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    p = await asyncio.create_subprocess_shell(
        hook_command(),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=env,
    )
    out, _ = await p.communicate(json.dumps(payload).encode())
    return p.returncode or 0, loop.time() - t0, out


async def test_hook_wall_time_and_ingest(env):
    d, mgr, att, srv = env
    a = await mgr.launch(
        worktree_id="wt_main",
        agent="fake",
        prompt=None,
        extra_env={"FAKE_AGENT_SCENARIO": "quick"},
    )
    await wait_for(lambda: mgr.get(a.id).list_status == "idle" and mgr.get(a.id).state == "done")
    e = dict(
        os.environ,
        PEPO_AGENT_SESSION_ID=a.id,
        PEPO_TERMINAL_ID=a.terminal_id,
        PEPO_CALLER=f"terminal:{a.terminal_id}",
        PEPO_CALLER_TOKEN="t",
    )
    times = []
    for i in range(8):
        name = "UserPromptSubmit" if i % 2 == 0 else "Stop"
        rc, dt, out = await run_hook({"hook_event_name": name, "prompt": f"p{i}"}, e)
        assert rc == 0 and out == b""
        times.append(dt)
    med = statistics.median(times)
    print(f"\nhook wall time: median {med * 1000:.1f} ms, max {max(times) * 1000:.1f} ms")
    assert med < 0.2
    assert mgr.get(a.id).list_status == "done"
    assert ("terminal:" + a.terminal_id, "hook.ingest") in srv.calls


async def test_hook_never_fails(tmp_path):
    e = dict(os.environ, PEPO_SOCKET=str(tmp_path / "nope.sock"), PEPO_HOME=str(tmp_path / "h"))
    rc, dt, out = await run_hook({"hook_event_name": "Stop"}, e)
    assert rc == 0 and out == b"" and dt < 1.0
    log = (tmp_path / "h" / "logs" / "hook.log").read_text()
    assert "claude:" in log
    p = subprocess.run(
        [sys.executable, "-m", "pepo.cli.hook", "claude"],
        input=b"not json",
        env=e,
        capture_output=True,
        check=False,
    )
    assert p.returncode == 0 and p.stdout == b"" and p.stderr == b""


def test_hook_module_is_light():
    out = subprocess.run(
        [sys.executable, "-X", "importtime", "-c", "import pepo.cli.hook"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "pydantic" not in out.stderr and "asyncio" not in out.stderr
