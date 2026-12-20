"""service('chat') on a FakeDaemon with the fake Claude transport (no tokens, no CLI)."""

from __future__ import annotations

import json
import os

import pytest

from pepo.chat import rpc as chat_rpc
from pepo.contracts.models import PermissionDecision
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import ChatTurnStatus

from .conftest import wait_until


async def finished(env, cid, n=1):
    return await env.wait_event(cid, "turn_finished", n)


async def test_echo_turn_events_and_status(env):
    chat = await env.chat.start(cwd=env.cwd, agent="fake", title="t", prompt="hello")
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "success"
    assert env.kinds(chat.id) == ["user_message", "turn_started", "assistant_text", "turn_finished"]
    text = env.events(chat.id, "assistant_text")[0]["data"]["text"]
    assert text == "echo: hello"
    got = env.chat.get(chat.id)
    assert got.status == ChatTurnStatus.DONE
    assert got.provider_session_id
    hist = env.chat.history(chat.id)
    assert [e.seq for e in hist.events] == list(range(1, len(hist.events) + 1))
    assert hist.events[-1].kind == "status" and hist.events[-1].data == {"status": "done"}


async def test_permission_allow_runs_tool_and_shows_in_needs_you(env):
    chat = await env.chat.start(cwd=env.cwd, agent="fake")
    await env.chat.send(chat.id, "!bash echo hi > out.txt && echo wrote\n!say done")
    req = await env.wait_event(chat.id, "permission_request")
    rid = req["data"]["request_id"]
    assert rid.startswith("toolu_fake_")
    assert req["data"]["tool_name"] == "Bash"
    assert req["data"]["summary"] == "echo hi > out.txt && echo wrote"
    assert req["data"]["suggestions"][0]["destination"] == "localSettings"
    assert env.chat.status(chat.id) == ChatTurnStatus.WAITING
    entries = env.att.entries()
    assert [(e.kind, e.ref, e.chat_id) for e in entries] == [("permission", rid, chat.id)]
    assert entries[0].title == "Permission · Bash"

    await env.chat.respond_permission(chat.id, rid, PermissionDecision(decision="allow_once"))
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "success"
    res = env.events(chat.id, "tool_result")[0]["data"]
    assert res == {"tool_use_id": rid, "is_error": False, "text": "wrote"}
    assert (open(os.path.join(env.cwd, "out.txt")).read()) == "hi\n"
    assert env.events(chat.id, "permission_resolved")[0]["data"] == {
        "request_id": rid,
        "decision": "allow_once",
    }
    assert env.att.entries() == []
    row = env.daemon.store.conn.execute(
        "SELECT status FROM chat_requests WHERE request_id=?", (rid,)
    ).fetchone()
    assert row["status"] == "resolved"


async def test_deny_with_message(env):
    chat = await env.chat.start(cwd=env.cwd, agent="fake", prompt="!bash touch nope.txt")
    rid = (await env.wait_event(chat.id, "permission_request"))["data"]["request_id"]
    await env.chat.respond_permission(
        chat.id, rid, PermissionDecision(decision="deny", message="not here")
    )
    await finished(env, chat.id)
    res = env.events(chat.id, "tool_result")[0]["data"]
    assert res["is_error"] is True
    assert res["text"] == "The user denied this action and said:\nnot here"
    assert not os.path.exists(os.path.join(env.cwd, "nope.txt"))
    assert env.events(chat.id, "permission_resolved")[0]["data"]["message"] == "not here"


async def test_allow_with_updated_input(env):
    chat = await env.chat.start(cwd=env.cwd, agent="fake", prompt="!bash echo original")
    rid = (await env.wait_event(chat.id, "permission_request"))["data"]["request_id"]
    await env.chat.respond_permission(
        chat.id,
        rid,
        PermissionDecision(decision="allow_once", updated_input={"command": "echo changed"}),
    )
    await finished(env, chat.id)
    assert env.events(chat.id, "tool_result")[0]["data"]["text"] == "changed"


async def test_allow_session_returns_session_scoped_rules(env):
    chat = await env.chat.start(cwd=env.cwd, agent="fake", prompt="!bash echo a")
    rid = (await env.wait_event(chat.id, "permission_request"))["data"]["request_id"]
    await env.chat.respond_permission(chat.id, rid, PermissionDecision(decision="allow_session"))
    await finished(env, chat.id)
    # the same command again: the fake CLI kept the session rule and does not ask
    await env.chat.send(chat.id, "!bash echo a")
    await finished(env, chat.id, 2)
    assert len(env.events(chat.id, "permission_request")) == 1
    assert [e["data"]["text"] for e in env.events(chat.id, "tool_result")] == ["a", "a"]


