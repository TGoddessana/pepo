"""dispatch to an open terminal or chat, dispatch-show, brief (docs/07 section 3)."""

from __future__ import annotations

import pytest

from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.orchestration import text
from pepo.orchestration.backends.terminal_life import TerminalLife

from .v28_a import done, start, task_of


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(TerminalLife, "paste_enter_delay_s", 0)


@pytest.fixture
async def task(env):
    run = await env.call("orchestration.run-create", {"objective": "g"}, caller=env.coord_handle)
    return await env.call(
        "orchestration.task-create",
        {"run_id": run.id, "spec": "line one\nline two", "title": "Two lines"},
        caller=env.coord_handle,
    )


def open_agent(env, state: str | None = "done"):
    a = env.agents.add(worktree_id="wt_a")
    if state:
        env.agents.set_state(a.id, state)
    return a, f"terminal:{a.terminal_id}"


def open_chat(env, cid: str = "c1") -> str:
    with env.d.store.tx() as c:
        c.execute(
            "INSERT INTO chat_sessions(id, cwd, created_at, updated_at) VALUES (?,'/',1,1)", (cid,)
        )
    return f"chat:{cid}"


async def dispatch(env, task_id, to=None, caller=None, **params):
    if to:
        params["to"] = to
    return await env.call(
        "orchestration.dispatch", {"task_id": task_id, **params}, caller=caller or env.coord_handle
    )


async def test_dry_run_previews_and_changes_nothing(env, task):
    _, to = open_agent(env)
    r = await dispatch(env, task.id, dry_run=True)
    assert r.dispatch is None and r.dry_run and not r.injected
    assert "Your dispatch ID is: dsp_dryrun" in r.preamble and r.preamble.endswith("line two")
    await dispatch(env, task.id, to, dry_run=True, request_id="req_dry")
    count = (
        "SELECT (SELECT COUNT(*) FROM dispatch_contexts), (SELECT COUNT(*) FROM mutation_receipts)"
    )
    assert tuple(env.d.store.conn.execute(count).fetchone()) == (0, 0)
    assert env.orch.get_task(task.id).status == "ready"
    with pytest.raises(RpcError, match="Missing --to"):
        await dispatch(env, task.id)


async def test_inject_gives_the_brief_and_its_report_settles_the_task(env, task):
    a, to = open_agent(env)
    r = await dispatch(env, task.id, to, inject=True, return_preamble=True)
    d = r.dispatch
    assert r.injected and r.next.startswith("pepo wakes you when workers report")
    assert d.supervised is False and d.owns_terminal is False and d.worker_state is None
    assert (d.status, d.assignee_handle, d.creator_handle) == ("dispatched", to, env.coord_handle)
    assert task_of(env, d).status == "dispatched"
    typed = env.pty.typed(a.terminal_id)
    body = r.preamble.replace("\n", "\r")
    assert typed == f"\x1b[200~{body}\x1b[201~\r"  # one paste, then Enter
    assert f"--dispatch-id {d.id}" in r.preamble
    # brief and dispatch-show print the same words
    b = await env.call("orchestration.brief", {"dispatch_id": d.id}, caller=to)
    assert (b.dispatch_id, b.task_id, b.text) == (d.id, task.id, r.preamble)
    show = await env.call("orchestration.dispatch-show", {"task_id": task.id, "preamble": True})
    assert show.dispatch.id == d.id and show.preamble == r.preamble
    stranger = open_agent(env)[1]
    with pytest.raises(RpcError, match="does not belong to this worker or Run"):
        await env.call("orchestration.brief", {"dispatch_id": d.id}, caller=stranger)
    # its report, sent without naming the Dispatch, settles the Task like any worker's
    await env.call(
        "orchestration.send",
        {
            "to": "coordinator",
            "type": "worker_done",
            "subject": "ok",
            "payload": {"outcome": "succeeded"},
        },
        caller=to,
    )
    d = env.orch.get_dispatch(d.id)
    assert (d.status, d.termination_reason) == ("completed", "reported")
    assert task_of(env, d).status == "completed" and task_of(env, d).result == "ok"
    assert env.agents.stopped == [] and env.pty.closed == []


