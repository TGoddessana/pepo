"""pepo.orchestration.account_move on the real orchestrator: a worker moved to another AI
provider account keeps its Dispatch, its mail and its place, and is never seen stopping."""

from __future__ import annotations

from pepo.orchestration import account_move

from .test_v28_b_restart import working
from .v28_b import done


async def test_a_worker_at_rest_is_reopened_bound_and_only_then_stopped(life):
    res = await working(life, model="opus")
    old_handle = res.dispatch.assignee_handle
    old_agent = life.row(res)["agent_session_id"]
    mail = await life.send(res, "use email login")
    assert account_move.can_move(life.orch, old_agent)
    session = await account_move.move(life.orch, old_agent)
    await life.orch.idle()
    assert session is not None and session.id != old_agent
    kw = life.env.agents.launched[-1]
    # its own conversation, its saved options, no new prompt: it was at rest
    assert kw["resume"] == f"conv-{res.agent_session_id}" and kw["prompt"] is None
    assert (kw["model"], kw["worktree_id"]) == ("opus", "wt_a")
    d = life.d(res)
    assert d.status == "dispatched" and d.worker_state == "ready"
    assert d.assignee_handle != old_handle and life.row(res)["agent_session_id"] == session.id
    # nobody was told the worker stopped, and its Task is not blocked or failed
    assert life.escalations() == [] and d.failure_count == 0
    # its unread mail waits where it runs now
    (m,) = [m for m in life.env.messages(d.assignee_handle) if m["id"] == mail.id]
    assert not m["read"]
    # the old agent is no longer the worker; the new one can report
    assert not account_move.can_move(life.orch, old_agent)
    await done(life.env, d)
    assert life.d(res).status == "completed"


async def test_what_is_not_a_reopenable_worker_is_left_alone(life):
    assert not account_move.can_move(life.orch, "as_nobody")
    assert await account_move.move(life.orch, "as_nobody") is None
    res = await working(life)
    agent = life.row(res)["agent_session_id"]
    await done(life.env, life.d(res))  # its Dispatch is closed: nothing to move
    assert not account_move.can_move(life.orch, agent)
    before = len(life.env.agents.launched)
    assert await account_move.move(life.orch, agent) is None
    assert len(life.env.agents.launched) == before


async def test_a_hook_reporting_worker_moves_by_the_catalog_resume_words(life):
    """A Codex terminal worker (the hooked backend): once its hooks named the conversation, the
    catalog's resume words reopen it, so an account switch moves it like a Claude worker."""
    res = await working(life, agent="codex", mode="terminal")
    agent = life.row(res)["agent_session_id"]
    ref = life.orch.ref_for_dispatch(res.dispatch.id)
    backend = life.orch.backends.of(ref)
    assert backend.name == "hooked-terminal"
    assert backend.resume_of(ref) == f"conv-{agent}" and account_move.can_move(life.orch, agent)
    session = await account_move.move(life.orch, agent)
    await life.orch.idle()
    kw = life.env.agents.launched[-1]
    assert session is not None and kw["agent"] == "codex" and kw["resume"] == f"conv-{agent}"
    assert life.row(res)["agent_session_id"] == session.id and life.escalations() == []
    # before any hook has named the conversation there is nothing to resume: it stays
    other = await working(life, agent="codex", mode="terminal")
    other_agent = life.row(other)["agent_session_id"]
    with life.env.d.store.tx() as c:
        c.execute("UPDATE agent_sessions SET provider_session_id=NULL WHERE id=?", (other_agent,))
    assert not account_move.can_move(life.orch, other_agent)
    assert await account_move.move(life.orch, other_agent) is None
