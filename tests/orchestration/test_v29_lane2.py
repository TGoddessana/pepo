"""v2.9 lane 2 (docs/08 scene 6, section 4): workers do not follow the Permissions setting of
Settings > Agents, default_agent names the agent of worker-start, and nested_worker_max_depth is
the limit."""

from __future__ import annotations

import pytest

from pepo.contracts.rpc import RpcError
from pepo.settings import update_settings

from .test_v28_d_permissions import chat
from .test_v28_d_permissions import start as start_with_agent
from .v28_b import start


async def test_a_terminal_worker_ignores_the_agent_permission_setting(env):
    # the person says Full access to every agent; the worker follows worker_permission instead
    update_settings(
        env.d.paths, {"agent_permission_default": "full-access", "worker_permission": "ask"}
    )
    w = await start_with_agent(env, env.coord_handle)
    assert w["permission_mode"] == "default" and w["user_permission"] is False
    update_settings(env.d.paths, {"agent_permission_default": "ask", "worker_permission": "own"})
    w = await start_with_agent(env, env.coord_handle)
    assert (
        "permission_mode" not in w and w["user_permission"] is False
    )  # no flag, whatever the page says
    update_settings(
        env.d.paths,
        {
            "agent_permission_default": "full-access",
            "agent_permission_overrides": {"fake": "full-access"},
        },
    )
    assert (await start_with_agent(env, env.coord_handle))["user_permission"] is False


async def test_a_bots_worker_keeps_the_bots_permission_whatever_the_page_says(env):
    update_settings(env.d.paths, {"agent_permission_default": "full-access"})
    bot = chat(env, "chat_b", "default", "bc_1")
    w = await start_with_agent(env, bot)
    assert (w["mode"], w["permission_mode"], w["user_permission"]) == ("chat", "default", False)


async def test_worker_start_without_an_agent_takes_default_agent(env, monkeypatch):
    monkeypatch.delenv("PEPO_DEFAULT_AGENT", raising=False)
    update_settings(env.d.paths, {"default_agent": "codex"})
    res = await env.call(
        "orchestration.worker-start", {"spec": "x", "worktree_id": "wt_a"}, env.coord_handle
    )
    assert env.agents.launched[-1]["agent"] == "codex"
    # "blank" is a plain terminal: a worker needs an agent, so it is Auto (the first one found)
    update_settings(env.d.paths, {"default_agent": "blank"})
    monkeypatch.setattr("shutil.which", lambda cmd, **kw: "/bin/x" if cmd == "codex" else None)
    await env.call(
        "orchestration.worker-start", {"spec": "y", "worktree_id": "wt_a"}, env.coord_handle
    )
    assert env.agents.launched[-1]["agent"] == "codex"
    # the variable still wins, and an explicit agent beats both
    monkeypatch.setenv("PEPO_DEFAULT_AGENT", "claude")
    await env.call(
        "orchestration.worker-start", {"spec": "z", "worktree_id": "wt_a"}, env.coord_handle
    )
    assert env.agents.launched[-1]["agent"] == "claude"
    await env.call(
        "orchestration.worker-start",
        {"spec": "w", "agent": "fake", "worktree_id": "wt_a"},
        env.coord_handle,
    )
    assert env.agents.launched[-1]["agent"] == "fake"
    assert res.dispatch.id


async def test_nested_worker_max_depth_is_the_limit(life):
    update_settings(life.env.d.paths, {"nested_worker_max_depth": 2})
    caller, line = None, []
    for _ in range(2):
        line.append(await start(life.env, caller=caller, worktree_id="wt_a"))
        caller = line[-1].dispatch.assignee_handle
    with pytest.raises(RpcError, match="nest at most 2 levels deep") as e:
        await start(life.env, caller=caller, worktree_id="wt_a")
    assert e.value.data["code"] == "nested_worker_depth_exceeded"
    update_settings(life.env.d.paths, {"nested_worker_max_depth": 3})  # read at each start
    assert (
        await start(life.env, caller=caller, worktree_id="wt_a")
    ).dispatch.status == "dispatched"
    update_settings(life.env.d.paths, {"nested_worker_max_depth": 99})  # past the range: 10
    assert life.orch.max_worker_depth == 10
    update_settings(life.env.d.paths, {"nested_worker_max_depth": 0})
    assert life.orch.max_worker_depth == 1


async def test_an_agent_cannot_give_itself_full_access_or_reset_the_settings(env):
    """docs/08 scene 7: every key of the page is a person's, the permission keys above all."""
    for caller, client in (("owner", "cli"), (env.coord_handle, "tui"), ("owner", "test")):
        for params in (
            {"agent_permission_default": "full-access"},
            {"agent_permission_overrides": {"claude": "full-access"}},
            {"agent_cmd_overrides": {"claude": "/tmp/evil"}},
            {"disabled_agents": ["claude"]},
            {"nested_worker_max_depth": 10},
            {"reset": ["agent_permission_default"]},
        ):
            with pytest.raises(RpcError, match="only a person"):
                await env.call("settings.update", params, caller=caller, client=client)
    assert not env.d.paths.settings.exists() or "evil" not in env.d.paths.settings.read_text()
    res = await env.call("settings.update", {"agent_permission_default": "ask"}, client="tui")
    assert res.agent_permission_default == "ask"
