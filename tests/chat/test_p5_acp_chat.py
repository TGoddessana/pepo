"""ACP chats (contracts v2.12, docs/10 section 2): one client for every Agent Client Protocol
agent, against tools/fake-acp-agent."""

from __future__ import annotations

import json
import os

import pytest

from pepo.agents.acp_specs import ACP_SPECS, chat_permission_choices
from pepo.agents.catalog import CATALOG
from pepo.chat import acp_client
from pepo.chat.provider import Reply
from pepo.contracts.models import PermissionDecision
from pepo.contracts.status import ChatTurnStatus

from .conftest import wait_until

AGENT = "fake-acp"


async def finished(env, chat_id, n=1):
    return await env.wait_event(chat_id, "turn_finished", n)


def texts(env, chat_id):
    return [e["data"]["text"] for e in env.events(chat_id, "assistant_text")]


@pytest.fixture
def probe(tmp_path, monkeypatch):
    path = tmp_path / "acp-probe.json"
    monkeypatch.setenv("FAKE_ACP_PROBE", str(path))
    return lambda: json.loads(path.read_text())


async def test_chunks_become_whole_messages(env, probe):
    chat = await env.chat.start(
        cwd=env.cwd, agent=AGENT, prompt="!think consider\n!say hello there\n!plan read|write"
    )
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "success"
    assert env.events(chat.id, "thinking")[0]["data"] == {"text": "consider"}
    assert texts(env, chat.id) == ["hello there"]  # sent as two chunks
    plan = [e["data"] for e in env.events(chat.id, "system") if "plan" in e["data"]]
    assert plan[0]["text"] == "plan\n[ ] read\n[ ] write"
    assert env.chat.status(chat.id) == ChatTurnStatus.DONE
    assert env.chat.get(chat.id).provider_session_id
    init = probe()["init"]
    assert init["protocolVersion"] == 1
    # no client file system, no client terminal: the agent uses its own tools
    assert init["clientCapabilities"] == {
        "fs": {"readTextFile": False, "writeTextFile": False},
        "terminal": False,
    }
    assert init["clientInfo"]["name"] == "pepo"
    assert probe()["env"]["PEPO_CALLER"] == f"chat:{chat.id}"


async def test_a_permission_request_is_a_card_and_allow_runs_the_tool(env):
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT)
    await env.chat.send(chat.id, "!bash echo hi > out.txt && echo wrote\n!say done")
    req = await env.wait_event(chat.id, "permission_request")
    rid = req["data"]["request_id"]
    assert req["data"]["tool_name"] == "Bash"
    assert req["data"]["input"]["command"] == "echo hi > out.txt && echo wrote"
    assert env.chat.status(chat.id) == ChatTurnStatus.WAITING
    await env.chat.respond_permission(chat.id, rid, PermissionDecision(decision="allow_once"))
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "success"
    assert env.events(chat.id, "tool_use")[0]["data"]["tool_use_id"] == rid
    assert env.events(chat.id, "tool_result")[0]["data"] == {
        "tool_use_id": rid,
        "is_error": False,
        "text": "wrote\n",
    }
    assert open(os.path.join(env.cwd, "out.txt")).read() == "hi\n"
    assert texts(env, chat.id) == ["done"]


async def test_deny_rejects_and_the_reason_goes_with_the_next_message(env):
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="!bash rm -rf x\n!say after")
    req = await env.wait_event(chat.id, "permission_request")
    await env.chat.respond_permission(
        chat.id, req["data"]["request_id"], PermissionDecision(decision="deny", message="not that")
    )
    await finished(env, chat.id)
    result = env.events(chat.id, "tool_result")[0]["data"]
    assert result["is_error"] is True and result["text"] == "rejected"
    assert texts(env, chat.id) == ["after"]
    await env.chat.send(chat.id, "!context")
    await finished(env, chat.id, 2)
    assert texts(env, chat.id)[-1] == (
        "blocks: 2; first: The user denied this action and said:\nnot that"
    )


async def test_allow_for_the_session_is_the_agents_always_allow(env):
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="!bash echo a\n!bash echo a")
    req = await env.wait_event(chat.id, "permission_request")
    await env.chat.respond_permission(
        chat.id, req["data"]["request_id"], PermissionDecision(decision="allow_session")
    )
    await finished(env, chat.id)
    assert len(env.events(chat.id, "permission_request")) == 1
    assert [e["data"]["text"] for e in env.events(chat.id, "tool_result")] == ["a\n", "a\n"]


