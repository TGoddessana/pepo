"""run-use, run-current, run-list, run-show (docs/07 section 3)."""

from __future__ import annotations

import asyncio

import pytest

from pepo.contracts.ids import now_ms
from pepo.contracts.models import WorkerView
from pepo.contracts.rpc import ErrorCode, RpcError

from .v28_a import done, start, update


async def run_create(env, caller, objective="ship"):
    return await env.call("orchestration.run-create", {"objective": objective}, caller=caller)


async def run_use(env, caller, run_id):
    return await env.call("orchestration.run-use", {"run_id": run_id}, caller=caller)


async def current(env, caller):
    return await env.call("orchestration.run-current", {}, caller=caller)


def other_terminal(env, idle: bool = True) -> str:
    a = env.agents.add(worktree_id="wt_a")
    if idle:
        env.agents.set_state(a.id, "done")
    return f"terminal:{a.terminal_id}"


async def mail(env, res, subject, caller=None, **params):
    return await env.call(
        "orchestration.send",
        {"to": "coordinator", "subject": subject, **params},
        caller=caller or res.dispatch.assignee_handle,
    )


async def test_run_use_takes_over_the_run_its_workers_and_its_mail(env):
    old = env.coord_handle
    env.agents.set_state(env.coord.id, "working")  # busy: its mail waits
    await env.orch.idle()
    res = await start(env)
    run_id = res.dispatch.run_id
    elsewhere = await start(env, caller="owner", project_id="prj_1")
    await mail(env, res, "Blocked: which port?", type="escalation")
    await mail(env, res, "halfway")  # passive: stored as delivered, wakes no one
    await env.call(
        "orchestration.send", {"to": old, "subject": "not about this Run"}, caller="owner"
    )
    new = other_terminal(env)
    await env.orch.idle()
    receipt = await run_use(env, new, run_id)
    assert receipt.id == run_id and receipt.coordinator_handle == new
    assert [m["subject"] for m in env.messages(new)] == ["Blocked: which port?", "halfway"]
    assert [m["subject"] for m in env.messages(old)] == ["not about this Run"]
    typed = env.pty.typed(new.split(":", 1)[1])
    assert "You have 1 orchestration message" in typed  # the passive note is no news
    # the worker's next words, and control of it, belong to the new coordinator
    d = env.orch.get_dispatch(res.dispatch.id)
    assert d.creator_handle == new
    assert env.d.events_of("orchestration.dispatch")[-1]["dispatch"]["id"] == d.id
    with pytest.raises(RpcError):
        await env.call("orchestration.worker-stop", {"dispatch_id": d.id}, caller=old)
    sent = await done(env, res)
    assert sent.message.to_handle == new
    assert env.orch.get_dispatch(elsewhere.dispatch.id).creator_handle == "owner"
    # the former coordinator holds no Run now and may not change this one
    assert (await current(env, old)).run is None
    with pytest.raises(RpcError, match="which is bound to"):
        await update(env, d.task_id, "ready", caller=old)


async def test_run_use_hands_over_an_open_question_even_after_it_was_read(env):
    res = await start(env)
    w = res.dispatch.assignee_handle
    await env.call("orchestration.ask", {"question": "Which DB?", "timeout_s": 0}, caller=w)
    await env.call("orchestration.check", {}, caller=env.coord_handle)
    new = other_terminal(env)
    await run_use(env, new, res.dispatch.run_id)
    (q,) = env.messages(new)
    assert q["type"] == "question" and not q["read"]
    rep = await env.call(
        "orchestration.reply", {"message_id": q["id"], "body": "Postgres"}, caller=new
    )
    assert rep.message.to_handle == w and not env.orch.open_gate(w)


async def test_run_use_while_the_former_coordinator_is_being_woken(env):
    res = await start(env)
    call = asyncio.create_task(
        env.d.invoke(
            "orchestration.send",
            {"to": "coordinator", "type": "escalation", "subject": "Blocked"},
            caller=res.dispatch.assignee_handle,
        )
    )
    while not env.pty.typed(env.coord.terminal_id):
        await asyncio.sleep(0)  # the pointer is typed, its Enter is still to come
    busy = env.agents.add(worktree_id="wt_a")
    env.agents.set_state(busy.id, "working")
    new = f"terminal:{busy.terminal_id}"
    await run_use(env, new, res.dispatch.run_id)
    await call
    await env.orch.idle()
    assert env.messages(new)[0]["delivered_at"] is None  # held, not marked by the old wake
    env.agents.set_state(busy.id, "done", transition="turn-finished")
    await env.orch.idle()
    assert "You have 1 orchestration message" in env.pty.typed(busy.terminal_id)


