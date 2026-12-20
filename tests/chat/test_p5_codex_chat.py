"""Codex chats through the app-server protocol (contracts v2.12, docs/10 section 1), against
tools/fake-codex-app-server: the same chat service, cards and statuses as a Claude chat."""

from __future__ import annotations

import json
import os

import pytest

from pepo.chat import codex_client, codex_items
from pepo.chat.provider import Reply
from pepo.contracts.models import PermissionDecision
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import ChatTurnStatus

from .conftest import wait_until

AGENT = "fake-codex"


async def finished(env, chat_id, n=1):
    return await env.wait_event(chat_id, "turn_finished", n)


def texts(env, chat_id):
    return [e["data"]["text"] for e in env.events(chat_id, "assistant_text")]


@pytest.fixture
def probe(tmp_path, monkeypatch):
    path = tmp_path / "codex-probe.json"
    monkeypatch.setenv("FAKE_CODEX_PROBE", str(path))
    return lambda: json.loads(path.read_text())


async def test_a_turn_streams_items_and_ends_with_usage(env):
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="!think plan it\n!say hello")
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "success"
    assert fin["data"]["usage"] == {
        "input_tokens": 11,
        "cached_input_tokens": 3,
        "output_tokens": 7,
        "reasoning_output_tokens": 2,
        "total_tokens": 18,
    }
    assert env.events(chat.id, "thinking")[0]["data"] == {"text": "plan it"}
    assert texts(env, chat.id) == ["hello"]
    assert env.chat.status(chat.id) == ChatTurnStatus.DONE
    # the thread id is the conversation pepo resumes
    assert env.chat.get(chat.id).provider_session_id


async def test_a_command_asks_and_runs_when_allowed(env):
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT)
    await env.chat.send(chat.id, "!bash echo hi > out.txt && echo wrote\n!say done")
    req = await env.wait_event(chat.id, "permission_request")
    rid = req["data"]["request_id"]
    assert req["data"]["tool_name"] == "Bash"
    assert req["data"]["summary"] == "echo hi > out.txt && echo wrote"
    assert req["data"]["description"] == "fake codex wants to run this"
    assert env.chat.status(chat.id) == ChatTurnStatus.WAITING
    assert [(e.kind, e.ref) for e in env.att.entries()] == [("permission", rid)]

    await env.chat.respond_permission(chat.id, rid, PermissionDecision(decision="allow_once"))
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "success"
    use = env.events(chat.id, "tool_use")[0]["data"]
    assert use["name"] == "Bash" and use["tool_use_id"] == rid
    assert env.events(chat.id, "tool_result")[0]["data"] == {
        "tool_use_id": rid,
        "is_error": False,
        "text": "wrote\n",
    }
    assert open(os.path.join(env.cwd, "out.txt")).read() == "hi\n"
    assert texts(env, chat.id) == ["done"]
    assert env.att.entries() == []


async def test_a_deny_with_a_reason_reaches_codex_in_the_same_turn(env):
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="!bash rm -rf x\n!say after")
    req = await env.wait_event(chat.id, "permission_request")
    await env.chat.respond_permission(
        chat.id, req["data"]["request_id"], PermissionDecision(decision="deny", message="not that")
    )
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "success"  # decline lets the agent go on
    assert env.events(chat.id, "tool_result")[0]["data"]["is_error"] is True
    assert texts(env, chat.id) == [
        "heard: The user denied this action and said:\nnot that",
        "after",
    ]


async def test_allow_for_the_session_asks_once(env):
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="!bash echo a\n!bash echo a")
    req = await env.wait_event(chat.id, "permission_request")
    await env.chat.respond_permission(
        chat.id, req["data"]["request_id"], PermissionDecision(decision="allow_session")
    )
    await finished(env, chat.id)
    assert len(env.events(chat.id, "permission_request")) == 1
    assert [e["data"]["text"] for e in env.events(chat.id, "tool_result")] == ["a\n", "a\n"]


async def test_a_file_change_is_an_edit_card_with_the_changes(env):
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="!edit note.txt|remember")
    req = await env.wait_event(chat.id, "permission_request")
    data = req["data"]
    assert data["tool_name"] == "Edit"
    assert data["input"]["file_path"] == os.path.join(env.cwd, "note.txt")
    assert data["input"]["changes"][0]["kind"] == "add"
    assert data["input"]["changes"][0]["diff"] == "remember"
    await env.chat.respond_permission(
        chat.id, data["request_id"], PermissionDecision(decision="allow_once")
    )
    await finished(env, chat.id)
    assert open(os.path.join(env.cwd, "note.txt")).read() == "remember"
    assert env.events(chat.id, "tool_result")[0]["data"]["text"] == "applied"


