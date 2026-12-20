"""Closing a finished worker: the clock (docs/07 scenes 4, 5), keep-open, release, abandon."""

from __future__ import annotations

import asyncio

import pytest

from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import ErrorCode, RpcError

from .v28_b import start


async def closed(life, res, timeout: float = 3.0):
    end = asyncio.get_running_loop().time() + timeout
    while life.d(res).release_state != "released":
        assert asyncio.get_running_loop().time() < end, life.d(res)
        await asyncio.sleep(0.01)
    await life.orch.idle()


async def temp_worker(life, **kw):
    kw.setdefault("worktree_id", "wt_a")  # not a new worktree: it closes on its own
    return await start(life.env, **kw)


@pytest.mark.parametrize("outcome", ["succeeded", "failed"])
async def test_the_clock_runs_while_it_rests_and_starts_afresh(life, outcome):
    res = await temp_worker(life)
    await life.works(res)
    from .v28_b import done

    await done(life.env, life.d(res), outcome=outcome)
    assert life.d(res).auto_close_at is None  # its turn still runs
    before = now_ms()
    await life.rests(res)
    at = life.d(res).auto_close_at
    assert before + 119_000 < at <= now_ms() + 120_000
    assert life.env.d.events_of("orchestration.dispatch")[-1]["dispatch"]["auto_close_at"] == at
    await life.rests(res, None)
    assert life.d(res).auto_close_at == at  # resting on changes nothing
    await life.works(res)  # a minute later someone talks to it
    assert life.d(res).auto_close_at is None
    assert life.env.d.events_of("orchestration.dispatch")[-1]["dispatch"]["auto_close_at"] is None
    await asyncio.sleep(0.005)
    await life.rests(res)
    assert life.d(res).auto_close_at > at  # two new minutes
    life.orch.auto_close_s = 0.02
    await life.works(res)
    await life.rests(res)
    await closed(life, res)
    d = life.d(res)
    assert life.env.agents.stopped == [res.agent_session_id]
    assert d.closed_at and d.auto_close_at is None
    assert life.orch.get_dispatch(d.id).worker_state == outcome  # the outcome stands
    assert life.env.ws.get_worktree("wt_a") is not None  # worktrees are never deleted
    assert "Worker exited without reporting" not in life.escalations()


async def test_a_turn_at_the_deadline_suspends_the_close(life):
    res = await temp_worker(life)
    await life.report(res)
    with life.env.d.store.tx() as c:  # a turn began, its event is still under way
        c.execute("UPDATE worker_dispatches SET auto_close_at=1")
        c.execute("UPDATE agent_sessions SET state='working' WHERE id=?", (res.agent_session_id,))
    await life.orch._auto_close(res.dispatch.id)
    assert life.env.agents.stopped == [] and life.d(res).auto_close_at is None


async def test_chat_workers_close_too_and_their_row_leaves(life):
    life.orch.auto_close_s = 0.02
    res = await temp_worker(life, mode="chat")
    await life.report(res)
    await closed(life, res)
    assert life.env.chat.released == [life.d(res).chat_session_id]
    assert life.env.agents.get(res.agent_session_id).ended_at
    assert life.env.chat.interrupts == []


async def test_who_stays_open_by_default(life):
    env = life.env
    person = await start(env)  # a person's agent, in a new worktree
    bots = await start(env, caller="bot-chat:bc_1", project_id="prj_1")
    helper = await start(env, caller=bots.dispatch.assignee_handle)  # a bot's worker's worker
    here = await temp_worker(life)
    asked = await temp_worker(life, keep_open=True)
    closes = await start(env, keep_open=False)
    assert [life.d(r).keep_open for r in (person, bots, helper, here, asked, closes)] == [
        True,
        False,
        False,
        False,
        True,
        False,
    ]
    for r in (person, bots, helper, here, asked, closes):
        await life.report(r)
    armed = [life.d(r).auto_close_at is not None for r in (person, bots, helper, here, asked)]
    assert armed == [False, True, True, True, False]


async def test_the_setting_stops_and_starts_the_clocks(life):
    res = await temp_worker(life)
    await life.report(res)
    assert life.d(res).auto_close_at
    for value, armed in ((False, False), (True, True)):
        await life.env.call(
            "settings.update", {"worker_auto_close": value}, caller="owner", client="tui"
        )
        assert (life.d(res).auto_close_at is not None) is armed
    life.setting(worker_auto_close=False)  # edited by hand: read again when the clock runs out
    with life.env.d.store.tx() as c:
        c.execute("UPDATE worker_dispatches SET auto_close_at=1")
    await life.orch._auto_close(res.dispatch.id)
    assert life.env.agents.stopped == [] and life.d(res).auto_close_at is None