async def test_question_single_and_multi(env):
    chat = await env.chat.start(cwd=env.cwd, agent="fake", prompt="!ask Color?|Red|Blue")
    q = await env.wait_event(chat.id, "question")
    assert q["data"]["questions"] == [
        {
            "text": "Color?",
            "header": "Color?",
            "options": [
                {"label": "Red", "description": None, "recommended": False},
                {"label": "Blue", "description": None, "recommended": False},
            ],
            "multi": False,
        }
    ]
    assert [e.kind for e in env.att.entries()] == ["question"]
    assert env.att.entries()[0].title == "Color?"
    await env.chat.answer_question(chat.id, q["data"]["request_id"], {"Color?": "Blue"})
    await finished(env, chat.id)
    assert env.events(chat.id, "question_answered")[0]["data"]["answers"] == {"Color?": "Blue"}
    assert '"Color?"="Blue"' in env.events(chat.id, "tool_result")[0]["data"]["text"]

    await env.chat.send(chat.id, "!multi Pick?|A|B|C")
    q2 = await env.wait_event(chat.id, "question", 2)
    with pytest.raises(RpcError) as ei:
        await env.chat.answer_question(chat.id, q2["data"]["request_id"], {"Other?": "A"})
    assert ei.value.code == ErrorCode.INVALID_PARAMS
    await env.chat.answer_question(chat.id, q2["data"]["request_id"], {"Pick?": ["A", "C"]})
    await finished(env, chat.id, 2)
    assert env.events(chat.id, "question_answered")[1]["data"]["answers"] == {"Pick?": ["A", "C"]}
    assert '"Pick?"="A, C"' in env.events(chat.id, "tool_result")[1]["data"]["text"]


async def test_interrupt_cancels_open_card(env):
    chat = await env.chat.start(cwd=env.cwd, agent="fake", prompt="!bash touch x.txt\n!say after")
    rid = (await env.wait_event(chat.id, "permission_request"))["data"]["request_id"]
    await env.chat.interrupt(chat.id)
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "cancellation"
    assert env.events(chat.id, "permission_resolved")[0]["data"] == {
        "request_id": rid,
        "decision": "canceled",
    }
    assert env.chat.status(chat.id) == ChatTurnStatus.INTERRUPTED
    assert env.att.entries() == []
    assert not env.events(chat.id, "assistant_text")  # "!say after" never ran
    with pytest.raises(RpcError) as ei:
        await env.chat.respond_permission(chat.id, rid, PermissionDecision(decision="allow_once"))
    assert ei.value.code == ErrorCode.BAD_STATE
    # the session still works after an interrupt
    await env.chat.send(chat.id, "again")
    assert (await finished(env, chat.id, 2))["data"]["outcome"] == "success"


async def test_interrupt_during_sleep_and_queue_dropped(env):
    chat = await env.chat.start(cwd=env.cwd, agent="fake", prompt="!sleep 5")
    await env.wait_event(chat.id, "turn_started")
    await env.chat.send(chat.id, "queued one")
    await env.chat.interrupt(chat.id)
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "cancellation"
    sysev = env.events(chat.id, "system")
    assert sysev and sysev[0]["data"]["dropped"] == 1
    assert len(env.events(chat.id, "turn_started")) == 1


async def test_send_during_running_turn_is_queued(env):
    chat = await env.chat.start(cwd=env.cwd, agent="fake", prompt="!sleep 0.3\n!say first")
    await env.wait_event(chat.id, "turn_started")
    await env.chat.send(chat.id, "second", author="owner")
    users = env.events(chat.id, "user_message")
    assert users[1]["data"] == {"text": "second", "author": "owner", "queued": True}
    await finished(env, chat.id, 2)
    texts = [e["data"]["text"] for e in env.events(chat.id, "assistant_text")]
    assert texts == ["first", "echo: second"]
    kinds = env.kinds(chat.id)
    # the second turn starts only after the first finished
    assert kinds.index("turn_finished") < [i for i, k in enumerate(kinds) if k == "turn_started"][1]


