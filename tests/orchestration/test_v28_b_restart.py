"""After a daemon start (docs/07 scene 13): a cut worker goes on or its coordinator is told."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from pepo.contracts.ids import now_ms
from pepo.orchestration.restart import RESTART_CONTINUE

from .v28_b import done, start


async def restart(life) -> None:
    """The daemon stops and starts: a new Orchestrator over the same rows."""
    await life.orch.shutdown()
    await life.env.d.setup_modules("orchestration")
    life.orch = life.env.orch = life.env.d.service("orchestration")
    for b in (life.orch.backends.terminal, life.orch.backends.unobserved):
        b.paste_enter_delay_s = 0.0
    await life.orch.idle()


async def working(life, **kw):
    kw.setdefault("worktree_id", "wt_a")
    res = await start(life.env, **kw)
    await life.works(res)
    return res


def lose(life, res, *, cut: bool = True, exit_code=None) -> None:
    """Its terminal is gone, and no daemon was there to see it."""
    life.orch._closed = True
    life.end(life.row(res)["agent_session_id"], cut=cut, exit_code=exit_code)


def event(life, res, kind: str, data: dict) -> int:
    cid = life.row(res)["chat_session_id"]
    with life.env.d.store.tx() as c:
        c.execute(
            "INSERT INTO chat_events(chat_id, seq, kind, data, at) SELECT ?,"
            " COALESCE(MAX(seq), 0) + 1, ?, ?, ? FROM chat_events WHERE chat_id=?",
            (cid, kind, json.dumps(data), now_ms(), cid),
        )
        seq = c.execute("SELECT MAX(seq) FROM chat_events WHERE chat_id=?", (cid,)).fetchone()[0]
    pushed = {"chat_id": cid, "seq": seq, "kind": kind, "data": data, "at": now_ms()}
    life.env.d.publish("chat.event", {"event": pushed})
    return seq


def turn(life, res, sent_at: int) -> None:
    """A whole turn that takes the message stored at that seq."""
    event(life, res, "turn_started", {"message": sent_at})
    event(life, res, "turn_finished", {"outcome": "success"})


def chat_events(life) -> None:
    """Make the fake chat keep its history, as ChatService does."""
    chat, send = life.env.chat, life.env.chat.send

    def append(chat_id: str, kind: str, data: dict):
        event(life, next(d for d in life.all() if d.chat_session_id == chat_id), kind, data)
        return SimpleNamespace(kind=kind, data=data)

    async def stored(chat_id, text, author=None, *, display=None):
        append(chat_id, "user_message", {"text": text, **({"author": author} if author else {})})
        await send(chat_id, text, author, display=display)

    chat.append_event, chat.send = append, stored


async def test_a_lost_terminal_worker_goes_on_in_its_conversation(life):
    res = await working(life, model="opus", effort="high")
    old = res.dispatch.assignee_handle
    q = await life.env.call("orchestration.ask", {"question": "Which?", "timeout_s": 0}, caller=old)
    assert q.answer is None
    mail = await life.send(res, "use email login")
    lose(life, res, exit_code=129)  # a hangup: the machine went down
    await restart(life)
    kw = life.env.agents.launched[-1]
    assert len(life.env.agents.launched) == 2
    assert kw["resume"] == f"conv-{res.agent_session_id}" and kw["prompt"] == RESTART_CONTINUE
    assert (kw["model"], kw["effort"], kw["worktree_id"]) == ("opus", "high", "wt_a")
    d = life.d(res)
    assert d.status == "dispatched" and d.worker_state == "ready" and d.assignee_handle != old
    assert d.failure_count == 0 and life.escalations() == []
    (m,) = [m for m in life.env.messages(d.assignee_handle) if m["id"] == mail.id]
    assert not m["read"]
    # the answer to its question reaches where it runs now
    (asked,) = [m for m in life.env.messages() if m["type"] == "question"]
    ans = await life.env.call(
        "orchestration.reply",
        {"message_id": asked["id"], "body": "A"},
        caller=life.env.coord_handle,
    )
    assert ans.message.to_handle == d.assignee_handle
    assert not [s for s in life.escalations() if s.startswith("Mail did not")]
    # it can still report, and a third start leaves it alone
    await restart(life)
    assert len(life.env.agents.launched) == 2
    await done(life.env, d)
    assert life.d(res).status == "completed"


async def test_a_second_loss_is_told_not_resumed_again(life):
    res = await working(life)
    lose(life, res)
    await restart(life)
    assert life.d(res).status == "dispatched"
    lose(life, res)
    await restart(life)
    assert len(life.env.agents.launched) == 2
    d = life.d(res)
    assert (d.status, d.failure_count, d.termination_reason) == ("failed", 0, "restarted")
    assert life.escalations() == ["Worker lost without reporting"]
    body = life.env.messages(life.env.coord_handle)[-1]["body"]
    assert "pepo resumes a worker once" in body and f"--retry-of {d.id}" in body
    await restart(life)
    assert life.escalations() == ["Worker lost without reporting"]


async def test_one_at_rest_comes_back_without_a_word(life):
    res = await working(life)
    await life.rests(res)
    assert life.escalations() == ["Worker stopped without reporting"]
    lose(life, res, cut=False)
    await restart(life)
    assert life.env.agents.launched[-1]["prompt"] is None
    assert life.d(res).status == "dispatched" and len(life.escalations()) == 1


async def test_with_the_setting_off_the_coordinator_hears_it(life):
    life.setting(resume_work_on_restart=False)
    res = await working(life)
    lose(life, res)
    await restart(life)
    assert len(life.env.agents.launched) == 1
    assert life.d(res).status == "failed" and life.escalations() == [
        "Worker lost without reporting"
    ]
    life.setting(resume_work_on_restart=True)
    assert (await life.send(res, "go on")).delivery == "reopened"  # nothing is lost


async def test_one_that_cannot_be_resumed_is_told(life, monkeypatch):
    res = await working(life, agent="aider")
    lose(life, res)
    two = await working(life)
    life.env.agents.fail_next = True
    lose(life, two)
    await restart(life)
    assert life.escalations() == ["Worker lost without reporting"] * 2
    bodies = " ".join(m["body"] for m in life.env.messages(life.env.coord_handle))
    assert "its conversation cannot be resumed" in bodies and "fake agent missing" in bodies


async def test_one_the_pty_host_kept_is_left_alone(life):
    res = await working(life)
    silent = await working(life)
    with life.env.d.store.tx() as c:  # its turn ended while no daemon listened
        c.execute(
            "UPDATE agent_sessions SET state='done', list_status='done', state_at=? WHERE id=?",
            (now_ms(), silent.agent_session_id),
        )
    await restart(life)
    await restart(life)
    assert len(life.env.agents.launched) == 2 and life.env.agents.stopped == []
    assert life.d(res).assignee_handle == res.dispatch.assignee_handle
    assert life.escalations() == ["Worker stopped without reporting"]  # once


async def test_one_that_ended_by_itself_is_a_lost_attempt(life):
    res = await working(life)
    lose(life, res, exit_code=0)
    await restart(life)
    assert life.escalations() == ["Worker exited without reporting"]
    assert life.d(res).failure_count == 1 and len(life.env.agents.launched) == 1


async def test_a_cut_chat_worker_is_asked_to_go_on_with_its_queue(life):
    chat_events(life)
    res = await working(life, mode="chat")
    event(life, res, "user_message", {"text": "the brief"})
    event(life, res, "turn_started", {})
    event(life, res, "user_message", {"text": "typed by the user", "queued": True})
    await life.send(res, "queued mail")
    event(life, res, "turn_finished", {"outcome": "interruption", "error": "daemon restarted"})
    life.env.chat.sent.clear()
    await restart(life)
    sent = [t for _, t, _ in life.env.chat.sent]
    assert sent[:2] == [RESTART_CONTINUE, "typed by the user"]
    assert len(sent) == 3 and "Subject: queued mail" in sent[2]  # its mail, once, last
    assert life.d(res).status == "dispatched" and life.escalations() == []
    stored = life.env.d.store.conn.execute(
        "SELECT seq FROM chat_events WHERE kind='user_message' ORDER BY seq DESC LIMIT 3"
    ).fetchall()
    for r in reversed(stored):
        turn(life, res, r["seq"])
    await restart(life)
    assert len(life.env.chat.sent) == 3
    # cut again before it got a session: its brief, not "continue"
    event(life, res, "turn_started", {})
    with life.env.d.store.tx() as c:
        c.execute("UPDATE chat_sessions SET provider_session_id=NULL")
    await restart(life)
    assert len(life.env.chat.sent) == 4 and "=== TASK ===" in life.env.chat.sent[-1][1]
    await restart(life)  # the same cut
    assert len(life.env.chat.sent) == 4


async def test_a_cut_chat_worker_with_the_setting_off(life):
    life.setting(resume_work_on_restart=False)
    chat_events(life)
    res = await working(life, mode="chat")
    event(life, res, "user_message", {"text": "the brief"})
    event(life, res, "turn_started", {})
    mail = await life.send(res, "queued mail")
    event(life, res, "turn_finished", {"outcome": "interruption", "error": "daemon restarted"})
    life.env.chat.sent.clear()
    await restart(life)
    await restart(life)
    (m,) = [m for m in life.env.messages() if m["id"] == mail.id]
    assert m["delivered_at"] is None  # held: it goes with the next message
    assert life.env.chat.sent == [] and life.d(res).status == "dispatched"
    assert life.escalations() == ["Worker exited without reporting"]
    body = life.env.messages(life.env.coord_handle)[-1]["body"]
    assert "A message restarts it" in body and "Resume work on restart is off" in body
    await life.send(res, "go on")
    sent = [t for _, t, _ in life.env.chat.sent]
    assert len(sent) == 2 and "queued mail" in sent[0] and "go on" in sent[1]


async def test_a_start_and_a_stop_the_restart_cut(life):
    res = await working(life)
    with life.env.d.store.tx() as c:  # its agent opened, the Dispatch was not told
        c.execute(
            "UPDATE worker_dispatches SET state='starting', agent_session_id=NULL, terminal_id=NULL"
        )
        c.execute("UPDATE dispatch_contexts SET status='pending', assignee_handle=NULL")
    await restart(life)
    d = life.d(res)
    assert (d.agent_session_id, d.worker_state) == (res.agent_session_id, "ready")
    assert d.assignee_handle == res.dispatch.assignee_handle
    with life.env.d.store.tx() as c:  # it never got one
        c.execute("UPDATE worker_dispatches SET state='starting', agent_session_id=NULL")
        c.execute("UPDATE dispatch_contexts SET status='pending', assignee_handle=NULL")
        c.execute("UPDATE agent_sessions SET prompt=NULL")
    await restart(life)
    assert life.d(res).status == "failed" and life.escalations() == ["Worker couldn't start"]
    stopped, running = await working(life), await working(life)
    with life.env.d.store.tx() as c:
        c.execute(
            "UPDATE worker_dispatches SET state='stopping' WHERE dispatch_id IN (?,?)",
            (stopped.dispatch.id, running.dispatch.id),
        )
    lose(life, stopped)
    await restart(life)
    assert life.d(stopped).worker_state == "stopped"
    assert life.d(running).worker_state == "stop_unknown"
    assert len(life.escalations()) == 1


async def test_the_clock_survives_a_restart(life):
    res = await working(life)
    await life.report(res)
    at = life.d(res).auto_close_at
    other = await working(life)
    await life.report(other)
    with life.env.d.store.tx() as c:  # it was due while no daemon ran
        c.execute(
            "UPDATE worker_dispatches SET auto_close_at=1 WHERE dispatch_id=?", (other.dispatch.id,)
        )
    gone = await working(life)
    await life.report(gone)
    lose(life, gone)
    cut = await working(life)  # the daemon stopped in the middle of its close
    await life.report(cut)
    with life.env.d.store.tx() as c:
        c.execute(
            "UPDATE worker_dispatches SET release_state='pending', auto_close_at=NULL"
            " WHERE dispatch_id=?",
            (cut.dispatch.id,),
        )
    await restart(life)
    await asyncio.sleep(0.05)
    await life.orch.idle()
    assert life.d(res).auto_close_at == at and life.d(res).release_state is None
    for r in (other, gone, cut):
        assert life.d(r).release_state == "released", r
    assert sorted(life.env.agents.stopped) == sorted([other.agent_session_id, cut.agent_session_id])


async def test_what_the_daemons_own_stop_ended_is_no_exit_of_the_worker(life):
    """Terminals inside the daemon end with it, some with exit code 0."""
    res = await working(life)
    await life.orch.shutdown()
    lose(life, res, exit_code=0)
    with life.env.d.store.tx() as c:
        c.execute("UPDATE terminals SET exited_at=? WHERE status='exited'", (now_ms(),))
    await asyncio.sleep(0.003)
    life.env.d.started_at = now_ms()
    await restart_after_stop(life)
    assert life.d(res).status == "dispatched" and life.escalations() == []


async def restart_after_stop(life) -> None:
    await life.env.d.setup_modules("orchestration")
    life.orch = life.env.orch = life.env.d.service("orchestration")
    await life.orch.idle()
