"""Chat-mode agents follow their chat (no hooks): the real chat service with the fake transport
drives agent_sessions state, list status, last text and agent.status news."""

from __future__ import annotations

import shutil

import pytest

from pepo.contracts.models import PermissionDecision
from pepo.contracts.testing import FakeDaemon
from tests.chat.conftest import wait_until
from tests.pty._server import short_socket_dir

from .conftest import FakeAttention, FakeWorkspace


@pytest.fixture
async def chat_env(tmp_path, monkeypatch):
    sock = short_socket_dir()
    monkeypatch.setenv("PEPO_SOCKET", str(sock / "s.sock"))
    monkeypatch.delenv("PEPO_CHAT_FAKE", raising=False)
    d = FakeDaemon.open(tmp_path)
    ws = FakeWorkspace(d, tmp_path / "wt")
    ws.add("wt_main", "wk-main")
    att = FakeAttention()
    d.register_service("workspace", ws)
    d.register_service("attention", att)
    await d.setup_modules("agents", "chat")
    d.service("agents").attention()  # what the call_soon in agents setup does
    yield d, att
    import pepo.chat.rpc as chat_rpc

    await chat_rpc.shutdown(d)
    d.service("agents").shutdown()
    d.store.conn.close()
    shutil.rmtree(sock, ignore_errors=True)


def statuses(d: FakeDaemon, sid: str) -> list[tuple[str, str | None]]:
    return [
        (e["agent"]["list_status"], e["transition"])
        for e in d.events_of("agent.status")
        if e["agent"]["id"] == sid
    ]


async def test_chat_agent_follows_its_chat(chat_env):
    d, att = chat_env
    agents, chat = d.service("agents"), d.service("chat")
    agents.done_quiet_ms = 0
    ag = await agents.launch(
        worktree_id="wt_main",
        agent="fake",
        mode="chat",
        prompt="!bash echo hi\n!say all done",
        permission_mode="default",  # v2.9: without it a chat follows the Permissions setting
    )
    sid, cid = ag.id, ag.chat_session_id
    req = await wait_until(
        lambda: [
            e
            for t, e in d.events
            if t == "chat.event" and e["event"]["kind"] == "permission_request"
        ]
    )
    row = agents.get(sid)
    assert (row.state, row.list_status) == ("waiting", "permission")
    assert row.last_tool == "Bash" and row.last_text.startswith("Bash: ")
    assert ("permission", "needs-input") in statuses(d, sid)
    # Needs you: one entry, the chat's card, pointing at the agent
    entries = att.entries()
    assert [(e.kind, e.agent_session_id) for e in entries] == [("permission", sid)]
    assert any(r["kind"] == "needs_you" and r["subject"] == f"agent:{sid}" for r in att.records)

    rid = req[0]["event"]["data"]["request_id"]
    await chat.respond_permission(cid, rid, PermissionDecision(decision="allow_once"))
    await wait_until(lambda: agents.get(sid).list_status == "done")
    row = agents.get(sid)
    assert row.state == "done" and row.last_text == "all done"
    assert row.provider_session_id == chat.get(cid).provider_session_id
    assert statuses(d, sid)[-1] == ("done", "turn-finished")
    assert any(r["kind"] == "done" and r["subject"] == f"agent:{sid}" for r in att.records)

    # a question card is "waiting", a failed turn is "failed" + errored (recorded once, by chat)
    await chat.send(cid, "!ask Which?|A|B")
    await wait_until(lambda: agents.get(sid).list_status == "waiting")
    assert agents.get(sid).last_text == "Which?"
    await chat.interrupt(cid)
    await wait_until(lambda: agents.get(sid).list_status == "interrupted")
    await chat.send(cid, "!fail boom")
    await wait_until(lambda: agents.get(sid).list_status == "failed")
    assert statuses(d, sid)[-1] == ("failed", "errored")
    assert agents.get(sid).last_text == "boom"
    failed = [r["subject"] for r in att.records if r["kind"] == "failed"]
    assert failed == [f"chat:{cid}"]


async def test_chat_worker_is_named_by_its_task(chat_env):
    """A chat-mode worker starts with its TASK block's first line, not the preamble."""
    from pepo.orchestration.text import build_dispatch_preamble

    d, _ = chat_env
    prompt = build_dispatch_preamble(
        task_id="task_none", dispatch_id="dsp_1", task_spec="Check the add bug", chat=True
    )
    ag = await d.service("agents").launch(
        worktree_id="wt_main", agent="fake", mode="chat", prompt=prompt
    )
    assert ag.last_text == "Check the add bug"
