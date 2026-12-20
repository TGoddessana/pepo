"""send to a finished worker (docs/07 scenes 6 and 7): in place, reopened, fresh, refused, and
every order in which sends, closes and stops of one worker can meet."""

from __future__ import annotations

import asyncio
import json
import shutil

import pytest

from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import ErrorCode, RpcError

from .v28_b import done, start


async def finished(life, *, close: bool = False, **kw):
    kw.setdefault("worktree_id", "wt_a")
    res = await start(life.env, **kw)
    await life.report(res)
    if close:
        assert (await life.act("release", res)).state == "released"
    return res


def live_agents(life) -> int:
    """Open agents other than the coordinator."""
    return life.env.d.store.conn.execute(
        "SELECT COUNT(*) FROM agent_sessions WHERE ended_at IS NULL AND id<>?",
        (life.env.coord.id,),
    ).fetchone()[0]


async def test_in_place_while_its_agent_is_open(life):
    res = await finished(life, title="First")
    old = life.orch.get_task(res.dispatch.task_id)
    out = await life.send(res, "Also do Y")
    d = out.dispatch
    assert out.delivery == "follow_up" and d.id != res.dispatch.id
    assert (d.follow_up_of, d.assignee_handle) == (res.dispatch.id, res.dispatch.assignee_handle)
    assert (d.run_id, d.status, d.worker_state) == (res.dispatch.run_id, "dispatched", "ready")
    assert d.creator_handle == life.env.coord_handle and d.owns_terminal
    task = life.orch.get_task(d.task_id)
    assert (task.title, task.spec, task.status) == ("Also do Y", "do Also do Y", "dispatched")
    typed = life.typed(res)
    assert typed.startswith("\x1b[200~You are working inside pepo") and typed.endswith(
        "\x1b[201~\r"
    )
    assert f"--dispatch-id {d.id}" in typed and typed.split("\x1b[201~")[1] == "\r"
    # the earlier record is as it was, but for its agent, which it handed on
    assert life.orch.get_task(old.id) == old
    first = life.d(res)
    assert first.status == "completed" and first.auto_close_at is None and not first.owns_terminal
    assert len(life.env.agents.launched) == 1
    out = await life.act("release", res)
    assert (out.state, out.reason) == ("retained", "ownership_transferred")
    # its next report settles the new Task
    await life.report(d)
    assert life.d(d).status == "completed" and life.d(d).auto_close_at
    assert life.escalations() == []
    # any Dispatch of the line reaches the newest one
    third = await life.send(res, "And Z")
    assert third.dispatch.follow_up_of == d.id


async def test_reopened_in_its_conversation_once_closed(life):
    res = await finished(life, close=True, model="opus", effort="high", keep_open=False)
    old = res.dispatch.assignee_handle
    helper = await start(life.env, caller=old, worktree_id="wt_a")  # it coordinates a helper
    out = await life.send(res, "Also do Y")
    kw = life.env.agents.launched[-1]
    assert out.delivery == "reopened" and kw["resume"] == f"conv-{res.agent_session_id}"
    assert (kw["worktree_id"], kw["agent"], kw["model"], kw["effort"]) == (
        "wt_a",
        "fake",
        "opus",
        "high",
    )
    assert kw["extra_env"]["PEPO_DISPATCH_ID"] == out.dispatch.id
    assert kw["prompt"].endswith("=== TASK ===\ndo Also do Y")
    new = out.dispatch.assignee_handle
    assert new != old and out.dispatch.owns_terminal and live_agents(life) == 2
    assert life.d(helper).creator_handle == new  # its helper reports to where it works now
    assert life.d(res).assignee_handle == old


async def test_a_closed_chat_goes_on_in_the_same_chat(life):
    res = await finished(life, close=True, mode="chat")
    sid = res.agent_session_id
    assert life.env.agents.get(sid).ended_at
    out = await life.send(res, "Also do Y")
    assert out.delivery == "reopened" and out.agent_session_id == sid
    assert out.dispatch.chat_session_id == life.d(res).chat_session_id
    chat_id, brief, author = life.env.chat.sent[-1]
    assert chat_id == out.dispatch.chat_session_id and author == "pepo"
    assert f"--dispatch-id {out.dispatch.id}" in brief
    assert life.env.chat.displays[-1]["display_text"] == "do Also do Y"
    assert life.env.agents.get(sid).ended_at is None and len(life.env.agents.launched) == 1


