"""Chat sessions through a real daemon (running_daemon) and the socket, with the fake transport."""

from __future__ import annotations

import asyncio
import sys
from typing import Any

import pytest

from pepo.client import AsyncClient
from pepo.contracts.ids import now_ms
from pepo.contracts.models import Worktree
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.daemon.testing import running_daemon

from .conftest import wait_until

MODULES = ["store", "notify", "attention", "pty", "agents", "chat"]


class Feed:
    """An owner client that records chat.event and needs_you.changed pushes."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.client: AsyncClient | None = None

    def __call__(self, topic: str, seq: int, data: dict[str, Any]) -> None:
        self.events.append((topic, data))

    def chat(self, cid: str, kind: str) -> list[dict[str, Any]]:
        return [
            d["event"]
            for t, d in self.events
            if t == "chat.event" and d["event"]["chat_id"] == cid and d["event"]["kind"] == kind
        ]

    async def wait(self, cid: str, kind: str, n: int = 1) -> dict[str, Any]:
        await wait_until(lambda: len(self.chat(cid, kind)) >= n)
        return self.chat(cid, kind)[n - 1]

    def needs(self) -> list[dict[str, Any]]:
        evs = [d for t, d in self.events if t == "needs_you.changed"]
        return evs[-1]["entries"] if evs else []


@pytest.fixture
async def daemon(tmp_path, monkeypatch):
    monkeypatch.delenv("PEPO_CHAT_FAKE", raising=False)
    async with running_daemon(tmp_path, modules=MODULES) as (d, sock):
        feed = Feed()
        c = await AsyncClient(socket_path=sock, client="test").connect(feed)
        await c.subscribe(["chat.event", "needs_you.changed"])
        feed.client = c
        work = tmp_path / "work"
        work.mkdir()
        yield d, sock, c, feed, str(work)
        await c.close()


async def test_permission_flow_needs_you_allow_and_deny(daemon):
    d, sock, c, feed, cwd = daemon
    chat = await c.call(
        "chat.start", {"cwd": cwd, "agent": "fake", "prompt": "!bash echo one\n!say ok"}
    )
    cid = chat["id"]
    req = await feed.wait(cid, "permission_request")
    rid = req["data"]["request_id"]
    await wait_until(lambda: feed.needs())
    assert [(e["kind"], e["ref"], e["chat_id"]) for e in feed.needs()] == [("permission", rid, cid)]
    listed = await c.call("needs_you.list", {})
    assert [e["ref"] for e in listed["entries"]] == [rid]

    await c.call(
        "chat.permission.respond",
        {"chat_id": cid, "request_id": rid, "decision": {"decision": "allow_once"}},
    )
    fin = await feed.wait(cid, "turn_finished")
    assert fin["data"]["outcome"] == "success"
    assert feed.chat(cid, "tool_result")[0]["data"]["text"] == "one"
    assert (await c.call("needs_you.list", {}))["entries"] == []

    await c.call("chat.send", {"chat_id": cid, "text": "!bash echo two"})
    rid2 = (await feed.wait(cid, "permission_request", 2))["data"]["request_id"]
    await c.call(
        "chat.permission.respond",
        {
            "chat_id": cid,
            "request_id": rid2,
            "decision": {"decision": "deny", "message": "use the test db"},
        },
    )
    await feed.wait(cid, "turn_finished", 2)
    res = feed.chat(cid, "tool_result")[1]["data"]
    assert res["is_error"] and res["text"].endswith("use the test db")

    hist = await c.call("chat.history", {"chat_id": cid})
    assert hist["chat"]["status"] == "done"
    assert [e["seq"] for e in hist["events"]] == list(range(1, len(hist["events"]) + 1))


async def test_question_answer_and_interrupt_cancels_card(daemon):
    d, sock, c, feed, cwd = daemon
    cid = (
        await c.call("chat.start", {"cwd": cwd, "agent": "fake", "prompt": "!ask Branch?|main|rel"})
    )["id"]
    q = await feed.wait(cid, "question")
    await wait_until(lambda: [e["kind"] for e in feed.needs()] == ["question"])
    await c.call(
        "chat.question.answer",
        {"chat_id": cid, "request_id": q["data"]["request_id"], "answers": {"Branch?": "rel"}},
    )
    await feed.wait(cid, "turn_finished")
    assert '"Branch?"="rel"' in feed.chat(cid, "tool_result")[0]["data"]["text"]

    await c.call("chat.send", {"chat_id": cid, "text": "!bash echo never"})
    rid = (await feed.wait(cid, "permission_request"))["data"]["request_id"]
    await c.call("chat.interrupt", {"chat_id": cid})
    fin = await feed.wait(cid, "turn_finished", 2)
    assert fin["data"]["outcome"] == "cancellation"
    resolved = feed.chat(cid, "permission_resolved")[-1]["data"]
    assert resolved == {"request_id": rid, "decision": "canceled"}
    await wait_until(lambda: feed.needs() == [])
    with pytest.raises(RpcError) as ei:
        await c.call(
            "chat.permission.respond",
            {"chat_id": cid, "request_id": rid, "decision": {"decision": "allow_once"}},
        )
    assert ei.value.code == ErrorCode.BAD_STATE


async def test_send_during_turn_is_queued(daemon):
    d, sock, c, feed, cwd = daemon
    cid = (
        await c.call("chat.start", {"cwd": cwd, "agent": "fake", "prompt": "!sleep 0.3\n!say a"})
    )["id"]
    await feed.wait(cid, "turn_started")
    await c.call("chat.send", {"chat_id": cid, "text": "b"})
    assert feed.chat(cid, "user_message")[-1]["data"]["queued"] is True
    await feed.wait(cid, "turn_finished", 2)
    assert [e["data"]["text"] for e in feed.chat(cid, "assistant_text")] == ["a", "echo: b"]


HELLO_SCRIPT = """
import os
from pepo.client import SyncClient
with SyncClient(client="agent") as c:
    r = c.call("system.hello", {"client": "agent", "caller": os.environ["PEPO_CALLER"],
                                "token": os.environ["PEPO_CALLER_TOKEN"]})
    print("caller=" + r["caller"])
