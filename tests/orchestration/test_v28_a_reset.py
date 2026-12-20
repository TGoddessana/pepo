"""reset --all | --tasks | --messages (docs/07 section 3)."""

from __future__ import annotations

import pytest

from pepo.bots.items import ItemStore, bot_actor
from pepo.contracts.rpc import RpcError
from pepo.contracts.status import ItemWorkerState

from .v28_a import start


def counts(env) -> dict[str, int]:
    tables = (
        "runs tasks dispatch_contexts worker_dispatches worker_approvals messages deliveries"
        " decision_gates"
    ).split()
    return {t: env.d.store.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}


@pytest.fixture
async def busy(env, monkeypatch):
    """A Run with a working worker that asked something, a gate, and read and unread mail."""
    res = await start(env, caller="bot-chat:bc_1", project_id="prj_1")
    w = res.dispatch.assignee_handle
    await env.call("orchestration.ask", {"question": "Which DB?", "timeout_s": 0}, caller=w)
    t = env.orch.create_task(run_id=res.dispatch.run_id, spec="later")
    await env.call("orchestration.gate-create", {"task_id": t.id, "question": "Go?"})
    await env.call("orchestration.send", {"to": w, "subject": "hi"})
    await env.call("orchestration.check", {}, caller=w)
    env.d.store.conn.execute(
        "INSERT INTO worker_approvals(id, dispatch_id, title, created_at) VALUES ('apr_1',?,'t',1)",
        (res.dispatch.id,),
    )
    forgotten: list[str] = []

    def forget(ids):
        assert counts(env)["dispatch_contexts"] == 1  # told before the rows go
        forgotten.extend(ids)

    monkeypatch.setattr(env.orch, "forget_dispatches", forget)
    return res, forgotten


async def reset(env, scope):
    return await env.call("orchestration.reset", {"scope": scope}, caller=env.coord_handle)


async def test_reset_all(env, busy):
    res, forgotten = busy
    out = await reset(env, "all")
    assert set(counts(env).values()) == {0} and forgotten == [res.dispatch.id]
    assert out.scope == "all" and out.removed["tasks"] == 2 and out.removed["decision_gates"] == 2
    # screens drop the row, the bot's work entry closes, the worker itself is left alone
    ev = env.d.events_of("orchestration.dispatch")[-1]["dispatch"]
    assert (ev["id"], ev["termination_reason"], ev["status"]) == (
        res.dispatch.id,
        "reset",
        "failed",
    )
    bw = env.d.store.conn.execute("SELECT state, close_reason FROM bot_work").fetchone()
    assert tuple(bw) == ("closed", "task_gone")
    assert env.agents.stopped == [] and env.pty.closed == []
    assert env.ws.get_worktree(res.worktree_id) is not None
    # its agent's later events find nothing and break nothing
    env.agents.set_state(res.agent_session_id, "done", ended=True)
    await env.orch.idle()
    assert counts(env)["messages"] == 0


async def test_reset_tasks_keeps_runs_and_mail(env, busy):
    res, forgotten = busy
    before = counts(env)
    await reset(env, "tasks")
    after = counts(env)
    assert after == {
        **before,
        "tasks": 0,
        "dispatch_contexts": 0,
        "worker_dispatches": 0,
        "worker_approvals": 0,
        "decision_gates": 1,
    }
    ask = env.d.store.conn.execute("SELECT kind, status FROM decision_gates").fetchone()
    assert tuple(ask) == ("ask", "timeout") and forgotten == [res.dispatch.id]


async def test_reset_messages_keeps_the_work(env, busy):
    _, forgotten = busy
    before = counts(env)
    await reset(env, "messages")
    assert counts(env) == {**before, "messages": 0, "deliveries": 0, "decision_gates": 1}
    assert env.d.store.conn.execute("SELECT kind FROM decision_gates").fetchone()[0] == "gate"
    assert forgotten == []


async def test_reset_needs_a_scope(env):
    with pytest.raises((RpcError, ValueError)):
        await env.call("orchestration.reset", {})


async def test_an_item_shows_a_deleted_worker_as_missing(env, busy):
    res, _ = busy
    with env.d.store.tx() as c:
        c.execute(
            "INSERT INTO chat_sessions(id, cwd, created_at, updated_at) VALUES ('chat_b','/',1,1)"
        )
        c.execute(
            "INSERT INTO bot_chats(id, bot_id, chat_session_id, kind, created_at)"
            " VALUES ('bc_1','bot_1','chat_b','home',1)"
        )
    items = ItemStore(env.d.store)
    uid = items.add(
        owner_bot_id="bot_1",
        chat_id="bc_1",
        title="Ship it",
        actor=bot_actor("bot_1", "bc_1"),
        links=[f"dispatch:{res.dispatch.id}"],
    ).uid

    def link():
        (ln,) = items._links(uid)
        return ln.state

    assert link() == ItemWorkerState.WORKING and items._open_work(uid)
    await reset(env, "tasks")
    assert link() == ItemWorkerState.MISSING
    assert items._open_work(uid) == []  # nothing left to wait for: the item can close