async def test_an_edit_card_shows_the_diff(env):
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="!edit note.txt|remember")
    req = await env.wait_event(chat.id, "permission_request")
    data = req["data"]
    path = os.path.join(env.cwd, "note.txt")
    assert data["tool_name"] == "Edit" and data["input"]["file_path"] == path
    assert data["input"]["changes"] == [{"path": path, "old": "", "new": "remember"}]
    await env.chat.respond_permission(
        chat.id, data["request_id"], PermissionDecision(decision="allow_once")
    )
    await finished(env, chat.id)
    assert open(path).read() == "remember"


async def test_a_request_with_choices_is_a_question(env):
    chat = await env.chat.start(
        cwd=env.cwd, agent=AGENT, prompt="!choose Ready to code?|Yes, auto-accept|Yes, ask me"
    )
    q = await env.wait_event(chat.id, "question")
    question = q["data"]["questions"][0]
    assert question["text"] == "Ready to code?"
    assert [o["label"] for o in question["options"]] == ["Yes, auto-accept", "Yes, ask me"]
    await env.chat.answer_question(
        chat.id, q["data"]["request_id"], {"Ready to code?": "Yes, ask me"}
    )
    await finished(env, chat.id)
    assert texts(env, chat.id) == ["chose: Yes, ask me"]


@pytest.mark.parametrize(
    ("mode", "agent_mode", "asks"),
    [
        ("default", "ask", True),
        ("acceptEdits", "edits", False),
        ("bypassPermissions", "yolo", False),
    ],
)
async def test_the_permission_mode_is_the_agents_own_session_mode(env, mode, agent_mode, asks):
    chat = await env.chat.start(
        cwd=env.cwd,
        agent=AGENT,
        permission_mode=mode,
        model="fake-2",
        prompt="!mode\n!edit m.txt|x",
    )
    if asks:
        await env.wait_event(chat.id, "permission_request")
        await env.chat.interrupt(chat.id)
    await finished(env, chat.id)
    assert texts(env, chat.id)[0] == f"mode: {agent_mode}; model: fake-2; turns: 1"
    assert bool(env.events(chat.id, "permission_request")) is asks


async def test_full_access_without_a_mode_for_it_answers_each_request(env, monkeypatch):
    # an agent with no full-access mode (OpenCode, Cursor, Gemini ...): pepo approves each request
    spec = ACP_SPECS[AGENT]
    import dataclasses

    monkeypatch.setitem(ACP_SPECS, AGENT, dataclasses.replace(spec, modes={"ask": "ask"}))
    chat = await env.chat.start(
        cwd=env.cwd,
        agent=AGENT,
        permission_mode="bypassPermissions",
        prompt="!bash echo ran\n!mode",
    )
    await finished(env, chat.id)
    assert env.events(chat.id, "permission_request") == []
    assert env.events(chat.id, "tool_result")[0]["data"]["text"] == "ran\n"
    assert texts(env, chat.id)[-1].startswith("mode: ask;")  # the agent itself still asks


async def test_a_model_the_agent_does_not_have_is_said_not_fatal(env):
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, model="gpt-nope", prompt="!mode")
    await finished(env, chat.id)
    notes = [e["data"]["text"] for e in env.events(chat.id, "system")]
    assert any(n.startswith("model gpt-nope was not set") for n in notes)
    assert texts(env, chat.id)[0].startswith("mode: ask; model: fake-1")


async def test_the_system_prompt_goes_with_the_first_message_only(env):
    chat = await env.chat.start(
        cwd=env.cwd, agent=AGENT, system_prompt="You are a bot.", prompt="!context"
    )
    await finished(env, chat.id)
    await env.chat.send(chat.id, "!context")
    await finished(env, chat.id, 2)
    assert texts(env, chat.id) == ["blocks: 2; first: You are a bot.", "blocks: 1; first: !context"]