@pytest.mark.filterwarnings("ignore::claude_agent_sdk.CanUseToolShadowedWarning")
async def test_caller_identity_default_and_passed(env):
    chat = await env.chat.start(
        cwd=env.cwd, agent="fake", permission_mode="acceptEdits",
        prompt="!bash echo $PEPO_CALLER $PEPO_CALLER_TOKEN $PEPO_SOCKET",
    )  # fmt: skip
    await finished(env, chat.id)
    token = env.daemon.store.conn.execute(
        "SELECT caller_token FROM chat_sessions WHERE id=?", (chat.id,)
    ).fetchone()[0]
    assert token
    out = env.events(chat.id, "tool_result")[0]["data"]["text"].split()
    assert out == [f"chat:{chat.id}", token, os.environ["PEPO_SOCKET"]]
    assert not env.events(chat.id, "permission_request")  # acceptEdits: the fake does not ask

    bot = await env.chat.start(
        cwd=env.cwd, agent="fake", permission_mode="bypassPermissions", owner="bot",
        env={"PEPO_CALLER": "bot-chat:bc_1", "PEPO_CALLER_TOKEN": "tok-1", "FOO": "bar"},
        prompt="!bash echo $PEPO_CALLER $PEPO_CALLER_TOKEN $FOO",
    )  # fmt: skip
    await finished(env, bot.id)
    assert env.events(bot.id, "tool_result")[0]["data"]["text"] == "bot-chat:bc_1 tok-1 bar"
    row = env.daemon.store.conn.execute(
        "SELECT caller_token, owner FROM chat_sessions WHERE id=?", (bot.id,)
    ).fetchone()
    assert (row["caller_token"], row["owner"]) == ("tok-1", "bot")
    stored = env.daemon.store.conn.execute(
        "SELECT env FROM chat_sessions WHERE id=?", (bot.id,)
    ).fetchone()[0]
    assert json.loads(stored)["FOO"] == "bar"  # chat_sessions.env (migration 002)
    assert not (env.daemon.paths.home / "chat").exists()  # no more env files


async def test_legacy_env_file_moves_into_the_row(env):
    chat = await env.chat.start(cwd=env.cwd, agent="fake")
    conn = env.daemon.store.conn
    conn.execute("UPDATE chat_sessions SET env=NULL WHERE id=?", (chat.id,))
    old = env.daemon.paths.home / "chat" / f"{chat.id}.env.json"
    old.parent.mkdir(parents=True)
    old.write_text(json.dumps({"FOO": "old"}))
    assert env.chat._load_env(chat.id)["FOO"] == "old"
    assert not old.exists()
    row = conn.execute("SELECT env FROM chat_sessions WHERE id=?", (chat.id,)).fetchone()
    assert json.loads(row[0]) == {"FOO": "old"}


@pytest.mark.filterwarnings("ignore::claude_agent_sdk.CanUseToolShadowedWarning")
async def test_daemon_identity_is_not_inherited(env, monkeypatch):
    for k, v in {
        "TMUX": "/tmp/tmux-1/default,1,0",
        "TMUX_PANE": "%1",
        "PEPO_TERMINAL_ID": "term_daemon",
        "PEPO_AGENT_SESSION_ID": "ag_daemon",
        "PEPO_WORKTREE_ID": "wt_daemon",
    }.items():
        monkeypatch.setenv(k, v)
    chat = await env.chat.start(
        cwd=env.cwd, agent="fake", permission_mode="acceptEdits",
        prompt='!bash echo "[$TMUX][$TMUX_PANE][$PEPO_TERMINAL_ID][$PEPO_AGENT_SESSION_ID]'
        '[$PEPO_WORKTREE_ID][$PEPO_CALLER]"',
    )  # fmt: skip
    await finished(env, chat.id)
    out = env.events(chat.id, "tool_result")[0]["data"]["text"]
    assert out == f"[][][][][][chat:{chat.id}]"


async def test_failure_records_activity_and_fires_turn_end(env):
    seen = []

    async def cb(chat_id, outcome):
        seen.append((chat_id, outcome))

    env.chat.on_turn_end(cb)
    chat = await env.chat.start(cwd=env.cwd, agent="fake", title="flaky", prompt="!fail boom")
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "failure" and fin["data"]["error"] == "boom"
    assert env.chat.status(chat.id) == ChatTurnStatus.FAILED
    assert env.att.records == [
        {
            "kind": "failed",
            "subject": f"chat:{chat.id}",
            "title": "flaky: turn failed",
            "body": "boom",
        }
    ]
    await wait_until(lambda: seen)
    assert seen == [(chat.id, "failure")]


async def test_append_event_and_history_paging(env):
    chat = await env.chat.start(cwd=env.cwd, agent="fake")
    ev = env.chat.append_event(chat.id, "assistant_text", {"text": "note", "via": "bot.reply"})
    assert ev.seq == 1 and ev.kind == "assistant_text"
    env.chat.append_event(chat.id, "system", {"text": "worker started"})
    assert [e.seq for e in env.chat.history(chat.id, after_seq=1).events] == [2]
    pushed = env.daemon.events_of("chat.event")[-1]
    assert pushed["event"]["data"] == {"text": "worker started"} and pushed["chat_status"] == "idle"
    with pytest.raises(RpcError):
        env.chat.append_event("chat_missing", "system", {"text": "x"})


async def test_start_refuses_unknown_agent_and_missing_cwd(env):
    with pytest.raises(RpcError) as ei:
        await env.chat.start(cwd=env.cwd, agent="aider")  # terminal only: no structured session
    assert ei.value.code == ErrorCode.INVALID_PARAMS
    with pytest.raises(RpcError) as ei:
        await env.chat.start(cwd=env.cwd, agent="no-such-agent")
    assert ei.value.code == ErrorCode.INVALID_PARAMS
    with pytest.raises(RpcError) as ei:
        await env.chat.start(cwd=env.cwd + "/missing", agent="fake")
    assert ei.value.code == ErrorCode.NOT_FOUND


