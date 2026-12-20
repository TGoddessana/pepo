"""--retry-request and request-show (docs/07 section 8, scene 16)."""

from __future__ import annotations

import asyncio

import pytest

from pepo.contracts import rpc
from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import DAY_MS
from pepo.orchestration import receipts
from pepo.orchestration.service import Orchestrator

from .v28_a import start


def count(env, table: str) -> int:
    return env.d.store.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


async def show(env, request_id, caller=None):
    return await env.call(
        "orchestration.request-show", {"request_id": request_id}, caller=caller or env.coord_handle
    )


async def test_the_same_request_happens_once(env):
    res = await start(env, request_id="req_1")
    again = await start(env, request_id="req_1")
    assert isinstance(again, rpc.WorkerStarted)
    assert again.dispatch.id == res.dispatch.id and len(env.agents.launched) == 1
    assert count(env, "dispatch_contexts") == count(env, "tasks") == 1
    s = await show(env, "req_1")
    assert s.state == "completed" and s.method == "orchestration.worker-start"
    assert s.receipt["dispatch"]["id"] == res.dispatch.id and s.created_at and s.updated_at
    assert s.interpretation == (
        "Request req_1 already took effect (orchestration.worker-start). Replaying it with"
        " --retry-request req_1 returns the recorded outcome and starts nothing new."
    )
    # other input under the same id is refused; another caller's id is its own
    for method, params in (
        ("orchestration.worker-start", {"spec": "else", "agent": "fake"}),
        ("orchestration.run-create", {"objective": "x"}),
    ):
        with pytest.raises(RpcError) as e:
            await env.call(method, {**params, "request_id": "req_1"}, caller=env.coord_handle)
        assert e.value.code == ErrorCode.CONFLICT
        assert "already used with different input" in e.value.message
    assert (await show(env, "req_1", caller="owner")).state == "absent"
    # no id: every call is a new change
    await start(env)
    await start(env)
    assert len(env.agents.launched) == 3 and count(env, "mutation_receipts") == 1


async def test_replayed_results_fit_their_result_model(env):
    me = env.coord_handle

    async def twice(method, params, caller=me):
        params = {**params, "request_id": f"req_{method}_{params.get('peek')}"}
        a = await env.call(method, params, caller=caller)
        b = await env.call(method, params, caller=caller)
        model = rpc.METHODS[method][1]
        assert type(b) is model
        assert b == model.model_validate(a.model_dump(mode="json"))
        return b

    run = await twice("orchestration.run-create", {"objective": "g"})
    t = await twice("orchestration.task-create", {"run_id": run.id, "spec": "s"})
    await twice("orchestration.task-update", {"task_id": t.id, "status": "blocked"})
    g = await twice("orchestration.gate-create", {"task_id": t.id, "question": "?"})
    await twice("orchestration.gate-resolve", {"gate_id": g.id, "resolution": "y"})
    await twice("orchestration.send", {"to": me, "subject": "hi"}, caller="owner")
    box = await twice("orchestration.check", {})  # a lost batch comes back
    assert [m.subject for m in box.messages] == ["hi"]
    res = await start(env)
    await twice("orchestration.worker-stop", {"dispatch_id": res.dispatch.id})
    await twice("orchestration.reset", {"scope": "all"})
    assert count(env, "mutation_receipts") == 9  # a reset keeps them


async def test_scene_16_a_dropped_start_goes_on_and_its_retry_joins_it(env, monkeypatch):
    gate = asyncio.Event()
    launch = env.agents.launch

    async def slow(**kw):
        await gate.wait()
        return await launch(**kw)

    monkeypatch.setattr(env.agents, "launch", slow)
    first = asyncio.create_task(start(env, request_id="req_w"))
    await asyncio.sleep(0.01)
    first.cancel()  # its connection dropped
    with pytest.raises(asyncio.CancelledError):
        await first
    s = env.orch.request_show(env.coord_handle, "req_w")
    did = env.d.store.conn.execute("SELECT id FROM dispatch_contexts").fetchone()[0]
    assert s.state == "pending" and s.receipt == {"accepted": {"dispatch_id": did}}
    assert s.next == f"pepo orchestration worker-show --dispatch {did}"
    assert "Do not issue a fresh mutation." in s.interpretation
    retries = [asyncio.create_task(start(env, request_id="req_w")) for _ in range(2)]
    await asyncio.sleep(0.01)
    assert not any(t.done() for t in retries)  # they wait for the one that runs
    gate.set()
    a, b = await asyncio.gather(*retries)
    assert a.dispatch.id == b.dispatch.id == did and a.dispatch.worker_state == "ready"
    assert len(env.agents.launched) == 1
    assert (await start(env, request_id="req_w")).dispatch.id == did
    assert env.orch._requests == {}