async def test_a_chat_keeps_the_mail_it_already_got_whole(env):
    with env.d.store.tx() as c:
        c.execute(
            "INSERT INTO chat_sessions(id, cwd, created_at, updated_at) VALUES ('c1',?,1,1)",
            (str(env.ws.get_worktree("wt_a").path),),
        )
    res = await start(env, caller="chat:c1")
    await mail(env, res, "Blocked: A", type="escalation")
    new = other_terminal(env)
    await run_use(env, new, res.dispatch.run_id)
    assert env.messages(new) == []
    await mail(env, res, "Blocked: B", type="escalation")
    assert [m["subject"] for m in env.messages(new)] == ["Blocked: B"]


async def test_run_use_leaves_the_callers_other_runs_without_a_coordinator(env):
    me = env.coord_handle
    a, b = await run_create(env, me, "a"), await run_create(env, me, "b")
    assert (await current(env, me)).run.id == b.id  # run-create keeps both
    await update(
        env,
        (await env.call("orchestration.task-create", {"run_id": a.id, "spec": "x"}, caller=me)).id,
        "blocked",
    )
    await run_use(env, me, a.id)  # the older one, which latest_run by creation would miss
    assert (await current(env, me)).run.id == a.id
    assert env.orch.get_run(b.id).coordinator_handle is None
    with pytest.raises(RpcError) as e:
        await env.call("orchestration.task-create", {"run_id": b.id, "spec": "x"}, caller=me)
    assert (
        e.value.message == f"This caller is bound to Run {a.id}, not Run {b.id}. Nothing changed."
    )
    assert e.value.data["next"] == f"pepo orchestration run-use --id {b.id}"
    await run_use(env, me, b.id)
    assert (await current(env, me)).run.id == b.id
    res = await start(env)  # --spec goes to the bound Run
    assert res.dispatch.run_id == b.id
    with pytest.raises(RpcError) as e:
        await run_use(env, me, "run_nope")
    assert e.value.code == ErrorCode.NOT_FOUND


async def test_a_left_runs_workers_report_to_whoever_takes_it_later(env):
    me = env.coord_handle
    res = await start(env)
    mine = await run_create(env, me, "next")
    await run_use(env, me, mine.id)
    left = res.dispatch.run_id
    assert env.orch.get_run(left).coordinator_handle is None
    assert env.orch.get_dispatch(res.dispatch.id).creator_handle == me  # nobody else reads it
    new = other_terminal(env)
    await run_use(env, new, left)
    assert env.orch.get_dispatch(res.dispatch.id).creator_handle == new


async def test_a_worker_cannot_take_its_own_or_an_ancestor_run(env):
    res = await start(env)
    w = res.dispatch.assignee_handle
    with pytest.raises(RpcError) as e:
        await run_use(env, w, res.dispatch.run_id)
    assert e.value.code == ErrorCode.REFUSED
    assert e.value.message.startswith(
        f"You work Dispatch {res.dispatch.id} in Run {res.dispatch.run_id}, so you cannot"
        " coordinate that Run. Your mail arrives through plain `pepo orchestration check`"
    )
    # the worker makes a Run of its own and starts a helper in it
    await run_create(env, w, "sub-work")
    helper = await start(env, caller=w, spec="helper work")
    assert helper.dispatch.run_id != res.dispatch.run_id
    with pytest.raises(RpcError) as e:
        await run_use(env, helper.dispatch.assignee_handle, res.dispatch.run_id)
    assert "which was started from work in Run" in e.value.message
    assert env.orch.get_run(res.dispatch.run_id).coordinator_handle == env.coord_handle
    cur = await current(env, w)
    assert cur.run.id == helper.dispatch.run_id
    assert cur.next.startswith(f"You work Dispatch {res.dispatch.id} in Run")
    # finished workers may
    await done(env, res)
    await run_use(env, w, res.dispatch.run_id)
    assert env.orch.get_run(res.dispatch.run_id).coordinator_handle == w
    assert env.orch.get_dispatch(res.dispatch.id).creator_handle == env.coord_handle


