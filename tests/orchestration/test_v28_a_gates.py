"""gate-create, gate-resolve, gate-list (docs/07 section 8, scene 15)."""

from __future__ import annotations

import pytest

from pepo.contracts.rpc import ErrorCode, RpcError

from .v28_a import start, update


@pytest.fixture
async def run(env):
    return await env.call("orchestration.run-create", {"objective": "g"}, caller=env.coord_handle)


async def task(env, run, spec="x", **kw):
    return await env.call(
        "orchestration.task-create", {"run_id": run.id, "spec": spec, **kw}, caller=env.coord_handle
    )


async def create(env, task_id, question="Stripe or Toss?", **kw):
    return await env.call(
        "orchestration.gate-create",
        {"task_id": task_id, "question": question, **kw},
        caller=kw.pop("caller", None) or env.coord_handle,
    )


async def resolve(env, gate_id, resolution="Toss"):
    return await env.call(
        "orchestration.gate-resolve",
        {"gate_id": gate_id, "resolution": resolution},
        caller=env.coord_handle,
    )


async def test_scene_15_a_gate_blocks_until_it_is_resolved(env, run):
    t = await task(env, run)
    g = await create(env, t.id, options=["Stripe", "Toss"])
    assert g.kind == "gate" and g.status == "pending" and g.options == ["Stripe", "Toss"]
    assert g.run_id == run.id and g.asker == env.coord_handle and g.task_status == "blocked"
    assert g.next == f'pepo orchestration gate-resolve --id {g.id} --resolution "<answer>"'
    with pytest.raises(RpcError, match="is blocked; only a ready Task can start"):
        await start(env, task_id=t.id)
    r = await resolve(env, g.id)
    assert (r.status, r.resolution, r.task_status) == ("resolved", "Toss", "ready")
    assert r.resolved_at and r.next == f"pepo orchestration worker-start --task {t.id}"


async def test_scene_15_with_an_unfinished_dependency_it_waits_again(env, run):
    a = await task(env, run, "a")
    b = await task(env, run, "b", deps=[a.id])
    g = await create(env, b.id)
    r = await resolve(env, g.id)
    assert r.task_status == "pending" and r.next is None
    await update(env, a.id, "completed")
    assert env.orch.get_task(b.id).status == "ready"


async def test_a_gate_refuses_a_task_with_a_working_worker(env):
    res = await start(env)
    tid, did = res.dispatch.task_id, res.dispatch.id
    with pytest.raises(RpcError) as e:
        await create(env, tid)
    assert e.value.code == ErrorCode.BAD_STATE and e.value.message == (
        f"Task {tid} cannot open a gate while supervised Dispatch {did} is active; stop or settle"
        " its worker first."
    )
    assert env.orch.get_task(tid).status == "dispatched"
    assert env.d.store.conn.execute("SELECT COUNT(*) FROM decision_gates").fetchone()[0] == 0


async def test_the_first_answer_wins(env, run):
    g = await create(env, (await task(env, run)).id)
    await resolve(env, g.id, "Toss")
    assert (await resolve(env, g.id, "Toss")).resolution == "Toss"  # said again: no change
    with pytest.raises(RpcError) as e:
        await resolve(env, g.id, "Stripe")
    assert e.value.code == ErrorCode.CONFLICT
    assert e.value.message == f"Gate {g.id} is already resolved with resolution: Toss"


async def test_every_gate_must_be_resolved_and_a_moved_on_task_stays(env, run):
    t = await task(env, run)
    g1, g2 = await create(env, t.id, "one?"), await create(env, t.id, "two?")
    assert (await resolve(env, g1.id)).task_status == "blocked"
    assert (await resolve(env, g2.id)).task_status == "ready"
    g3 = await create(env, t.id, "three?")
    await update(env, t.id, "completed")
    assert (await resolve(env, g3.id)).task_status == "completed"


async def test_gate_list_filters_and_never_shows_a_workers_question(env, run):
    t1, t2 = await task(env, run, "1"), await task(env, run, "2")
    g1, g2 = await create(env, t1.id), await create(env, t2.id)
    await resolve(env, g1.id)
    res = await start(env, spec="other")
    await env.call(
        "orchestration.ask",
        {"question": "mine", "timeout_s": 0},
        caller=res.dispatch.assignee_handle,
    )
    ask = env.messages(env.coord_handle)[-1]["id"]

    async def ids(**params):
        r = await env.call("orchestration.gate-list", params, caller=env.coord_handle)
        assert r.run_id == run.id
        return [g.id for g in r.gates]

    assert await ids() == [g1.id, g2.id]
    assert await ids(status="pending") == [g2.id]
    assert await ids(task_id=t1.id) == [g1.id]
    with pytest.raises(RpcError, match=f"Gate not found: {ask}"):
        await resolve(env, ask)
    other = env.agents.add(worktree_id="wt_a")
    with pytest.raises(RpcError, match="No Run is bound"):
        await env.call("orchestration.gate-list", {}, caller=f"terminal:{other.terminal_id}")
    with pytest.raises(RpcError, match="is bound to"):
        await env.call(
            "orchestration.gate-resolve",
            {"gate_id": g2.id, "resolution": "x"},
            caller=f"terminal:{other.terminal_id}",
        )


async def test_mail_never_takes_a_gate_for_a_question(env, run):
    g = await create(env, (await task(env, run)).id)
    assert not env.orch.open_gate(env.coord_handle)
    sent = await env.call(
        "orchestration.send",
        {"to": env.coord_handle, "subject": "re", "thread_id": g.id},
        caller="owner",
    )
    await env.call(
        "orchestration.reply",
        {"message_id": sent.message.id, "body": "Toss"},
        caller=env.coord_handle,
    )
    assert env.orch._gates_of(id=g.id)[0].status == "pending"