async def test_a_chat_gets_the_brief_as_a_message(env, task):
    to = open_chat(env)
    r = await dispatch(env, task.id, to, inject=True, return_preamble=True)
    (sent,) = env.chat.sent
    assert sent == ("c1", r.preamble, "pepo")
    assert "The coordinator cannot see this chat." in r.preamble
    assert env.chat.displays[0]["source"]["label"] == "Two lines"
    # its turn ends without a report: the coordinator hears of it
    assert len(env.chat.turn_end) == 2
    for cb in env.chat.turn_end:
        await cb("c1", "success")
    await env.orch.idle()
    stops = [m for m in env.messages(env.coord_handle) if m["type"] == "escalation"]
    assert [m["subject"] for m in stops] == ["Worker stopped without reporting"]
    await done(env, r, outcome="failed", subject="cannot")
    assert task_of(env, r).status == "failed"
    assert env.orch.get_dispatch(r.dispatch.id).failure_count == 0


async def test_without_inject_nothing_is_typed(env, task):
    a, to = open_agent(env, None)
    r = await dispatch(env, task.id, to)
    assert not r.injected and r.preamble is None and env.pty.typed(a.terminal_id) == ""
    assert f"pepo orchestration brief --dispatch {r.dispatch.id}" in r.next
    with pytest.raises(RpcError) as e:
        await dispatch(env, task.id, to)
    assert e.value.message == f"Task {task.id} is dispatched; only ready tasks can be dispatched"


async def test_inject_needs_an_agent_that_can_read_it(env, task):
    with pytest.raises(RpcError, match="this coordinator's own terminal"):
        await dispatch(env, task.id, env.coord_handle, inject=True)
    gone, to = open_agent(env)
    env.agents.set_state(gone.id, "done", ended=True)
    with pytest.raises(RpcError) as e:
        await dispatch(env, task.id, to, inject=True)
    assert "no recognized agent detected" in e.value.message
    asks, to = open_agent(env, "waiting")
    with pytest.raises(RpcError, match="waiting on a prompt"):
        await dispatch(env, task.id, to, inject=True)
    assert env.pty.typed(asks.terminal_id) == ""
    for bad, code in (
        ("terminal:nope", ErrorCode.NOT_FOUND),
        ("chat:nope", ErrorCode.NOT_FOUND),
        ("bot:scout", ErrorCode.INVALID_PARAMS),
        ("owner", ErrorCode.INVALID_PARAMS),
    ):
        with pytest.raises(RpcError) as e:
            await dispatch(env, task.id, bad, inject=True)
        assert e.value.code == code
    chat = open_chat(env, "chat_b")
    with env.d.store.tx() as c:
        c.execute(
            "INSERT INTO bot_chats(id, bot_id, chat_session_id, kind, created_at)"
            " VALUES ('bc_1','bot_1','chat_b','home',?)",
            (now_ms(),),
        )
    with pytest.raises(RpcError, match="not bot:scout"):
        await dispatch(env, task.id, chat, inject=True)
    assert env.orch.get_task(task.id).status == "ready"


async def test_a_busy_or_finished_workers_terminal_is_not_given_away(env, task):
    res = await start(env)
    to = res.dispatch.assignee_handle
    with pytest.raises(RpcError) as e:
        await dispatch(env, task.id, to)
    assert e.value.message == (
        f"{to} already has an active dispatch ({res.dispatch.id} for task {res.dispatch.task_id})"
    )
    await done(env, res)
    with pytest.raises(RpcError) as e:  # it still closes on its clock
        await dispatch(env, task.id, to)
    assert f"is still held by finished Dispatch {res.dispatch.id}" in e.value.message
    assert e.value.data["next"].endswith(f"worker-start --task {task.id} --terminal {to}")
    env.d.store.conn.execute("UPDATE worker_dispatches SET owns_terminal=0")  # borrowed
    assert (await dispatch(env, task.id, to)).dispatch.assignee_handle == to


