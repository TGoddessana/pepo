"""docs/07 section 1, the failure rules: what a Task and its failure count do after each ending."""

from __future__ import annotations

import pytest

from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import WorkerState

from .v28_a import done, start, task_of, update


def reason(env, res) -> str | None:
    return env.orch.get_dispatch(res.dispatch.id).termination_reason


async def exits(env, res) -> None:
    env.agents.set_state(res.agent_session_id, "done", ended=True)
    await env.orch.idle()


async def refused(env, **params) -> RpcError:
    with pytest.raises(RpcError) as e:
        await start(env, **params)
    return e.value


async def test_a_reported_failure_ends_the_task_and_is_not_counted(env):
    res = await start(env)
    await done(env, res, outcome="failed", subject="no access to the repo")
    d, t = env.orch.get_dispatch(res.dispatch.id), task_of(env, res)
    assert (d.status, d.worker_state, d.failure_count) == ("failed", "failed", 0)
    assert d.last_error == "no access to the repo" and reason(env, res) == "reported"
    assert t.status == "failed" and t.result == "no access to the repo" and t.completed_at
    # a failed Task takes no plain start; naming the attempt retries it
    e = await refused(env, task_id=t.id)
    assert e.message == f"Task {t.id} is failed; only a ready Task can start."
    assert "--retry-of" in e.data["next"]
    again = await start(env, task_id=t.id, retry_of=d.id)
    assert again.dispatch.retry_of == d.id and again.dispatch.failure_count == 0
    assert task_of(env, res).status == "dispatched"


async def test_scene_2_three_exits_break_the_circuit_and_reopening_counts_from_zero(env):
    res = await start(env)
    tid = res.dispatch.task_id
    for n in (1, 2):
        await exits(env, res)
        d = env.orch.get_dispatch(res.dispatch.id)
        assert (d.status, d.failure_count) == ("failed", n) and reason(env, res) == "exited"
        assert task_of(env, res).status == "ready"
        res = await start(env, task_id=tid, retry_of=res.dispatch.id)
        assert res.dispatch.failure_count == n
    await exits(env, res)
    last = env.orch.get_dispatch(res.dispatch.id)
    assert (last.status, last.failure_count) == ("circuit_broken", 3)
    assert task_of(env, res).status == "failed"
    for params in ({"retry_of": last.id}, {}):
        e = await refused(env, task_id=tid, **params)
        assert e.code == ErrorCode.REFUSED
        assert e.message == (
            f"Task {tid} failed 3 times, so pepo will not retry it again (last error: worker exited"
            " without reporting). Report the failure to the user instead of retrying."
        )
        assert e.data["failure_count"] == 3
    # the user asks: the coordinator opens it again
    assert (await update(env, tid, "ready")).status == "ready"
    assert (await refused(env, task_id=tid, retry_of=last.id)).data["failure_count"] == 3
    fresh = await start(env, task_id=tid)
    assert fresh.dispatch.failure_count == 0 and fresh.dispatch.retry_of is None
    await exits(env, fresh)
    assert env.orch.get_dispatch(fresh.dispatch.id).failure_count == 1
    assert task_of(env, res).status == "ready"


async def test_only_a_retry_carries_the_count_over(env):
    res = await start(env)
    await exits(env, res)
    fresh = await start(env, task_id=res.dispatch.task_id)
    assert fresh.dispatch.failure_count == 0 and fresh.dispatch.retry_of is None


async def test_scene_3_a_stopped_task_is_blocked_and_not_ready(env):
    res = await start(env)
    tid, did = res.dispatch.task_id, res.dispatch.id
    await env.call("orchestration.worker-stop", {"dispatch_id": did}, caller=env.coord_handle)
    d = env.orch.get_dispatch(did)
    assert (d.status, d.failure_count) == ("failed", 0) and reason(env, res) == "stopped"
    assert task_of(env, res).status == "blocked"
    ready = await env.call(
        "orchestration.task-list", {"status": ["ready"]}, caller=env.coord_handle
    )
    assert ready.tasks == []
    e = await refused(env, task_id=tid)
    assert e.message == f"Task {tid} is blocked; only a ready Task can start."
    retry = await start(env, task_id=tid, retry_of=did)
    assert retry.dispatch.retry_of == did and retry.dispatch.failure_count == 0
    # an abandoned worker does the same to its Task (orca: worker-dispatch-abandon.ts)
    env.orch._set_worker(retry.dispatch.id, WorkerState.ABANDONED)
    env.orch.settle_stopped(retry.dispatch.id, "abandoned")
    assert reason(env, retry) == "abandoned" and task_of(env, res).status == "blocked"
    assert env.orch.claim_task_start(tid, retry.dispatch.id).failures == 0


async def test_a_retry_names_the_latest_settled_dispatch_of_that_task(env):
    a, b = await start(env), await start(env, spec="other")
    ta = a.dispatch.task_id
    e = await refused(env, task_id=ta, retry_of=a.dispatch.id)  # it still works
    assert e.message == f"Task {ta} cannot retry from Dispatch {a.dispatch.id}."
    assert (await refused(env, task_id=ta)).message == (
        f"Task {ta} is dispatched; only a ready Task can start."
    )
    await exits(env, a)
    await exits(env, b)
    e = await refused(env, task_id=ta, retry_of=b.dispatch.id)  # another Task's
    assert "cannot retry from" in e.message and "dispatch-show" in e.data["next"]
    a2 = await start(env, task_id=ta, retry_of=a.dispatch.id)
    await exits(env, a2)
    with pytest.raises(RpcError, match="cannot retry from"):  # not the latest
        await start(env, task_id=ta, retry_of=a.dispatch.id)
    await done(env, await start(env, task_id=ta, retry_of=a2.dispatch.id))
    with pytest.raises(RpcError, match="is completed; only a ready Task"):
        await start(env, task_id=ta)