"""


async def test_caller_token_accepted_by_system_hello(daemon, tmp_path):
    d, sock, c, feed, cwd = daemon
    script = tmp_path / "hello.py"
    script.write_text(HELLO_SCRIPT)
    cid = (
        await c.call(
            "chat.start",
            {
                "cwd": cwd,
                "agent": "fake",
                "permission_mode": "acceptEdits",
                "prompt": f"!bash {sys.executable} {script}",
            },
        )
    )["id"]
    await feed.wait(cid, "turn_finished")
    res = feed.chat(cid, "tool_result")[0]["data"]
    assert res == {
        "tool_use_id": res["tool_use_id"],
        "is_error": False,
        "text": f"caller=chat:{cid}",
    }

    # a wrong token is refused
    token = d.store.conn.execute(
        "SELECT caller_token FROM chat_sessions WHERE id=?", (cid,)
    ).fetchone()[0]
    bad = AsyncClient(socket_path=sock, client="agent")
    await bad.connect()
    with pytest.raises(RpcError) as ei:
        await bad.call("system.hello", {"client": "agent", "caller": f"chat:{cid}", "token": "x"})
    assert ei.value.code == ErrorCode.REFUSED
    ok = await bad.call(
        "system.hello", {"client": "agent", "caller": f"chat:{cid}", "token": token}
    )
    assert ok["caller"] == f"chat:{cid}"
    # and a chat cannot approve its own cards
    with pytest.raises(RpcError) as ei:
        await bad.call(
            "chat.permission.respond",
            {"chat_id": cid, "request_id": "x", "decision": {"decision": "allow_once"}},
        )
    assert ei.value.code == ErrorCode.REFUSED
    await bad.close()


class _Workspace:
    def __init__(self, daemon, root):
        self.daemon = daemon
        self.root = root
        self.wts: dict[str, Worktree] = {}

    def add(self, wid: str) -> Worktree:
        path = self.root / wid
        path.mkdir(parents=True)
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO projects(id, name, path, created_at) VALUES (?,?,?,?)",
                ("prj_t", "t", str(self.root), now_ms()),
            )
            c.execute(
                "INSERT INTO worktrees(id, project_id, name, path, branch, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (wid, "prj_t", wid, str(path), wid, now_ms()),
            )
        wt = Worktree(
            id=wid, project_id="prj_t", name=wid, path=str(path), branch=wid, created_at=now_ms()
        )
        self.wts[wid] = wt
        return wt

    def get_worktree(self, wid: str) -> Worktree | None:
        return self.wts.get(wid)


async def test_agent_launch_chat_mode_uses_chat_service(daemon, tmp_path):
    """Lane C's _launch_chat calls service('chat').start(...): check it works end to end."""
    d, sock, c, feed, cwd = daemon
    ws = _Workspace(d, tmp_path / "wts")
    d.register_service("workspace", ws)
    wt = ws.add("wt_chat")
    ag = await c.call(
        "agent.launch",
        {
            "worktree_id": wt.id,
            "agent": "fake",
            "mode": "chat",
            "prompt": "!bash pwd",
            "permission_mode": "default",
        },
    )
    assert ag["mode"] == "chat" and ag["chat_session_id"]
    cid = ag["chat_session_id"]
    chat = (await c.call("chat.history", {"chat_id": cid}))["chat"]
    assert chat["cwd"] == wt.path and chat["agent"] == "fake" and chat["owner"] == "user"
    req = await feed.wait(cid, "permission_request")
    await wait_until(lambda: feed.needs())
    entry = feed.needs()[0]
    assert entry["chat_id"] == cid and entry["agent_session_id"] == ag["id"]
    await c.call(
        "chat.permission.respond",
        {
            "chat_id": cid,
            "request_id": req["data"]["request_id"],
            "decision": {"decision": "allow_once"},
        },
    )
    await feed.wait(cid, "turn_finished")
    out = feed.chat(cid, "tool_result")[0]["data"]["text"]
    assert out.endswith("wt_chat")
    # agent.stop on a chat agent interrupts the chat and ends the agent row
    await c.call("chat.send", {"chat_id": cid, "text": "!sleep 5"})
    await feed.wait(cid, "turn_started", 2)
    await c.call("agent.stop", {"agent_session_id": ag["id"]})
    assert (await feed.wait(cid, "turn_finished", 2))["data"]["outcome"] == "cancellation"
    await asyncio.sleep(0)
