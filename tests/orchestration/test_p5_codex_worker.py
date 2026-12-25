"""Codex workers through the app-server (contracts v2.12, docs/10 section 1): a real daemon, the
chat service and tools/fake-codex-app-server. What ROADMAP called "Codex worker: known limits"
(state unread, questions unanswered, stops unseen, no interrupt) is checked here one by one."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from pepo.client import AsyncClient
from pepo.daemon.testing import running_daemon
from tests.waiting import patience

from .test_e2e import fast_fake, rows, setup_project, wait_for  # noqa: F401

AGENT = "fake-codex"


@pytest.fixture
async def codex(tmp_path, fast_fake):  # noqa: F811
    async with running_daemon(tmp_path) as (daemon, sock):
        client = await AsyncClient(socket_path=sock, client="test").connect()
        wt = await setup_project(client, tmp_path)

        async def begin(spec: str, **more) -> dict:
            res = await client.call(
                "orchestration.worker-start",
                {"spec": spec, "agent": AGENT, "worktree_id": wt["id"], **more},
            )
            return res

        async def show(did: str) -> dict:
            return await client.call("orchestration.worker-show", {"dispatch_id": did})

        def texts(chat_id: str) -> list[str]:
            import json

            sql = "SELECT data FROM chat_events WHERE chat_id=? AND kind='assistant_text' ORDER BY seq"
            return [json.loads(r["data"])["text"] for r in rows(daemon, sql, chat_id)]

        yield SimpleNamespace(
            daemon=daemon, client=client, begin=begin, show=show, texts=texts, wt=wt
        )
        await client.close()


async def test_a_codex_worker_is_a_chat_and_its_state_is_read(codex):
    res = await codex.begin("!say on it\n!sleep 30")
    d = res["dispatch"]
    assert d["mode"] == "chat" and d["agent"] == AGENT and d["chat_session_id"]
    assert not any("cannot read" in w for w in res.get("warnings") or [])
    await wait_for(lambda: codex.texts(d["chat_session_id"]), what="its first words")
    seen = await codex.show(d["id"])
    assert (seen["liveness"], seen["phase"]) == ("live", "working")
    assert seen["agent_status"] == "working" and not seen["warnings"]
    # its transcript is read like any chat worker's
    out = await codex.client.call("orchestration.worker-read", {"dispatch_id": d["id"]})
    assert out["source"] == "transcript" and any("on it" in str(e) for e in out["entries"])
    # and it can be stopped: the turn is interrupted, not left running
    stopped = await codex.client.call("orchestration.worker-stop", {"dispatch_id": d["id"]})
    assert stopped["state"] == "stopped"
    await wait_for(
        lambda: rows(
            codex.daemon,
            "SELECT 1 FROM chat_events WHERE chat_id=? AND kind='turn_finished'",
            d["chat_session_id"],
        ),
        what="the end of its turn",
    )


async def test_its_approval_is_answered_by_the_coordinator_with_the_reason(codex):
    from pepo.settings import update_settings

    update_settings(codex.daemon.paths, {"worker_permission": "ask"})
    res = await codex.begin("!bash rm -rf build\n!say moving on")
    d = res["dispatch"]

    async def waiting():
        seen = await codex.show(d["id"])
        return seen if seen["approvals"] else None

    seen = None
    for _ in patience():
        seen = await waiting()
        if seen:
            break
        import asyncio

        await asyncio.sleep(0.05)
    assert seen, "the approval never opened"
    assert seen["phase"] == "waiting" and seen["waiting"]["kind"] == "permission"
    approval = seen["approvals"][0]
    assert approval["tool"] == "Bash" and "rm -rf build" in str(approval)
    assert "deny" in approval["allowed_actions"]
    answered = await codex.client.call(
        "orchestration.deny",
        {"dispatch_id": d["id"], "approval_id": approval["id"], "reason": "keep the build"},
    )
    assert answered["approval"]["state"] == "answered"
    assert answered["approval"]["decision"] == "deny"
    # the reason went with the answer (turn/steer), not as separate mail
    assert answered["approval"]["reason_delivered"] is True
    await wait_for(
        lambda: "moving on" in codex.texts(d["chat_session_id"]), what="the rest of its turn"
    )
    said = codex.texts(d["chat_session_id"])
    # Codex was told why, inside the same turn (turn/steer)
    assert any("keep the build" in s for s in said), said


async def test_mail_wakes_a_resting_codex_worker(codex):
    res = await codex.begin("!say first task done")
    d = res["dispatch"]
    cid = d["chat_session_id"]
    await wait_for(
        lambda: rows(
            codex.daemon, "SELECT 1 FROM chat_events WHERE chat_id=? AND kind='turn_finished'", cid
        ),
        what="its first turn",
    )
    seen = await codex.show(d["id"])
    assert seen["phase"] == "idle" and seen["liveness"] == "live"
    await codex.client.call(
        "orchestration.send",
        {"to": f"dispatch:{d['id']}", "subject": "one more thing", "body": "also update docs"},
    )
    await wait_for(
        lambda: (
            len(
                rows(
                    codex.daemon,
                    "SELECT 1 FROM chat_events WHERE chat_id=? AND kind='turn_started'",
                    cid,
                )
            )
            >= 2
        ),
        what="the turn its mail starts",
    )


async def test_a_terminal_can_still_be_asked_for_and_says_what_it_cannot_do(codex, monkeypatch):
    # no Codex TUI here: the start fails on the missing program, after the mode was decided
    with pytest.raises(Exception) as ei:
        await codex.begin("x", agent="aider", mode="terminal")
    assert "not installed" in str(ei.value)
    with pytest.raises(Exception, match="no structured session"):
        await codex.begin("x", agent="aider", mode="chat")