async def test_an_error_is_shared_but_not_recorded(env):
    env.agents.fail_next = True
    calls = [
        env.d.invoke(
            "orchestration.worker-start",
            {"spec": "x", "agent": "fake", "request_id": "req_e"},
            caller=env.coord_handle,
        )
        for _ in range(2)
    ]
    out = await asyncio.gather(*calls, return_exceptions=True)
    assert [type(e) for e in out] == [RpcError, RpcError] and out[0].message == out[1].message
    s = await show(env, "req_e")
    assert s.state == "absent" and "Absent is not proof that nothing happened." in s.interpretation
    res = await start(env, spec="x", request_id="req_e")  # the same id may try again
    assert res.dispatch.worker_state == "ready" and len(env.agents.launched) == 1


async def test_after_a_restart_a_cut_off_change_is_not_run_again(env, monkeypatch):
    async def hangs(**kw):
        await asyncio.Event().wait()

    monkeypatch.setattr(env.agents, "launch", hangs)
    call = asyncio.create_task(start(env, request_id="req_cut"))
    await asyncio.sleep(0.01)
    did = env.d.store.conn.execute("SELECT id FROM dispatch_contexts").fetchone()[0]
    await env.orch.shutdown()
    with pytest.raises(asyncio.CancelledError):
        await call
    env.d.services["orchestration"] = env.orch = Orchestrator(env.d)
    s = await show(env, "req_cut")
    assert s.state == "pending" and "pepo may have restarted" in s.interpretation
    with pytest.raises(RpcError) as e:
        await start(env, request_id="req_cut")
    assert e.value.message == (
        f"Request req_cut was accepted as Dispatch {did} before restart. Inspect that Dispatch; do"
        " not start another worker."
    )
    assert e.value.data["next"] == f"pepo orchestration worker-show --dispatch {did}"
    assert count(env, "dispatch_contexts") == 1


async def test_after_a_restart_only_a_stop_is_repeated(env):
    res = await start(env)
    stop = {"dispatch_id": res.dispatch.id, "request_id": "req_s"}
    create = {"objective": "g", "request_id": "req_c"}
    for method, params in (
        ("orchestration.worker-stop", rpc.WorkerStopParams(**stop)),
        ("orchestration.run-create", rpc.RunCreateParams(**create)),
    ):
        env.orch._begin_receipt(
            receipts._Request(
                env.coord_handle,
                params.request_id,
                method,
                receipts._hash(method, params),
                now_ms(),
            )
        )
    out = await env.call("orchestration.worker-stop", stop, caller=env.coord_handle)
    assert out.state == "stopped" and (await show(env, "req_s")).state == "completed"
    with pytest.raises(RpcError) as e:
        await env.call("orchestration.run-create", create, caller=env.coord_handle)
    assert e.value.code == ErrorCode.BAD_STATE and "may have been accepted before restart" in (
        e.value.message
    )


async def test_reads_leave_no_receipt(env):
    for params in ({"peek": True}, {"all": True}):
        await env.call("orchestration.check", {**params, "request_id": "req_p"}, caller="owner")
    assert count(env, "mutation_receipts") == 0


async def test_old_receipts_make_room_and_pending_ones_stay(env, monkeypatch):
    monkeypatch.setattr(receipts, "MAX_ROWS", 4)
    monkeypatch.setattr(receipts, "PRUNE_BATCH", 1)

    def put(rid, state, at):
        env.d.store.conn.execute(
            "INSERT INTO mutation_receipts VALUES (?,?,?,?,?,?,?,?)",
            (rid, "owner", "m", "h", state, None, at, at),
        )

    def ids():
        q = "SELECT request_id FROM mutation_receipts ORDER BY rowid"
        return [r[0] for r in env.d.store.conn.execute(q)]

    async def create(rid):
        await env.call("orchestration.run-create", {"objective": "x", "request_id": rid})

    now = now_ms()
    put("stale", "completed", now - 31 * DAY_MS)
    put("stuck", "pending", now - 31 * DAY_MS)
    put("old", "completed", now - 2)
    put("new", "completed", now - 1)
    await create("a")
    assert ids() == ["stuck", "old", "new", "a"]
    await create("b")  # full: the oldest outcome goes
    assert ids() == ["stuck", "new", "a", "b"]
    env.d.store.conn.execute("UPDATE mutation_receipts SET state='pending'")
    with pytest.raises(RpcError, match="ledger is full of unresolved operations"):
        await create("c")
    assert ids() == ["stuck", "new", "a", "b"]