async def test_only_owner_answers_cards(env):
    chat = await env.chat.start(cwd=env.cwd, agent="fake", prompt="!bash echo x")
    rid = (await env.wait_event(chat.id, "permission_request"))["data"]["request_id"]
    params = {"chat_id": chat.id, "request_id": rid, "decision": {"decision": "allow_once"}}
    with pytest.raises(RpcError) as ei:
        await env.daemon.invoke("chat.permission.respond", params, caller=f"chat:{chat.id}")
    assert ei.value.code == ErrorCode.REFUSED
    await env.daemon.invoke("chat.permission.respond", params)
    await finished(env, chat.id)


async def test_restart_expires_requests_and_resumes_lazily(env):
    calls = []
    chat = await env.chat.start(cwd=env.cwd, agent="fake", prompt="first")
    await finished(env, chat.id)
    psid = env.chat.get(chat.id).provider_session_id
    await env.chat.send(chat.id, "!bash echo hold")
    rid = (await env.wait_event(chat.id, "permission_request"))["data"]["request_id"]

    # daemon restart: the old service goes away with its SDK client and callback
    await chat_rpc.shutdown(env.daemon)
    await chat_rpc.setup(env.daemon)
    mgr = env.chat
    real = mgr.client_factory

    def spy(**kw):
        calls.append(kw)
        return real(**kw)

    mgr.client_factory = spy
    row = env.daemon.store.conn.execute(
        "SELECT status FROM chat_requests WHERE request_id=?", (rid,)
    ).fetchone()
    assert row["status"] == "expired"
    assert env.att.entries() == []
    assert mgr.status(chat.id) == ChatTurnStatus.INTERRUPTED
    assert env.events(chat.id, "permission_resolved")[-1]["data"]["decision"] == "canceled"

    await mgr.send(chat.id, "after restart")
    await finished(env, chat.id, 3)
    assert calls[0]["resume"] == psid
    assert calls[0]["env"]["PEPO_CALLER"] == f"chat:{chat.id}"
    assert mgr.get(chat.id).provider_session_id == psid


async def test_interrupt_while_connecting_does_not_send_the_message(env):
    """Esc before the SDK client is connected: the turn ends at once as a cancellation and the
    message is never sent (it used to run in full, or be cut after the grace period)."""
    import asyncio

    mgr = env.chat
    mgr.interrupt_grace_s = 30.0
    real = mgr.client_factory
    gate = asyncio.Event()
    clients = []

    def slow(**kw):
        c = real(**kw)
        orig = c.connect

        async def connect(*a, **k):
            await gate.wait()
            return await orig(*a, **k)

        c.connect = connect
        clients.append(c)
        return c

    mgr.client_factory = slow
    chat = await mgr.start(cwd=env.cwd, agent="fake", prompt="hello")
    await env.wait_event(chat.id, "turn_started")
    stop = asyncio.get_running_loop().create_task(mgr.interrupt(chat.id))
    await asyncio.sleep(0.05)
    gate.set()
    await asyncio.wait_for(stop, 5)
    fin = await finished(env, chat.id)
    assert fin["data"]["outcome"] == "cancellation"
    assert not env.events(chat.id, "assistant_text")
    assert mgr.status(chat.id) == ChatTurnStatus.INTERRUPTED
    # the connected client is kept and the next message works
    await mgr.send(chat.id, "again")
    assert (await finished(env, chat.id, 2))["data"]["outcome"] == "success"
    assert len(clients) == 1


async def test_release_and_idle_reaper_stop_the_agent_process_and_resume_later(env):
    """v2.4: run chats and idle chats do not keep an agent process; the next message resumes."""
    mgr = env.chat
    chat = await mgr.start(cwd=env.cwd, agent="fake", prompt="one")
    await finished(env, chat.id)
    assert mgr._rt[chat.id].client is not None
    await mgr.release(chat.id)
    assert mgr._rt[chat.id].client is None
    psid = mgr.get(chat.id).provider_session_id
    calls = []
    real = mgr.client_factory

    def spy(**kw):
        calls.append(kw)
        return real(**kw)

    mgr.client_factory = spy
    await mgr.send(chat.id, "two")
    await finished(env, chat.id, 2)
    assert calls and calls[0]["resume"] == psid
    mgr.idle_close_s = 60
    assert await mgr.reap_idle() == 0  # just used
    import time

    assert await mgr.reap_idle(now=time.monotonic() + 61) == 1
    assert mgr._rt[chat.id].client is None