async def test_a_fresh_agent_is_told_the_earlier_work(life):
    res = await finished(life, close=True, spec="write the parser", keep_open=False)
    with life.env.d.store.tx() as c:  # its transcript was cleaned up
        c.execute(
            "INSERT INTO hook_events(agent_session_id, terminal_id, source, event_name, payload,"
            " at) VALUES (?,?,?,?,?,?)",
            (
                res.agent_session_id,
                res.dispatch.terminal_id,
                "claude",
                "Stop",
                json.dumps({"transcript_path": "/nowhere/x.jsonl"}),
                now_ms(),
            ),
        )
    out = await life.send(res, "Also do Y")
    kw = life.env.agents.launched[-1]
    assert out.delivery == "started_fresh" and "resume" not in kw and kw["agent"] == "fake"
    spec = life.orch.get_task(out.dispatch.task_id).spec
    assert spec.startswith("do Also do Y\n\nEarlier work on this worker")
    assert "Earlier task: write the parser" in spec and "Its report (succeeded): done" in spec
    assert kw["prompt"].endswith(spec)
    assert life.orch.get_task(res.dispatch.task_id).spec == "write the parser"


async def test_refused_before_any_change_when_the_worktree_is_gone(life):
    res = await finished(life, close=True)
    shutil.rmtree(life.env.ws.get_worktree("wt_a").path)
    before = (len(life.all()), len(life.env.messages()))
    with pytest.raises(RpcError, match="was removed; start a new worker") as e:
        await life.send(res, "more")
    assert e.value.code == ErrorCode.NOT_FOUND
    assert (len(life.all()), len(life.env.messages())) == before


async def test_never_typed_into_an_open_prompt(life):
    res = await finished(life)
    life.env.agents.set_state(res.agent_session_id, "waiting")
    await life.orch.idle()
    with pytest.raises(RpcError, match="waiting on a prompt only a person can answer"):
        await life.send(res, "more")
    assert len(life.all()) == 1 and life.typed(res) == ""


async def test_keep_open_belongs_to_the_conversation(life):
    res = await finished(life, keep_open=True)
    again = await life.send(res, "in place")
    assert again.dispatch.keep_open
    await life.report(again)
    life.end(again.agent_session_id)  # the user closed its tab
    await life.orch.idle()
    back = await life.send(res, "reopened")
    assert back.delivery == "reopened" and back.dispatch.keep_open


async def test_who_may_give_it_more_work(life):
    res = await finished(life)
    stranger = life.env.agents.add(worktree_id="wt_a")
    with pytest.raises(RpcError, match="needs the coordinator bound to the Run"):
        await life.send(res, "x", caller=f"terminal:{stranger.terminal_id}")
    worker = await start(life.env, worktree_id="wt_a")
    with pytest.raises(RpcError, match="is not a helper of"):
        await life.send(res, "x", caller=worker.dispatch.assignee_handle)
    helper = await start(
        life.env, caller=worker.dispatch.assignee_handle, worktree_id="wt_a", keep_open=False
    )
    await life.report(helper)
    assert (await life.send(helper, "x", caller=worker.dispatch.assignee_handle)).dispatch
    assert (await life.send(res, "x", caller="owner")).dispatch.creator_handle == "owner"


async def test_other_mail_types_stay_mail(life):
    res = await finished(life)
    plan = life.orch.plan_follow_up
    assert plan(res.dispatch.id, "question") is None
    assert plan(res.dispatch.id, "handoff").kind == "start"
    again = await life.send(res, "more")
    assert plan(res.dispatch.id, "question").dispatch_id == again.dispatch.id
    assert plan(again.dispatch.id) is None  # it works: ordinary mail