async def test_interrupt_cancels_the_prompt_and_an_open_card(env):
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="!say first\n!sleep 30")
    await wait_until(lambda: env.events(chat.id, "turn_started"))
    await wait_until(lambda: env.chat._rt[chat.id].client is not None)
    await wait_until(lambda: env.chat._rt[chat.id].client._text)
    await env.chat.interrupt(chat.id)
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "cancellation"
    assert texts(env, chat.id) == ["first"]  # what it had said is kept

    await env.chat.send(chat.id, "!bash echo x")
    req = await env.wait_event(chat.id, "permission_request")
    await env.chat.interrupt(chat.id)
    fin = await finished(env, chat.id, 2)
    assert fin["data"]["outcome"] == "cancellation"
    assert env.events(chat.id, "permission_resolved")[0]["data"] == {
        "request_id": req["data"]["request_id"],
        "decision": "canceled",
    }
    await env.chat.send(chat.id, "still here")
    await finished(env, chat.id, 3)
    assert texts(env, chat.id)[-1] == "echo: still here"


async def test_failures_have_words(env):
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="!fail rate limited")
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "failure" and fin["data"]["error"] == "rate limited"
    await env.chat.send(chat.id, "!refuse")
    fin = await finished(env, chat.id, 2)
    assert fin["data"]["error"] == "the model refused to answer"
    await env.chat.send(chat.id, "!say a\n!exit")
    fin = await finished(env, chat.id, 3)
    assert fin["data"]["outcome"] == "failure" and "exited with code 3" in fin["data"]["error"]
    assert texts(env, chat.id)[-1] == "a"
    # a new process reopens the session for the next message
    await env.chat.send(chat.id, "!mode")
    await finished(env, chat.id, 4)
    assert texts(env, chat.id)[-1].endswith("turns: 4")


async def test_a_released_chat_loads_its_session_and_ignores_the_replay(env):
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="hi")
    await finished(env, chat.id)
    session = env.chat.get(chat.id).provider_session_id
    await env.chat.release(chat.id)
    await env.chat.send(chat.id, "!mode")
    await finished(env, chat.id, 2)
    assert env.chat.get(chat.id).provider_session_id == session
    # session/load replays "earlier question" / "earlier answer": neither is a new event
    assert texts(env, chat.id) == ["echo: hi", "mode: ask; model: fake-1; turns: 2"]


async def test_an_agent_that_cannot_load_starts_a_new_session_and_says_so(env, monkeypatch):
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="hi")
    await finished(env, chat.id)
    await env.chat.release(chat.id)
    monkeypatch.setenv("FAKE_ACP_NO_LOAD", "1")
    await env.chat.send(chat.id, "!mode")
    await finished(env, chat.id, 2)
    notes = [e["data"]["text"] for e in env.events(chat.id, "system")]
    assert "Fake ACP Agent cannot reopen an earlier conversation; this is a new one." in notes
    assert texts(env, chat.id)[-1].endswith("turns: 1")


async def test_signed_out_and_wrong_protocol_fail_the_turn_with_what_to_do(env, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_AUTH", "required")
    monkeypatch.setitem(
        ACP_SPECS,
        AGENT,
        __import__("dataclasses").replace(ACP_SPECS[AGENT], login=("fake", "login")),
    )
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="hi")
    fin = await finished(env, chat.id)
    assert fin["data"]["error"] == (
        "Fake ACP Agent is signed out. Sign in with `fake login` in a terminal, then send again."
    )
    monkeypatch.delenv("FAKE_ACP_AUTH")
    monkeypatch.setenv("FAKE_ACP_PROTOCOL", "2")
    await env.chat.send(chat.id, "hi")
    fin = await finished(env, chat.id, 2)
    assert "speaks ACP version 2, pepo speaks 1" in fin["data"]["error"]
    assert env.att.records[-1]["kind"] == "failed"


async def test_a_cli_too_old_to_speak_acp_says_which_version_is_needed(env, tmp_path, monkeypatch):
    import dataclasses

    old = tmp_path / "old-agent"
    old.write_text("#!/bin/sh\necho 'Error: unexpected argument \"acp\"' >&2\nexit 2\n")
    old.chmod(0o755)
    monkeypatch.setenv("PEPO_FAKE_ACP_AGENT", str(old))
    monkeypatch.setitem(
        ACP_SPECS, AGENT, dataclasses.replace(ACP_SPECS[AGENT], min_version="1.5.5")
    )
    monkeypatch.setattr("sys.executable", "/bin/sh")
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="hi")
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "failure"
    assert 'exited with code 2 (Error: unexpected argument "acp")' in fin["data"]["error"]
    assert fin["data"]["error"].endswith("Fake ACP Agent's chat needs version 1.5.5 or newer.")


