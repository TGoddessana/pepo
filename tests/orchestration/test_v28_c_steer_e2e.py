"""Mail to a working terminal agent on a real daemon and PTY (docs/07 section 4, scene 9): the
fake agent's "steer" scenario draws Claude's prompt box and takes keys while it works."""

from __future__ import annotations

import asyncio
import json

import pytest

from pepo.client import AsyncClient
from pepo.daemon.testing import running_daemon
from tests.orchestration.test_e2e import fast_fake, rows, screen, setup_project, wait_for  # noqa: F401


@pytest.fixture
def steer(fast_fake, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_AGENT_SCENARIO", "steer")
    (tmp_path / "tr").mkdir()
    monkeypatch.setenv("FAKE_AGENT_TRANSCRIPT_DIR", str(tmp_path / "tr"))


def names(daemon, sid) -> list[str]:
    return [
        r["event_name"]
        for r in rows(daemon, "SELECT event_name FROM hook_events WHERE agent_session_id=?", sid)
    ]


async def start(client, daemon, tmp_path, spec):
    wt = await setup_project(client, tmp_path)
    res = await client.call(
        "orchestration.worker-start", {"spec": spec, "agent": "fake", "worktree_id": wt["id"]}
    )
    tid = res["dispatch"]["terminal_id"]
    await wait_for(
        lambda: "UserPromptSubmit" in names(daemon, res["agent_session_id"]), what="turn"
    )
    return res, tid


async def send(client, res, **kw):
    return await client.call(
        "orchestration.send", {"to": f"dispatch:{res['dispatch']['id']}", "subject": "s", **kw}
    )


async def test_mail_reaches_a_working_agent_in_the_same_turn(tmp_path, steer):
    async with running_daemon(tmp_path) as (daemon, sock):
        client = await AsyncClient(socket_path=sock, client="test").connect()
        try:
            res, tid = await start(client, daemon, tmp_path, "long work")
            sid = res["agent_session_id"]
            await wait_for(lambda: "❯" in screen(daemon, tid), what="the prompt box")
            await send(client, res, subject="Use email login")
            await wait_for(lambda: "Subject: Use email login" in screen(daemon, tid), what="mail")
            assert not {"Stop", "Interrupt"} & set(names(daemon, sid))  # still the first turn
            # worker-read finds the transcript the hooks named
            out = await client.call(
                "orchestration.worker-read", {"dispatch_id": res["dispatch"]["id"]}
            )
            assert out["source"] == "transcript" and out["fallback_reason"] is None
            assert any("You are a dispatched worker" in e["text"] for e in out["entries"])
        finally:
            await client.close()


async def test_interrupt_stops_the_turn_once_then_mail_is_the_next_turn(tmp_path, steer):
    async with running_daemon(tmp_path) as (daemon, sock):
        client = await AsyncClient(socket_path=sock, client="test").connect()
        try:
            res, tid = await start(client, daemon, tmp_path, "long work")
            sid = res["agent_session_id"]
            await wait_for(lambda: "❯" in screen(daemon, tid), what="the prompt box")
            sent = await send(client, res, subject="Stop that", interrupt=True)
            assert sent["interrupt"] == "stop requested"
            await wait_for(lambda: "Subject: Stop that" in screen(daemon, tid), what="mail")
            got = names(daemon, sid)
            assert got.count("Interrupt") == 1
            assert got.index("Interrupt") < len(got) - 1 - got[::-1].index("UserPromptSubmit")
            # the stopped turn is not told as "stopped without reporting"; the mail's own turn may be
            last = "SELECT MAX(at) AS at FROM hook_events WHERE event_name='UserPromptSubmit'"
            at = rows(daemon, last)[0]["at"]
            assert not rows(
                daemon, "SELECT 1 FROM messages WHERE type='escalation' AND created_at < ?", at
            )
        finally:
            await client.close()


async def test_interrupt_never_answers_a_permission_prompt(tmp_path, steer):
    async with running_daemon(tmp_path) as (daemon, sock):
        client = await AsyncClient(socket_path=sock, client="test").connect()
        try:
            res, tid = await start(client, daemon, tmp_path, "!perm work")
            sid = res["agent_session_id"]
            await wait_for(lambda: "Do you want to proceed?" in screen(daemon, tid), what="dialog")
            daemon.service("orchestration").hold_recheck_s = 0.1
            sent = await send(client, res, subject="Hurry", interrupt=True)
            assert sent["interrupt"] == "unavailable; sent as normal mail"
            assert "needs a person" in sent["warnings"][0]
            await asyncio.sleep(0.5)
            assert "Do you want to proceed?" in screen(daemon, tid)
            assert "Interrupt" not in names(daemon, sid)
            assert rows(
                daemon, "SELECT 1 FROM messages WHERE subject='Hurry' AND delivered_at IS NULL"
            )
            # the person allows it: the mail follows without another send
            await daemon.service("pty").send(tid, b"\r")
            await wait_for(lambda: "Subject: Hurry" in screen(daemon, tid), what="held mail")
        finally:
            await client.close()


async def test_the_users_draft_is_left_alone(tmp_path, steer):
    async with running_daemon(tmp_path) as (daemon, sock):
        client = await AsyncClient(socket_path=sock, client="test").connect()
        try:
            res, tid = await start(client, daemon, tmp_path, "long work")
            await wait_for(lambda: "❯" in screen(daemon, tid), what="the prompt box")
            await daemon.service("pty").send(tid, b"my own words")
            await wait_for(lambda: "❯ my own words" in screen(daemon, tid), what="the draft")
            sent = await send(client, res, interrupt=True)
            assert sent["interrupt"] == "unavailable; sent as normal mail"
            assert "typed text" in sent["warnings"][0]
            assert "You have" not in screen(daemon, tid)
        finally:
            await client.close()


async def test_a_waiting_check_whose_client_died_takes_no_mail(tmp_path, steer):
    async with running_daemon(tmp_path) as (daemon, sock):
        reader, writer = await asyncio.open_unix_connection(str(sock))
        msg = {"jsonrpc": "2.0", "id": 1, "method": "orchestration.check", "params": {"wait": True}}
        writer.write((json.dumps(msg) + "\n").encode())
        await writer.drain()
        orch = daemon.service("orchestration")
        await wait_for(lambda: orch._waiters.get("owner"), what="the waiter")
        writer.close()
        client = await AsyncClient(socket_path=sock, client="test").connect()
        try:
            await wait_for(lambda: not orch._waiters.get("owner"), timeout=5, what="its end")
            sent = await client.call("orchestration.send", {"to": "owner", "subject": "late"})
            got = rows(daemon, "SELECT read FROM messages WHERE id=?", sent["message"]["id"])
            assert got[0]["read"] == 0
        finally:
            await client.close()


async def test_interrupt_of_a_chat_worker_loses_no_mail(tmp_path, steer):
    """Scene 8 with the real ChatService."""
    async with running_daemon(tmp_path) as (daemon, sock):
        client = await AsyncClient(socket_path=sock, client="test").connect()
        try:
            wt = await setup_project(client, tmp_path)
            p = {"spec": "!sleep 30", "agent": "fake", "mode": "chat", "worktree_id": wt["id"]}
            res = await client.call("orchestration.worker-start", p)
            chat = res["dispatch"]["chat_session_id"]

            def events(kind):
                q = "SELECT data FROM chat_events WHERE chat_id=? AND kind=? ORDER BY seq"
                return [json.loads(r["data"]) for r in rows(daemon, q, chat, kind)]

            await wait_for(lambda: events("turn_started"), what="the turn")
            await send(client, res, subject="one")
            await send(client, res, subject="two")
            sent = await send(client, res, subject="three", interrupt=True)
            assert sent["interrupt"] == "stopped current turn"

            def seen():
                said = " ".join(e["text"] for e in events("assistant_text"))
                return all(f"Subject: {s}" in said for s in ("one", "two", "three"))

            await wait_for(seen, what="three answered messages")
            outcomes = [e["outcome"] for e in events("turn_finished")]
            assert outcomes[0] == "cancellation"
            first = rows(daemon, "SELECT * FROM messages WHERE type='escalation'")
            done = "SELECT MIN(at) AS at FROM chat_events WHERE chat_id=? AND kind='assistant_text'"
            at = rows(daemon, done, chat)[0]["at"]
            assert all(m["created_at"] >= at for m in first)  # the stopped turn told no one
        finally:
            await client.close()