async def test_mail_unread_at_the_report_becomes_the_next_task(life):
    res = await start(life.env, worktree_id="wt_a")
    await life.works(res)
    await life.send(res, "use email login")  # ordinary mail to a working worker
    await done(life.env, res)
    first, second = life.all()
    assert second.follow_up_of == first.id and second.status == "dispatched"
    assert "Messages for this task are waiting" in life.typed(res)
    # reported again without reading it: said once, never a loop
    await life.rests(res, None)
    await life.works(second)
    await done(life.env, second)
    await life.orch.idle()
    assert len(life.all()) == 2
    assert life.escalations() == ["Mail did not reach the finished worker"]


async def test_a_turn_of_the_earlier_work_is_not_the_new_works_silence(life):
    res = await start(life.env, worktree_id="wt_a")
    await life.works(res)
    await done(life.env, res)
    await asyncio.sleep(0.003)
    second = await life.send(res, "more", caller="owner")  # while that turn still runs
    await life.rests(res)
    assert life.escalations() == []
    await life.works(second)  # the queued brief starts its own turn
    await asyncio.sleep(0.05)
    assert life.escalations() == []
    await life.rests(second)
    assert life.escalations() == ["Worker stopped without reporting"]
    # and when it was read inside the old turn, nothing follows: then it is told
    await life.works(second)
    await done(life.env, second.dispatch)
    await asyncio.sleep(0.003)
    third = await life.send(res, "again", caller="owner")
    await life.rests(third)
    await asyncio.sleep(0.05)
    await life.orch.idle()
    assert len(life.escalations()) == 2


# ---------------------------------------------------------------- scene 7: two things at once


async def test_a_send_while_the_close_runs_reopens_once(life):
    for automatic in (True, False):
        res = await finished(life, keep_open=False)
        opened = len(life.env.agents.launched)
        if automatic:
            with life.env.d.store.tx() as c:
                c.execute(
                    "UPDATE worker_dispatches SET auto_close_at=1 WHERE dispatch_id=?",
                    (res.dispatch.id,),
                )
            close = life.orch._auto_close(res.dispatch.id)
        else:
            close = life.orch.worker_release("owner", res.dispatch.id)
        go = life.gate("stop")
        closing = asyncio.create_task(close)
        await life.reached["stop"].wait()
        first = asyncio.create_task(life.send(res, "one"))
        second = asyncio.create_task(life.send(res, "two"))
        await asyncio.sleep(0.01)
        assert len(life.env.agents.launched) == opened  # it waits for the close
        go.set()
        life.gates.clear()
        await closing
        a, b = await first, await second
        await life.orch.idle()
        assert a.delivery == "reopened" and len(life.env.agents.launched) == opened + 1
        assert b.to_handle == a.dispatch.assignee_handle and b.subject == "two"


@pytest.mark.parametrize("where", ["in_place", "reopened", "fresh", "chat"])
@pytest.mark.parametrize("gap", range(6))
async def test_two_sends_at_once_make_one_task_and_one_mail(life, where, gap):
    """The second send arrives 0..5 loop steps after the first: it is always mail to the first's
    follow-up, read where that worker ends up."""
    kw = {"mode": "chat"} if where == "chat" else {}
    res = await finished(life, close=where in ("reopened", "fresh"), keep_open=False, **kw)
    if where == "fresh":
        with life.env.d.store.tx() as c:
            c.execute("UPDATE agent_sessions SET provider_session_id=NULL")
    opened = len(life.env.agents.launched)
    one = asyncio.create_task(life.send(res, "one"))
    for _ in range(gap):
        await asyncio.sleep(0)
    two = asyncio.create_task(life.send(res, "two"))
    results = [await one, await two]
    await life.orch.idle()
    (started,) = [r for r in results if hasattr(r, "delivery")]
    (mail,) = [r for r in results if not hasattr(r, "delivery")]
    assert len(life.all()) == 2 and live_agents(life) == 1
    assert len(life.env.agents.launched) == opened + (where in ("reopened", "fresh"))
    d = life.d(started)
    waiting = [m for m in life.env.messages(d.assignee_handle) if m["id"] == mail.id]
    assert len(waiting) == 1 and not waiting[0]["read"]
    if where == "chat":
        assert sum("Subject: two" in t for _, t, _ in life.env.chat.sent) == 1
    else:
        await life.rests(started, None)
        assert "You have 1 orchestration message" in life.typed(started)