async def test_start_failure_counts_and_names_its_reason(env):
    env.agents.fail_next = True
    with pytest.raises(RpcError):
        await start(env)
    did = env.d.store.conn.execute("SELECT id FROM dispatch_contexts").fetchone()[0]
    d = env.orch.get_dispatch(did)
    assert (d.failure_count, d.termination_reason) == (1, "start_failed")
    assert env.orch.get_task(d.task_id).status == "ready"


async def test_a_daemon_restart_is_not_a_failure(env):
    res = await start(env)
    env.agents.d.store.conn.execute("UPDATE agent_sessions SET ended_at=1")
    assert env.orch.recover() == 1
    await env.orch.idle()  # v2.8 lane B: the worker is looked at once every domain is up
    d = env.orch.get_dispatch(res.dispatch.id)
    assert (d.failure_count, d.termination_reason) == (0, "restarted")
    assert task_of(env, res).status == "ready"


async def test_a_stop_in_flight_mutes_the_worker_and_ids_must_match(env):
    res = await start(env)
    with pytest.raises(RpcError, match="belongs to task"):
        await done(env, res, task_id="task_other")
    env.orch._set_worker(res.dispatch.id, WorkerState.STOPPING)
    with pytest.raises(RpcError, match="is stopping; its worker cannot report"):
        await done(env, res)
    # a stop that could not be confirmed: the worker's own report outranks it
    env.orch._set_worker(res.dispatch.id, WorkerState.STOP_UNKNOWN)
    await done(env, res)
    assert task_of(env, res).status == "completed"


async def test_an_ended_dispatch_closes_its_open_question(env):
    res = await start(env)
    w = res.dispatch.assignee_handle
    await env.call("orchestration.ask", {"question": "Which DB?", "timeout_s": 0}, caller=w)
    assert env.orch.open_gate(w)
    await env.call(
        "orchestration.worker-stop", {"dispatch_id": res.dispatch.id}, caller=env.coord_handle
    )
    assert not env.orch.open_gate(w)


# ------------------------------------------------------------------ task-update


async def test_task_update_never_moves_a_task_behind_a_working_worker(env):
    res = await start(env)
    tid, did = res.dispatch.task_id, res.dispatch.id
    for status in ("completed", "failed"):
        with pytest.raises(RpcError) as e:
            await update(env, tid, status)
        assert e.value.code == ErrorCode.BAD_STATE and e.value.message == (
            f"Task {tid} cannot move to {status} while supervised Dispatch {did} is active; stop"
            " or settle its worker first."
        )
    for status in ("ready", "pending", "blocked"):
        with pytest.raises(RpcError) as e:
            await update(env, tid, status)
        assert e.value.message == (
            f"Task {tid} cannot move to {status} while Dispatch {did} is active."
        )
    assert (await update(env, tid, "dispatched")).status == "dispatched"  # a no-op is fine
    assert env.orch.get_dispatch(did).status == "dispatched"


async def test_task_update_reopens_and_promotes(env):
    run = await env.call("orchestration.run-create", {"objective": "g"}, caller=env.coord_handle)

    async def create(spec, **kw):
        return await env.call(
            "orchestration.task-create",
            {"run_id": run.id, "spec": spec, **kw},
            caller=env.coord_handle,
        )

    a, b = await create("a"), await create("b")
    c = await create("c", deps=[a.id, b.id])
    held = await create("held")
    await update(env, held.id, "pending")  # parked on purpose: no dep will release it
    with pytest.raises(RpcError, match="cannot move to dispatched without an active Dispatch"):
        await update(env, a.id, "dispatched")
    t = await update(env, a.id, "completed", result="by hand")
    assert t.result == "by hand" and t.completed_at
    assert env.orch.get_task(c.id).status == "pending"
    await update(env, b.id, "completed")
    assert env.orch.get_task(c.id).status == "ready"
    assert env.orch.get_task(held.id).status == "pending"
    t = await update(env, a.id, "ready")
    assert t.status == "ready" and t.completed_at is None and t.result == "by hand"
    for bad in ({"status": "nope"}, {"result": "x"}, {}):
        with pytest.raises(RpcError) as e:
            await env.call(
                "orchestration.task-update", {"task_id": a.id, **bad}, caller=env.coord_handle
            )
        assert e.value.code == ErrorCode.INVALID_PARAMS
    # deps and parents stay inside the Run
    other = await env.call("orchestration.run-create", {"objective": "h"}, caller=env.coord_handle)
    for bad, words in (
        ({"deps": [a.id]}, f"Dependency task {a.id} must belong to run {other.id}"),
        ({"parent_id": a.id}, f"Parent task {a.id} must belong to run {other.id}"),
    ):
        with pytest.raises(RpcError) as e:
            await env.call(
                "orchestration.task-create",
                {"run_id": other.id, "spec": "x", **bad},
                caller=env.coord_handle,
            )
        assert e.value.message == words


async def test_only_the_coordinator_changes_tasks_in_its_run(env):
    res = await start(env)
    w = res.dispatch.assignee_handle
    with pytest.raises(RpcError) as e:
        await update(env, res.dispatch.task_id, "completed", caller=w)
    assert "so you cannot coordinate that Run" in e.value.message
    other = env.agents.add(worktree_id="wt_a")
    stranger = f"terminal:{other.terminal_id}"
    with pytest.raises(RpcError) as e:
        await update(env, res.dispatch.task_id, "completed", caller=stranger)
    assert e.value.code == ErrorCode.REFUSED
    assert f"which is bound to {env.coord_handle}" in e.value.message