async def test_a_question_is_a_question_card_and_its_answer_goes_back_by_id(env):
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="!ask Which db?|sqlite|postgres")
    q = await env.wait_event(chat.id, "question")
    assert q["data"]["questions"][0]["text"] == "Which db?"
    assert [o["label"] for o in q["data"]["questions"][0]["options"]] == ["sqlite", "postgres"]
    assert env.att.entries()[0].kind == "question"
    await env.chat.answer_question(chat.id, q["data"]["request_id"], {"Which db?": "postgres"})
    await finished(env, chat.id)
    assert texts(env, chat.id) == ["answer: postgres"]


async def test_permissions_and_a_form_from_an_mcp_server(env):
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="!perm reach the registry")
    req = await env.wait_event(chat.id, "permission_request")
    assert req["data"]["tool_name"] == "RequestPermissions"
    assert req["data"]["input"]["permissions"] == {"network": {"enabled": True}}
    await env.chat.respond_permission(
        chat.id, req["data"]["request_id"], PermissionDecision(decision="allow_session")
    )
    await finished(env, chat.id)
    assert texts(env, chat.id) == ["permissions: granted (session)"]

    await env.chat.send(chat.id, "!form Sign the release|tag")
    q = await env.wait_event(chat.id, "question")
    assert q["data"]["questions"][0]["text"] == "Sign the release\ntag"
    await env.chat.answer_question(chat.id, q["data"]["request_id"], {"q1": "v1.2"})
    await finished(env, chat.id, 2)
    assert texts(env, chat.id)[-1] == 'form: accept {"tag": "v1.2"}'


async def test_interrupt_ends_the_turn_and_the_chat_goes_on(env):
    chat = await env.chat.start(
        cwd=env.cwd, agent=AGENT, prompt="!say first\n!sleep 30\n!say never"
    )
    await wait_until(lambda: texts(env, chat.id) == ["first"])
    await env.chat.interrupt(chat.id)
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "cancellation"
    assert env.chat.status(chat.id) == ChatTurnStatus.INTERRUPTED
    await env.chat.send(chat.id, "again")
    await finished(env, chat.id, 2)
    assert texts(env, chat.id) == ["first", "echo: again"]


async def test_interrupt_closes_an_open_card(env):
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="!bash echo x")
    req = await env.wait_event(chat.id, "permission_request")
    await env.chat.interrupt(chat.id)
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "cancellation"
    resolved = env.events(chat.id, "permission_resolved")[0]["data"]
    assert resolved == {"request_id": req["data"]["request_id"], "decision": "canceled"}
    assert env.att.entries() == []


async def test_a_failed_turn_and_a_crash_are_failures_with_words(env):
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="!fail quota exceeded")
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "failure" and fin["data"]["error"] == "quota exceeded"
    assert env.chat.status(chat.id) == ChatTurnStatus.FAILED

    await env.chat.send(chat.id, "!say a\n!exit")
    fin = await finished(env, chat.id, 2)
    assert fin["data"]["outcome"] == "failure"
    assert "exited with code 3" in fin["data"]["error"]
    # the next message starts a new process that resumes the same thread
    await env.chat.send(chat.id, "!turns")
    await finished(env, chat.id, 3)
    assert texts(env, chat.id)[-1] == "turns so far: 2"


async def test_a_released_chat_resumes_its_thread(env, probe):
    chat = await env.chat.start(cwd=env.cwd, agent=AGENT, prompt="hi")
    await finished(env, chat.id)
    thread = env.chat.get(chat.id).provider_session_id
    await env.chat.release(chat.id)
    await env.chat.send(chat.id, "!turns")
    await finished(env, chat.id, 2)
    assert texts(env, chat.id) == ["echo: hi", "turns so far: 1"]
    assert env.chat.get(chat.id).provider_session_id == thread
    assert probe()["resumed"] is True


@pytest.mark.parametrize(
    ("mode", "policy"),
    [
        ("default", ("on-request", "read-only", "user")),
        ("acceptEdits", ("on-request", "read-only", "user")),  # Codex has no edits-only mode
        ("auto", ("on-request", "workspace-write", "auto_review")),
        ("bypassPermissions", ("never", "danger-full-access", None)),
    ],
)
async def test_the_permission_mode_is_stated_on_the_thread(env, probe, mode, policy):
    chat = await env.chat.start(
        cwd=env.cwd,
        agent=AGENT,
        permission_mode=mode,
        model="gpt-test",
        system_prompt="Be brief.",
        prompt="!bash echo ran",
    )
    if mode == "bypassPermissions":
        await finished(env, chat.id)
        assert env.events(chat.id, "permission_request") == []  # approvalPolicy never
    else:
        await env.wait_event(chat.id, "permission_request")
        await env.chat.interrupt(chat.id)
    thread = probe()["thread"]
    got = (thread["approvalPolicy"], thread["sandbox"], thread.get("approvalsReviewer"))
    assert got == policy
    assert thread["model"] == "gpt-test"
    assert thread["developerInstructions"] == "Be brief."
    assert thread["cwd"] == env.cwd
    assert probe()["argv"][-1] == "app-server"