async def test_a_helper_of_a_working_worker_keeps_reporting_to_it(env):
    res = await start(env)
    run_id, w = res.dispatch.run_id, res.dispatch.assignee_handle
    helper = await start(env, caller=w, spec="sub")  # it joins the worker's Run
    assert helper.dispatch.run_id == run_id and not helper.run_created
    new = other_terminal(env)
    await run_use(env, new, run_id)
    assert env.orch.get_dispatch(res.dispatch.id).creator_handle == new
    assert env.orch.get_dispatch(helper.dispatch.id).creator_handle == w


async def test_run_current_tells_an_unbound_caller_what_to_do(env):
    cur = await current(env, env.coord_handle)
    assert cur.run is None and "pepo orchestration run-create" in cur.next
    with pytest.raises(RpcError, match="No Run is bound"):
        await env.call("orchestration.task-list", {}, caller=env.coord_handle)
    res = await start(env)
    cur = await current(env, res.dispatch.assignee_handle)
    assert cur.run is None and "are not bound to a Run" in cur.next
    # a named Run is open to everyone
    lst = await env.call(
        "orchestration.task-list",
        {"run_id": res.dispatch.run_id},
        caller=res.dispatch.assignee_handle,
    )
    assert [t.id for t in lst.tasks] == [res.dispatch.task_id]


async def test_run_list_pages_newest_first(env):
    ids = [(await run_create(env, env.coord_handle, f"r{i}")).id for i in range(5)]
    with env.d.store.tx() as c:
        for i, rid in enumerate(ids):  # two share a millisecond
            c.execute("UPDATE runs SET created_at=? WHERE id=?", (1000 + i // 2, rid))
    expect = [
        r[0]
        for r in env.d.store.conn.execute("SELECT id FROM runs ORDER BY created_at DESC, id DESC")
    ]
    seen, cursor = [], None
    for _ in range(3):
        page = await env.call("orchestration.run-list", {"limit": 2, "cursor": cursor})
        seen += [r.id for r in page.runs]
        cursor = page.next_cursor
        assert (page.next is None) == (cursor is None)
    assert seen == expect and cursor is None
    with pytest.raises(RpcError) as e:
        await env.call("orchestration.run-list", {"cursor": "nonsense"})
    assert e.value.message == "The Run list cursor is invalid."


async def test_run_show_has_tasks_in_order_workers_results_and_gates(env, monkeypatch):
    me = env.coord_handle
    run = await run_create(env, me)

    async def create(spec, **kw):
        return await env.call(
            "orchestration.task-create", {"run_id": run.id, "spec": spec, **kw}, caller=me
        )

    late = await create("late")
    first = await create("first", title="First")
    second = await create("second", deps=[first.id])
    env.d.store.conn.execute("UPDATE tasks SET deps=? WHERE id=?", (f'["{second.id}"]', late.id))
    res = await start(env, task_id=first.id)
    await done(env, res, subject="all green")
    gate = await env.call(
        "orchestration.gate-create", {"task_id": second.id, "question": "Ship it?"}, caller=me
    )
    show = await env.call("orchestration.run-show", {"run_id": run.id})
    assert show.run.id == run.id
    assert [t.id for t in show.tasks] == [first.id, second.id, late.id]
    assert [g.id for g in show.gates] == [gate.id] and show.gates[0].question == "Ship it?"
    (w,) = show.workers
    assert w.dispatch.id == res.dispatch.id and w.dispatch.status == "completed"
    assert w.task_title == "First" and w.task_status == "completed"
    # what worker-list knows is used when it is there
    monkeypatch.setattr(
        env.orch,
        "worker_view",
        lambda did: WorkerView(dispatch=env.orch.get_dispatch(did), last_text="seen"),
    )
    assert env.orch.show_run(run.id).workers[0].last_text == "seen"


async def test_old_runs_without_bound_at_still_have_an_order(env):
    with env.d.store.tx() as c:
        for i, rid in enumerate(("run_x", "run_y")):
            c.execute(
                "INSERT INTO runs(id, objective, coordinator_handle, created_at, updated_at)"
                " VALUES (?,?,?,?,?)",
                (rid, rid, "chat:z", now_ms() + i, 1),
            )
    assert env.orch.latest_run("chat:z").id == "run_y"
