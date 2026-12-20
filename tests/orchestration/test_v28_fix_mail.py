"""Mail to a chat stays owed until a turn takes it (the race review of 2026-12-13: findings 1 to 5
and 11), on a real daemon with the fake chat agent; and what the parity review found in worker-list,
ask and groups."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from pepo.client import AsyncClient
from pepo.contracts.rpc import WorkerStartParams
from pepo.daemon.testing import running_daemon
from tests.orchestration.test_e2e import fast_fake, rows, setup_project, wait_for  # noqa: F401
from tests.orchestration.v28_a import start


async def connect(tmp_path, daemon, sock):
    c = await AsyncClient(socket_path=sock, client="test").connect()
    return c, await setup_project(c, tmp_path)


@pytest.fixture
async def w(tmp_path, fast_fake):  # noqa: F811
    async with running_daemon(tmp_path) as (daemon, sock):
        c, wt = await connect(tmp_path, daemon, sock)
        yield SimpleNamespace(
            d=daemon,
            c=c,
            wt=wt,
            orch=daemon.service("orchestration"),
            chat=daemon.service("chat"),
        )
        await c.close()


async def worker(w, spec, caller="owner"):
    p = WorkerStartParams(spec=spec, agent="fake", mode="chat", worktree_id=w.wt["id"])
    d = (await w.orch.start_worker(caller, p)).dispatch
    cid = d.chat_session_id
    q = "SELECT 1 FROM chat_sessions WHERE id=? AND provider_session_id IS NOT NULL"
    await wait_for(lambda: rows(w.d, q, cid), what="the worker's session")
    return d, cid


async def send(w, d, subject, body="", **kw):
    p = {"to": f"dispatch:{d.id}", "subject": subject, "body": body, **kw}
    return await w.c.call("orchestration.send", p)


def prompts(daemon, cid) -> list[str]:
    """What each turn of the chat started with, in order."""
    texts = {
        r["seq"]: json.loads(r["data"])["text"]
        for r in rows(
            daemon, "SELECT * FROM chat_events WHERE chat_id=? AND kind='user_message'", cid
        )
    }
    return [
        texts[json.loads(r["data"])["message"]]
        for r in rows(
            daemon,
            "SELECT data FROM chat_events WHERE chat_id=? AND kind='turn_started' ORDER BY seq",
            cid,
        )
    ]


def took(daemon, cid, subject) -> int:
    return sum(f"Subject: {subject}" in p for p in prompts(daemon, cid))


def message(daemon, subject) -> dict:
    return rows(daemon, "SELECT * FROM messages WHERE subject=?", subject)[0]


# ------------------------------------------------------------------ finding 1


async def test_waiting_mail_is_owed_and_never_read_twice(w):
    d, cid = await worker(w, "!sleep 1")
    for i in range(30):
        await w.orch.send(frm="owner", to=f"dispatch:{d.id}", subject=f"m{i:02d}.")
    waiting = rows(w.d, "SELECT delivered_at FROM messages WHERE subject LIKE 'm__.'")
    assert all(r["delivered_at"] is None for r in waiting)
    assert w.orch.check(f"chat:{cid}") == []  # it comes as the chat's next messages
    await wait_for(lambda: took(w.d, cid, "m29."), what="the last one")
    assert [took(w.d, cid, f"m{i:02d}.") for i in range(30)] == [1] * 30
    waiting = rows(w.d, "SELECT delivered_at FROM messages WHERE subject LIKE 'm__.'")
    assert all(r["delivered_at"] for r in waiting)
    assert w.orch.check(f"chat:{cid}") == []


async def test_a_restart_keeps_every_report_of_a_busy_coordinator(tmp_path, fast_fake):  # noqa: F811
    async with running_daemon(tmp_path) as (daemon, sock):
        c, wt = await connect(tmp_path, daemon, sock)
        chat = await daemon.service("chat").start(cwd=wt["path"], agent="fake", prompt="!sleep 30")
        await wait_for(lambda: prompts(daemon, chat.id), what="its turn")
        for i in range(20):
            await daemon.service("orchestration").send(
                frm="owner", to=f"chat:{chat.id}", subject=f"report-{i:02d}", type="handoff"
            )
        await c.close()
    async with running_daemon(tmp_path) as (daemon, _sock):
        await wait_for(lambda: took(daemon, chat.id, "report-19"), what="the last report")
        assert [took(daemon, chat.id, f"report-{i:02d}") for i in range(20)] == [1] * 20


async def test_a_passive_note_is_marked_not_timed(env):
    res = await start(env)
    note = {"to": "coordinator", "subject": "halfway"}
    handle = res.dispatch.assignee_handle
    got = await env.call("orchestration.send", note, caller=handle)
    assert got.message.payload is None  # the mark is pepo's own
    with env.d.store.tx() as c:
        c.execute("UPDATE messages SET delivered_at=created_at+5")
    await env.orch._bounce(env.coord_handle, "ended", "")
    assert [m["subject"] for m in env.messages()] == ["halfway"]  # nothing to tell about it


# ------------------------------------------------------------------ finding 2


async def test_the_users_esc_does_not_lose_a_report(w):
    boss = await w.chat.start(cwd=w.wt["path"], agent="fake", prompt="!sleep 30")
    d, _ = await worker(w, "!sleep 30", caller=f"chat:{boss.id}")
    await w.orch.send(
        frm=d.assignee_handle,
        to="coordinator",
        subject="ALL DONE",
        type="worker_done",
        payload={"dispatch_id": d.id},
    )
    await w.chat.send(boss.id, "my own words")
    await w.c.call("chat.interrupt", {"chat_id": boss.id})
    assert message(w.d, "ALL DONE")["delivered_at"] is None
    await wait_for(lambda: took(w.d, boss.id, "ALL DONE"), what="the report after the stop")
    await asyncio.sleep(0.3)
    assert took(w.d, boss.id, "ALL DONE") == 1
    assert "my own words" not in prompts(w.d, boss.id)  # the user's own are dropped, as before


async def test_esc_before_the_agent_got_the_mail(w):
    """The turn took the mail, but its process was still starting."""
    chat = await w.chat.start(cwd=w.wt["path"], agent="fake")
    real, gate = w.chat.client_factory, asyncio.Event()

    def slow(**kw):
        client = real(**kw)
        connect = client.connect

        async def wait(*a, **k):
            await gate.wait()
            return await connect(*a, **k)

        client.connect = wait
        return client

    w.chat.client_factory = slow
    await w.orch.send(frm="owner", to=f"chat:{chat.id}", subject="EARLY")
    await wait_for(lambda: prompts(w.d, chat.id), what="the turn")
    stop = asyncio.create_task(w.chat.interrupt(chat.id))
    await asyncio.sleep(0.05)
    gate.set()
    await stop
    await wait_for(lambda: took(w.d, chat.id, "EARLY") == 2, what="it again")
    q = "SELECT data FROM chat_events WHERE chat_id=? AND kind='assistant_text'"
    await wait_for(lambda: rows(w.d, q, chat.id), what="its answer")
    assert len(rows(w.d, q, chat.id)) == 1


# ------------------------------------------------------------------ findings 3, 4, 5


async def test_mail_behind_the_reporting_turn_is_the_next_task(w):
    d, cid = await worker(w, "!sleep 1")
    await send(w, d, "ALSO DO THIS", "!say did it")
    await w.orch.send(
        frm=f"chat:{cid}",
        to="coordinator",
        subject="first done",
        type="worker_done",
        payload={"dispatch_id": d.id},
    )
    await wait_for(lambda: took(w.d, cid, "ALSO DO THIS"), what="the mail's turn")
    first, second = w.orch.list_dispatches()
    assert first.status == "completed" and second.follow_up_of == d.id
    got = prompts(w.d, cid)
    brief = next(i for i, p in enumerate(got) if second.id in p)
    assert brief < next(i for i, p in enumerate(got) if "ALSO DO THIS" in p)
    assert took(w.d, cid, "ALSO DO THIS") == 1


async def test_mail_during_a_stop_starts_nothing_and_goes_with_the_next_send(w):
    d, cid = await worker(w, "!sleep 30")
    await send(w, d, "KEEP ME")
    client = w.chat._rt[cid].client
    interrupt = client.interrupt

    async def slow():
        await asyncio.sleep(0.3)
        await interrupt()

    client.interrupt = slow
    stop = asyncio.create_task(w.c.call("orchestration.worker-stop", {"dispatch_id": d.id}))
    await wait_for(lambda: w.orch.get_dispatch(d.id).worker_state == "stopping", what="the stop")
    await w.orch.send(frm="owner", to=f"dispatch:{d.id}", subject="LATE")
    await stop
    await asyncio.sleep(1)  # past the redelivery after a stopped turn
    assert len(prompts(w.d, cid)) == 1
    assert message(w.d, "KEEP ME")["delivered_at"] is None
    out = await send(w, d, "MORE")
    new = out["follow_up"]["dispatch"]["chat_session_id"]
    for subject in ("KEEP ME", "LATE"):
        await wait_for(lambda s=subject: took(w.d, new, s), what=subject)
        assert took(w.d, new, subject) == 1


async def test_mail_moved_to_another_coordinator_is_not_read_by_both(w):
    old = await w.chat.start(cwd=w.wt["path"], agent="fake", prompt="!sleep 1")
    d, _ = await worker(w, "!sleep 30", caller=f"chat:{old.id}")
    await w.orch.send(frm=d.assignee_handle, to="coordinator", subject="MOVED", type="escalation")
    new = await w.chat.start(cwd=w.wt["path"], agent="fake")
    w.orch.use_run(f"chat:{new.id}", d.run_id)
    await wait_for(lambda: took(w.d, new.id, "MOVED"), what="the new coordinator")
    await wait_for(lambda: w.chat._rt[old.id].idle.is_set(), what="the old one's turn")
    assert took(w.d, old.id, "MOVED") == 0


async def test_rehomed_mail_is_delivered(env):
    res = await start(env)
    await env.call(
        "orchestration.send",
        {"to": f"dispatch:{res.dispatch.id}", "subject": "kept"},
        caller=env.coord_handle,
    )
    new = env.agents.add(worktree_id="wt_a")
    env.agents.set_state(new.id, "done")
    await env.orch.idle()
    env.orch.rehome_mail(res.dispatch.assignee_handle, f"terminal:{new.terminal_id}")
    await env.orch.idle()
    assert "You have 1 orchestration message" in env.pty.typed(new.terminal_id)


# ------------------------------------------------------------------ finding 11


async def test_a_helpers_note_is_no_unread_mail(life):
    env = life.env
    boss = await start(env, worktree_id="wt_a")
    helper = await start(env, caller=life.d(boss).assignee_handle, worktree_id="wt_a")
    note = {"to": "coordinator", "subject": "halfway"}
    await env.d.invoke("orchestration.send", note, caller=life.d(helper).assignee_handle)
    await life.report(boss)
    assert "Mail did not reach the finished worker" not in life.escalations()


# ------------------------------------------------------------------ the parity review


async def test_a_workers_question_shows_and_its_notes(env):
    res = await start(env)
    did, me = res.dispatch.id, res.dispatch.assignee_handle
    env.agents.set_state(res.agent_session_id, "done")
    note = {"task_id": res.dispatch.task_id, "note": "half the tests pass"}
    await env.call("orchestration.task-update", note, caller=me)
    asked = await env.call("orchestration.ask", {"question": "DB?", "timeout_s": 0}, caller=me)

    async def show():
        return await env.call("orchestration.worker-show", {"dispatch_id": did})

    v = await show()
    assert (v.phase, v.waiting.kind, v.waiting.text) == ("waiting", "question", "DB?")
    assert v.next == f"pepo orchestration reply --id {asked.message_id} --body '...'"
    assert v.progress == "half the tests pass" and v.progress_at
    from pepo.tui.worker_rows import worker_state

    assert worker_state(v.dispatch, v, None) == "coordinator"
    await env.call("orchestration.check", {}, caller=env.coord_handle)
    empty = await env.call("orchestration.check", {}, caller=env.coord_handle)
    assert empty.next is None  # not "end your turn": the question is open
    answer = {"message_id": asked.message_id, "body": "Postgres"}
    await env.call("orchestration.reply", answer, caller=env.coord_handle)
    assert (await show()).waiting is None


async def test_a_finished_workers_question_waits_in_the_call(env):
    res = await start(env)
    me = res.dispatch.assignee_handle
    done = {"to": "coordinator", "type": "worker_done", "subject": "ok"}
    await env.call("orchestration.send", done, caller=me)
    p = {"question": "Anything else?", "timeout_s": 0}
    asking = asyncio.create_task(env.d.invoke("orchestration.ask", p, caller=me))
    await asyncio.sleep(0.05)
    assert not asking.done()
    q = next(m for m in env.messages() if m["type"] == "question")
    await env.d.invoke(
        "orchestration.reply", {"message_id": q["id"], "body": "no"}, caller=env.coord_handle
    )
    assert (await asyncio.wait_for(asking, 2)).answer == "no"


async def test_worker_list_of_an_agent_is_its_bound_run(env):
    first = await start(env)
    helper = await start(env, caller=first.dispatch.assignee_handle)
    run = await env.call("orchestration.run-create", {"objective": "b"}, caller=env.coord_handle)
    second = await start(env)
    assert second.dispatch.run_id == run.id

    async def ids(caller, **p):
        r = await env.call("orchestration.worker-list", p, caller=caller)
        return {d.id for d in r.dispatches}, r.scope

    assert await ids(env.coord_handle) == ({second.dispatch.id}, "bound")
    flagged = await ids(env.coord_handle, run_id=first.dispatch.run_id)
    assert first.dispatch.id in flagged[0] and flagged[1] == "flag"
    everything = {x.dispatch.id for x in (first, helper, second)}
    lone = env.agents.add(worktree_id="wt_a")
    assert await ids(f"terminal:{lone.terminal_id}") == (everything, "all")
    assert await ids("owner") == (everything, "all")
    mine = await ids("owner", coordinator=env.coord_handle)
    assert mine[0] == {first.dispatch.id, second.dispatch.id}


async def test_a_worktree_group_takes_its_name(env):
    res = await start(env, worktree_id="wt_a")

    async def to(group):
        p = {"to": group, "subject": "s"}
        return await env.call("orchestration.send", p, caller=env.coord_handle)

    assert [m.to_handle for m in (await to("@worktree:alpha")).messages] == [
        res.dispatch.assignee_handle
    ]
    miss = (await to("@worktree:nope")).warnings[0]
    assert "its id or its name" in miss and "alpha (wt_a)" in miss
    assert "Expected @all" in (await to("@nobody")).warnings[0]


async def test_an_unsupervised_worker_has_an_address(env):
    run = await env.call("orchestration.run-create", {"objective": "x"}, caller=env.coord_handle)
    task = await env.call("orchestration.task-create", {"spec": "s", "run_id": run.id})
    a = env.agents.add(worktree_id="wt_a")
    r = await env.call(
        "orchestration.dispatch",
        {"task_id": task.id, "to": f"terminal:{a.terminal_id}"},
        caller=env.coord_handle,
    )
    lst = await env.call("orchestration.worker-list", {}, caller=env.coord_handle)
    assert [(d.id, d.terminal_id) for d in lst.dispatches] == [(r.dispatch.id, a.terminal_id)]


async def test_a_restart_gives_a_workers_queued_report_once(tmp_path, fast_fake):  # noqa: F811
    """A worker that coordinates a helper: the report waits behind its turn when pepo stops."""
    async with running_daemon(tmp_path) as (daemon, sock):
        c, wt = await connect(tmp_path, daemon, sock)
        o = SimpleNamespace(d=daemon, wt=wt, orch=daemon.service("orchestration"))
        boss, cid = await worker(o, "!sleep 30")
        helper, _ = await worker(o, "!sleep 30", caller=f"chat:{cid}")
        await o.orch.send(
            frm=helper.assignee_handle,
            to="coordinator",
            subject="HELPED",
            type="worker_done",
            payload={"dispatch_id": helper.id},
        )
        await o.orch.send(frm="owner", to=f"dispatch:{boss.id}", subject="STEER")
        await c.close()
    async with running_daemon(tmp_path) as (daemon, _sock):
        for subject in ("HELPED", "STEER"):
            await wait_for(lambda s=subject: took(daemon, cid, s), what=subject)
        await asyncio.sleep(0.5)
        assert (took(daemon, cid, "HELPED"), took(daemon, cid, "STEER")) == (1, 1)