@pytest.mark.parametrize("gap", range(8))
async def test_a_send_and_the_clock_at_any_distance(life, gap):
    """The clock runs out 0..7 loop steps before the send: one agent lives, with the new Task."""
    res = await finished(life, keep_open=False)
    with life.env.d.store.tx() as c:
        c.execute("UPDATE worker_dispatches SET auto_close_at=1")
    closing = asyncio.create_task(life.orch._auto_close(res.dispatch.id))
    for _ in range(gap):
        await asyncio.sleep(0)
    out = await life.send(res, "more")
    await closing
    await life.orch.idle()
    assert live_agents(life) == 1 and len(life.all()) == 2
    d = life.d(out)
    assert d.status == "dispatched" and life.escalations() == []
    assert life.env.agents.get(d.agent_session_id).ended_at is None
    if out.delivery == "follow_up":
        assert life.env.agents.stopped == []


async def test_its_agent_ends_under_the_brief(life, monkeypatch):
    res = await finished(life, keep_open=False)

    async def gone(tid, data):
        life.end(res.agent_session_id)
        raise RpcError(ErrorCode.BAD_STATE, "terminal has exited")

    monkeypatch.setattr(life.env.pty, "send", gone)
    out = await life.send(res, "more")
    await life.orch.idle()
    assert out.delivery == "reopened" and life.d(out).status == "dispatched"
    assert life.escalations() == [] and live_agents(life) == 1


async def test_a_reopen_that_fails_keeps_the_mail_for_the_next_send(life):
    res = await finished(life, close=True, keep_open=False)
    go = life.gate("launch")
    life.env.agents.fail_next = True
    one = asyncio.create_task(life.send(res, "one"))
    await life.reached["launch"].wait()
    two = await life.send(res, "two")  # mail to a follow-up that has no agent yet
    go.set()
    life.gates.clear()
    with pytest.raises(RpcError, match="fake agent missing"):
        await one
    await life.orch.idle()
    assert life.escalations() == ["Worker couldn't start", "Mail did not reach the ended worker"]
    failed = life.all()[-1]
    assert (failed.status, failed.failure_count) == ("failed", 1)
    three = await life.send(res, "three")
    assert three.delivery == "reopened" and three.dispatch.follow_up_of == failed.id
    (m,) = [m for m in life.env.messages() if m["id"] == two.id]
    assert m["to_handle"] == three.dispatch.assignee_handle and not m["read"]


async def test_a_stop_while_it_reopens_leaves_no_agent(life):
    res = await finished(life, close=True, keep_open=False)
    go = life.gate("launch")
    one = asyncio.create_task(life.send(res, "one"))
    await life.reached["launch"].wait()
    new = life.all()[-1]
    stop = asyncio.create_task(life.orch.worker_stop("owner", new.id))
    await asyncio.sleep(0.01)
    assert not stop.done()
    go.set()
    life.gates.clear()
    await one
    assert (await stop).state == "stopped"
    await life.orch.idle()
    assert live_agents(life) == 0 and life.d(new).status == "failed"


async def test_borrowing_and_a_follow_up_do_not_both_get_it(life):
    res = await finished(life, keep_open=False)
    tid = res.dispatch.terminal_id
    go = life.gate("type")
    borrow = asyncio.create_task(
        life.env.d.invoke(
            "orchestration.worker-start",
            {"spec": "other work", "terminal_id": tid},
            caller=life.env.coord_handle,
        )
    )
    await life.reached["type"].wait()
    sent = asyncio.create_task(life.send(res, "more"))
    await asyncio.sleep(0.01)
    go.set()
    life.gates.clear()
    b, mail = await borrow, await sent
    assert not hasattr(mail, "delivery")  # mail to the work that has its terminal
    await life.orch.idle()
    assert len(life.all()) == 2 and mail.to_handle == b.dispatch.assignee_handle