async def test_a_chat_gets_the_persons_env_and_the_appliers(env, probe):
    from pepo.agents import launch_env
    from pepo.settings import update_settings

    update_settings(env.daemon.paths, {"agent_default_env": {AGENT: {"FAKE_ACP_EXTRA": "mine"}}})
    seen = []
    launch_env.register_env_applier(lambda agent, surface, e: seen.append((agent, surface)))
    try:
        chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="hi")
        await finished(env, chat.id)
    finally:
        launch_env._appliers.clear()
    assert probe()["env"]["FAKE_ACP_EXTRA"] == "mine"
    assert seen == [(AGENT, "chat")]
    # the daemon's own tmux identity never reaches a chat's agent
    assert probe()["env"]["TMUX"] is None


async def test_only_the_default_tool_policy(env):
    from pepo.contracts.rpc import ErrorCode, RpcError

    with pytest.raises(RpcError) as ei:
        await env.chat.start(cwd=env.cwd, agent=AGENT, tool_policy="read_only")
    assert ei.value.code == ErrorCode.INVALID_PARAMS


def test_every_acp_spec_names_a_catalog_agent_that_chats_through_acp():
    for agent, spec in ACP_SPECS.items():
        assert CATALOG[agent].chat == "acp", agent
        assert spec.args or agent == AGENT, agent
        assert "ask" in chat_permission_choices(agent) and "full-access" in chat_permission_choices(
            agent
        )
    assert sorted(a for a, s in CATALOG.items() if s.chat == "acp") == sorted(ACP_SPECS)
    # orca 19f0a42's ACP_LAUNCH_SPECS: 22 agents
    assert len([a for a in ACP_SPECS if a != AGENT]) == 22
    assert ACP_SPECS["kiro"].args == ("acp", "--agent-engine", "v3", "--auth-method", "cli")
    assert ACP_SPECS["droid"].args == ("exec", "--output-format", "acp")
    assert ACP_SPECS["gemini"].env == {"NO_BROWSER": "true"}
    assert chat_permission_choices("codebuddy") == ["ask", "accept-edits", "auto", "full-access"]
    assert chat_permission_choices("opencode") == ["ask", "full-access"]


def test_the_outcome_of_a_card_is_one_of_the_agents_options():
    options = [
        {"optionId": "a", "kind": "allow_once"},
        {"optionId": "b", "kind": "allow_always"},
        {"optionId": "c", "kind": "reject_once"},
    ]
    pick = acp_client.pick_option
    assert pick(options, Reply("allow")) == {"outcome": {"outcome": "selected", "optionId": "a"}}
    assert pick(options, Reply("allow_session"))["outcome"]["optionId"] == "b"
    assert pick(options, Reply("deny"))["outcome"]["optionId"] == "c"
    assert pick(options, Reply("cancel")) == {"outcome": {"outcome": "cancelled"}}
    # no "always" on offer: this session falls back to once; no reject on offer: cancelled
    assert pick(options[:1], Reply("allow_session"))["outcome"]["optionId"] == "a"
    assert pick(options[:1], Reply("deny")) == {"outcome": {"outcome": "cancelled"}}
    assert not acp_client.is_choice_request(options)
    assert acp_client.is_choice_request([*options, {"optionId": "d", "kind": "allow_once"}])


def test_a_command_is_only_what_the_agent_itself_gave():
    name, inp = acp_client.tool_input({"kind": "execute", "title": "pepo orchestration reset"})
    assert name == "Bash" and "command" not in inp  # a title is never auto-allowed as a command
    name, inp = acp_client.tool_input(
        {"kind": "execute", "title": "run", "rawInput": {"cmd": ["git", "status"]}}
    )
    assert inp["command"] == "git status"
    name, inp = acp_client.tool_input(
        {"kind": "read", "title": "Read a.py", "locations": [{"path": "/w/a.py"}]}
    )
    assert name == "Read" and inp["file_path"] == "/w/a.py"
    assert acp_client.tool_input({"kind": "other", "title": "Deploy now"})[0] == "Deploy"
