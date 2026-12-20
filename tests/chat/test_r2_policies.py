"""Tool policies and quiet worker starts for chats that are not Claude (contracts v2.14,
docs/10-p5.html sections 1 and 2): Codex read-only and reply-only threads, the ACP tool-free run,
and which agents a bot's chat may start as a worker without a card."""

from __future__ import annotations

import json
import os

import pytest

from pepo.agents.acp_specs import ACP_SPECS
from pepo.bots.look_around import LOOK_AGENTS, tidy_supported
from pepo.chat import auto_allow
from pepo.chat.auto_allow import auto_allowed
from pepo.chat.codex_client import MCP_NOT_OFF, read_only_thread_config
from pepo.chat.service import POLICIES_OF_KIND
from pepo.contracts.rpc import ErrorCode, RpcError

CODEX, ACP = "fake-codex", "fake-acp"


async def finished(env, chat_id, n=1):
    return await env.wait_event(chat_id, "turn_finished", n)


def texts(env, chat_id):
    return [e["data"]["text"] for e in env.events(chat_id, "assistant_text")]


@pytest.fixture
def codex_probe(tmp_path, monkeypatch):
    path = tmp_path / "codex-probe.json"
    monkeypatch.setenv("FAKE_CODEX_PROBE", str(path))
    return lambda: json.loads(path.read_text())


@pytest.fixture
def acp_probe(tmp_path, monkeypatch):
    path = tmp_path / "acp-probe.json"
    monkeypatch.setenv("FAKE_ACP_PROBE", str(path))
    return lambda: json.loads(path.read_text())


def test_what_each_kind_of_chat_can_be_held_to():
    assert POLICIES_OF_KIND["codex"] == ("default", "read_only", "none")
    assert POLICIES_OF_KIND["acp"] == ("default", "none")
    assert read_only_thread_config(False) == {"features.plugins": False, "web_search": "disabled"}
    reply_only = read_only_thread_config(True)
    assert reply_only["features.shell_tool"] is False and reply_only["features.hooks"] is False
    assert len(reply_only) == 13
    # Look around: where pepo can hold a run to reads. Tidy up: every agent with a chat.
    assert set(LOOK_AGENTS) == {"claude", "fake", "codex", "fake-codex"}
    assert tidy_supported("codex") and tidy_supported("gemini") and tidy_supported("claude")
    assert not tidy_supported("aider")


async def test_a_read_only_codex_thread_has_plugins_web_search_and_mcp_servers_off(
    env, codex_probe, monkeypatch
):
    monkeypatch.setenv("FAKE_CODEX_MCP", json.dumps({"docs": "user", "db_tools": "project"}))
    chat = await env.chat.start(cwd=env.cwd, agent=CODEX, tool_policy="read_only", prompt="!say ok")
    await finished(env, chat.id)
    config = codex_probe()["thread"]["config"]
    assert config["features.plugins"] is False and config["web_search"] == "disabled"
    assert config["mcp_servers.docs.enabled"] is False
    assert config["mcp_servers.db_tools.enabled"] is False
    assert "features.shell_tool" not in config  # a read-only run still reads with its shell
    assert codex_probe()["thread"]["sandbox"] == "read-only"


async def test_a_reply_only_codex_thread_has_no_tools_and_is_not_saved(env, codex_probe):
    chat = await env.chat.start(cwd=env.cwd, agent=CODEX, tool_policy="none", prompt="!say tidy")
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "success" and texts(env, chat.id) == ["tidy"]
    thread = codex_probe()["thread"]
    assert thread["config"]["features.shell_tool"] is False
    assert thread["config"]["features.unified_exec"] is False
    assert thread["ephemeral"] is True
    # whatever it still asks for is refused, never shown
    other = await env.chat.start(
        cwd=env.cwd, agent=CODEX, tool_policy="none", prompt="!bash touch x"
    )
    await finished(env, other.id)
    assert env.events(other.id, "permission_request") == []
    assert not os.path.exists(os.path.join(env.cwd, "x"))


async def test_a_read_only_run_does_not_start_with_a_managed_mcp_server(env, monkeypatch):
    monkeypatch.setenv("FAKE_CODEX_MCP", json.dumps({"corp": "legacyManagedConfigTomlFromMdm"}))
    chat = await env.chat.start(cwd=env.cwd, agent=CODEX, tool_policy="read_only", prompt="!say x")
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "failure" and MCP_NOT_OFF in fin["data"]["error"]


async def test_an_acp_run_with_no_tools_starts_in_an_empty_folder_and_refuses(env, acp_probe):
    chat = await env.chat.start(
        cwd=env.cwd,
        agent=ACP,
        tool_policy="none",
        system_prompt="Tidy the notes.",
        prompt="!say fine",
    )
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "success" and texts(env, chat.id) == ["fine"]
    folder = acp_probe()["session_cwd"]
    assert folder != env.cwd and str(env.daemon.paths.home / "acp-tool-free") in folder
    await env.chat.release(chat.id)
    assert not os.path.exists(folder)
    with pytest.raises(RpcError) as ei:
        await env.chat.start(cwd=env.cwd, agent=ACP, tool_policy="read_only")
    assert ei.value.code == ErrorCode.INVALID_PARAMS


async def test_an_acp_run_with_no_tools_is_stopped_at_its_first_tool_call(env):
    chat = await env.chat.start(
        cwd=env.cwd,
        agent=ACP,
        tool_policy="none",
        prompt="!say before\n!bash touch made\n!say after",
    )
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "failure"
    assert "it tried to use a tool in a run that needs none" in fin["data"]["error"]
    assert env.events(chat.id, "permission_request") == []
    assert env.events(chat.id, "tool_use") == []
    assert not os.path.exists(os.path.join(env.cwd, "made"))


def test_a_bots_chat_starts_workers_of_agents_pepo_can_hold_to_ask(monkeypatch):
    monkeypatch.delenv("PEPO_DEFAULT_AGENT", raising=False)

    def quiet(agent: str) -> bool:
        command = f"pepo orchestration worker-start --agent {agent} --spec 'do it'"
        return auto_allowed("bot", "Bash", {"command": command}, starts_chats=lambda: True)

    assert quiet("claude") and quiet("codex")
    with_ask = [a for a, spec in ACP_SPECS.items() if "ask" in spec.modes]
    assert {"copilot", "goose", "droid", "qwen-code", "devin", "codebuddy"} <= set(with_ask)
    for agent in with_ask:
        assert quiet(agent), agent
    # an ACP agent with no modes asks by its own rule: its worker still shows a card
    for agent in ("gemini", "opencode", "cursor", "kiro"):
        assert agent not in auto_allow.CHAT_AGENTS and not quiet(agent), agent
    assert not quiet("aider")  # no chat at all: a terminal under its own settings