async def test_keep_open_wins_until_the_close_is_committed(life):
    res = await temp_worker(life)
    kept = await life.act("keep-open", res, caller=life.env.coord_handle)  # while it works
    assert (kept.state, kept.reason) == ("retained", "user_requested")
    await life.report(res)
    assert life.d(res).auto_close_at is None and life.d(res).keep_open
    # a release clears a coordinator's keep
    go = life.gate("stop")
    release = asyncio.create_task(life.act("release", res))
    await life.reached["stop"].wait()
    assert life.d(res).release_state == "pending"
    late = await life.orch.worker_keep_open("owner", res.dispatch.id)
    assert late.state == "release_pending" and not life.d(res).keep_open
    go.set()
    out = await release
    assert (out.state, out.process_action) == ("released", "closed_agent_terminal")
    assert (await life.act("release", res)).state == "already_released"
    assert (await life.act("keep-open", res)).state == "already_released"


async def test_only_a_person_undoes_a_persons_keep(life):
    res = await temp_worker(life)
    await life.act("keep-open", res, client="tui")
    with pytest.raises(RpcError, match="chose Keep open"):
        await life.act("stop", res, caller=life.env.coord_handle)
    await life.report(res)
    out = await life.act("release", res, caller=life.env.coord_handle)
    assert (out.state, out.reason) == ("retained", "user_kept")
    assert life.env.agents.stopped == []
    assert (await life.act("release", res, client="tui")).state == "released"


async def test_release_refuses_a_running_worker_and_keeps_borrowed_ones(life):
    res = await temp_worker(life)
    with pytest.raises(RpcError, match="only a settled worker can release") as e:
        await life.act("release", res)
    assert e.value.code == ErrorCode.BAD_STATE
    other = life.env.agents.add(worktree_id="wt_a")
    life.env.agents.set_state(other.id, "done")
    b = await start(life.env, agent=None, terminal_id=other.terminal_id)
    await life.report(b)
    assert life.d(b).auto_close_at is None
    out = await life.act("release", b)
    assert (out.state, out.reason) == ("retained", "borrowed")
    assert life.env.agents.stopped == []


async def test_an_unproven_close_is_unknown_and_can_be_retried(life, monkeypatch):
    res = await temp_worker(life)
    await life.report(res)

    async def stuck(sid):
        raise RpcError(ErrorCode.UNAVAILABLE, "the agent did not exit")

    good = life.env.agents.stop
    monkeypatch.setattr(life.env.agents, "stop", stuck)
    out = await life.act("release", res)
    assert out.state == "release_unknown" and "did not exit" in out.warnings[0]
    assert "worker-show" in out.next and life.d(res).release_state == "unknown"
    with pytest.raises(RpcError, match="cannot tell whether"):
        await life.send(res, "more")  # no second worker beside one that may run
    assert len(life.all()) == 1
    monkeypatch.setattr(life.env.agents, "stop", good)
    assert (await life.act("release", res)).state == "released"


async def test_a_chat_in_a_turn_is_released_when_it_ends(life):
    res = await temp_worker(life, mode="chat")
    await life.report(res)
    await life.works(res)  # the user writes to it
    out = await life.act("release", res)
    assert out.state == "release_pending" and life.env.chat.released == []
    await life.rests(res)
    assert life.d(res).release_state == "released"


async def test_abandon_takes_the_task_back_and_touches_nothing(life):
    res = await temp_worker(life)
    w = res.dispatch.assignee_handle
    with pytest.raises(RpcError, match="while you are working it"):
        await life.act("abandon", res, caller=w)
    out = await life.act("abandon", res, caller=life.env.coord_handle)
    assert out.state == "abandoned" and "no process was stopped" in out.warnings[0]
    d = life.d(res)
    assert (d.status, d.termination_reason, d.keep_open) == ("failed", "abandoned", True)
    assert life.orch.get_task(d.task_id).status == "blocked" and d.failure_count == 0
    assert life.env.agents.stopped == []
    assert "already abandoned" in (await life.act("abandon", res)).warnings[0]
    out = await life.act("release", res)
    assert (out.state, out.reason) == ("retained", "identity_unproven")
    life.end(res.agent_session_id)  # it ends by itself: quietly
    await life.orch.idle()
    assert life.escalations() == [] and life.d(res).release_state == "released"


async def test_codex_is_started_with_warnings_and_never_closed_for_the_user(life):
    life.orch.auto_close_s = 0.0
    res = await temp_worker(life, agent="aider")
    said = " ".join([*res.warnings, res.next])
    assert (
        "cannot read Aider's state" in said and f"worker-read --dispatch {res.dispatch.id}" in said
    )
    from .v28_b import done

    await done(life.env, res)
    ref = life.orch.ref_for_dispatch(res.dispatch.id)
    seen = life.orch.backends.of(ref).observe(ref)
    assert (seen.liveness, seen.phase) == ("unverifiable", "unknown")
    await asyncio.sleep(0.05)
    assert life.d(res).auto_close_at is None and life.env.agents.stopped == []
    with pytest.raises(RpcError, match="cannot tell whether"):
        await life.send(res, "more")
    assert (await life.act("release", res)).process_action == "closed_agent_terminal"
    assert life.orch.backends.of(ref).observe(ref).liveness == "exited"


async def test_reset_forgets_the_clock(life):
    res = await temp_worker(life)
    await life.report(res)
    assert life.orch._close_timers
    await life.env.call("orchestration.reset", {"scope": "all"}, caller="owner")
    assert not life.orch._close_timers
    await life.orch._auto_close(res.dispatch.id)  # a timer that was about to fire