async def test_a_read_only_policy_answers_codexs_approvals_itself(env):
    chat = await env.chat.start(
        cwd=env.cwd, agent=AGENT, tool_policy="read_only", prompt="!bash git status\n!bash rm x"
    )
    await finished(env, chat.id)
    assert env.events(chat.id, "permission_request") == []  # never a card
    results = [e["data"]["is_error"] for e in env.events(chat.id, "tool_result")]
    assert (
        results == [True, True] or results[1] is True
    )  # git may fail outside a repo; rm is denied
    with pytest.raises(RpcError) as ei:
        await env.chat.start(cwd=env.cwd, agent=AGENT, tool_policy="nope")
    assert ei.value.code == ErrorCode.INVALID_PARAMS  # "none" is a policy since v2.14 (test_r2)


async def test_a_pepo_command_of_a_worker_chat_runs_without_a_card(env):
    chat = await env.chat.start(
        cwd=env.cwd, agent=AGENT, owner="worker", prompt="!bash pepo --help"
    )
    await finished(env, chat.id)
    assert env.events(chat.id, "permission_request") == []


async def test_codexs_commands_get_the_chats_pepo_identity_and_pepo_on_the_path(env, probe):
    """Codex drops secret-looking variables from a command's environment and starts a login shell:
    the caller token and PEPO_HOME/bin ride on the thread's shell_environment_policy instead."""
    bin_dir = env.daemon.paths.home / "bin"
    bin_dir.mkdir(parents=True)
    chat = await env.chat.start(
        cwd=env.cwd,
        agent=AGENT,
        permission_mode="bypassPermissions",
        prompt="!bash echo caller=$PEPO_CALLER token=${PEPO_CALLER_TOKEN:+set} path=${PATH%%:*}",
    )
    await finished(env, chat.id)
    out = env.events(chat.id, "tool_result")[0]["data"]["text"]
    assert out == f"caller=chat:{chat.id} token=set path={bin_dir}\n"
    config = probe()["thread"]["config"]
    assert config["shell_environment_policy.set.PEPO_SOCKET"] == str(env.daemon.paths.socket)


def test_only_root_options_reach_a_chats_app_server():
    args = codex_client.structured_args(
        [
            "--search",
            "-m",
            "gpt-x",
            "-c",
            "model_reasoning_effort=high",
            "-c",
            "approval_policy=never",
            "--sandbox",
            "danger-full-access",
            "--dangerously-bypass-approvals-and-sandbox",
            "-C",
            "/tmp",
            "--enable=foo",
            "--",
            "a prompt",
        ]
    )
    assert args == [
        "--search",
        "-m",
        "gpt-x",
        "-c",
        "model_reasoning_effort=high",
        "--enable",
        "foo",
    ]


def test_decisions_and_legacy_decisions():
    assert codex_items.decision(Reply("allow")) == "accept"
    assert codex_items.decision(Reply("allow_session")) == "acceptForSession"
    assert codex_items.decision(Reply("deny")) == "decline"
    assert codex_items.decision(Reply("cancel")) == "cancel"
    assert codex_items.legacy_decision(Reply("deny", message="no")) == {
        "denied": {"rejection": "no"}
    }
    assert codex_items.legacy_decision(Reply("cancel")) == "abort"


def test_items_become_tool_events():
    tr = codex_items.ItemTranslator()
    started = tr.started(
        {"type": "mcpToolCall", "id": "m1", "server": "gh", "tool": "list", "arguments": {"q": 1}}
    )
    assert started[0][1]["name"] == "mcp__gh__list" and started[0][1]["input"] == {"q": 1}
    done = tr.completed(
        {
            "type": "mcpToolCall",
            "id": "m1",
            "server": "gh",
            "tool": "list",
            "arguments": {"q": 1},
            "status": "failed",
            "error": {"message": "boom"},
        }
    )
    assert done == [("tool_result", {"tool_use_id": "m1", "is_error": True, "text": "boom"})]
    # an item first seen finished gets its tool_use too
    both = tr.completed(
        {
            "type": "commandExecution",
            "id": "c9",
            "command": "false",
            "status": "failed",
            "exitCode": 1,
        }
    )
    assert [k for k, _ in both] == ["tool_use", "tool_result"]
    assert both[1][1] == {"tool_use_id": "c9", "is_error": True, "text": "exit code 1"}
    assert tr.completed({"type": "contextCompaction", "id": "x"}) == [
        ("system", {"text": "conversation compacted"})
    ]
    assert tr.completed({"type": "userMessage", "id": "u", "content": []}) == []