async def test_a_failed_delivery_counts_and_gives_the_task_back(env, task, monkeypatch):
    _, to = open_agent(env)

    async def broken(*a):
        raise RpcError(ErrorCode.UNAVAILABLE, "pty gone")

    monkeypatch.setattr(env.pty, "send", broken)
    with pytest.raises(RpcError, match="pty gone"):
        await dispatch(env, task.id, to, inject=True)
    show = await env.call("orchestration.dispatch-show", {"task_id": task.id})
    d = show.dispatch
    assert (d.status, d.failure_count, d.termination_reason) == ("failed", 1, "start_failed")
    assert env.orch.get_task(task.id).status == "ready"


async def test_an_unsupervised_worker_that_exits_is_a_lost_attempt(env, task):
    a, to = open_agent(env)
    r = await dispatch(env, task.id, to, inject=True)
    env.agents.set_state(a.id, "working", transition="prompt-submitted")
    env.agents.set_state(a.id, "done", transition="turn-finished")
    await env.orch.idle()
    env.agents.set_state(a.id, "done", ended=True)
    await env.orch.idle()
    d = env.orch.get_dispatch(r.dispatch.id)
    assert (d.status, d.failure_count, d.termination_reason) == ("failed", 1, "exited")
    assert env.orch.get_task(task.id).status == "ready"
    assert [m["subject"] for m in env.messages(env.coord_handle)] == [
        "Worker stopped without reporting",
        "Worker exited without reporting",
    ]
    # retried on another terminal through worker-start; both attempts are listed
    res = await start(env, task_id=task.id, retry_of=d.id)
    assert res.dispatch.failure_count == 1
    show = await env.call("orchestration.dispatch-show", {"task_id": task.id, "preamble": True})
    assert [x.id for x in show.attempts] == [d.id, res.dispatch.id]
    # a launched worker's brief is the very prompt it started with
    assert show.preamble == env.agents.launched[-1]["prompt"]


async def test_the_coordinator_may_settle_or_gate_an_unsupervised_task(env, task):
    _, to = open_agent(env)
    r = await dispatch(env, task.id, to)
    with pytest.raises(RpcError, match="cannot move to ready while Dispatch"):
        await env.call(
            "orchestration.task-update",
            {"task_id": task.id, "status": "ready"},
            caller=env.coord_handle,
        )
    await env.call(
        "orchestration.gate-create",
        {"task_id": task.id, "question": "Really?"},
        caller=env.coord_handle,
    )
    assert env.orch.get_dispatch(r.dispatch.id).status == "completed"
    assert env.orch.get_task(task.id).status == "blocked"
    assert env.orch.worker_dispatch_of(to, active_only=True) is None  # free for the next Task


async def test_a_fresh_agents_brief_keeps_what_was_added_to_the_task(env):
    res = await start(env)
    prompt = text.build_dispatch_preamble(
        task_id=res.dispatch.task_id,
        dispatch_id=res.dispatch.id,
        task_spec="fix it\n\nEarlier work on this worker: ...",
    )
    env.d.store.conn.execute(
        "UPDATE agent_sessions SET prompt=? WHERE id=?", (prompt, res.agent_session_id)
    )
    assert env.orch.brief(res.dispatch.id).text == prompt
    # the same agent took a later Task in place: its first prompt is not this Dispatch's
    env.d.store.conn.execute(
        "UPDATE agent_sessions SET prompt=? WHERE id=?",
        (prompt.replace(res.dispatch.id, "dsp_earlier"), res.agent_session_id),
    )
    assert env.orch.brief(res.dispatch.id).text.endswith("=== TASK ===\nfix the flaky test")
    with pytest.raises(RpcError, match="Dispatch dsp_x was not found."):
        env.orch.brief("dsp_x")
