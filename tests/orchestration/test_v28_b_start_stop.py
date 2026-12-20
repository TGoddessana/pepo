"""worker-start's options and worker-stop."""

from __future__ import annotations

import asyncio
import shutil

import pytest

from pepo.contracts.rpc import ErrorCode, RpcError

from .v28_b import done, start, task_of


async def refused(life, match, *, caller=None, **params):
    before = (
        len(life.all()),
        life.env.d.store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],
        life.env.d.store.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
        len(life.env.ws.created),
    )
    with pytest.raises(RpcError, match=match) as e:
        await life.env.call(
            "orchestration.worker-start", params, caller=caller or life.env.coord_handle
        )
    after = (
        len(life.all()),
        life.env.d.store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],
        life.env.d.store.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
        len(life.env.ws.created),
    )
    assert after == before
    return e.value


async def test_what_is_refused_before_anything_exists(life):
    tid = life.env.coord.terminal_id
    await refused(life, "mutually exclusive", task_id="t", spec="x")
    await refused(life, "--retry-of needs --task", spec="x", retry_of="dsp_1")
    await refused(life, "--effort requires --model", spec="x", effort="high")
    await refused(life, "cannot be applied when reusing", spec="x", terminal_id=tid, model="opus")
    await refused(life, "already running there", spec="x", terminal_id=tid, agent="fake")
    for flag, value in (
        ("worktree_name", "n"),
        ("project_id", "prj_1"),
        ("base_branch", "main"),
        ("display_name", "N"),
        ("comment", "c"),
        ("setup", "skip"),
    ):
        await refused(
            life, "apply only to a new worktree", spec="x", worktree_id="wt_a", **{flag: value}
        )
    await refused(life, "unknown agent", spec="x", agent="nope")
    await refused(life, "no structured session", spec="x", agent="aider", mode="chat")
    await refused(life, "own terminal", spec="x", terminal_id=tid)
    await refused(life, "No terminal matches", spec="x", terminal_id="term_none")
    run = await life.env.call("orchestration.run-create", {"objective": "o"}, caller="owner")
    e = await refused(life, "needs the coordinator bound", spec="x", run_id=run.id)
    assert e.code == ErrorCode.REFUSED
    dep = await life.env.call(
        "orchestration.task-create", {"run_id": run.id, "spec": "first"}, caller="owner"
    )
    await refused(life, "waits on", spec="x", run_id=run.id, deps=[dep.id], caller="owner")


async def test_creation_options_reach_the_worktree_and_are_saved(life):
    res = await start(
        life.env,
        worktree_name="wk-login",
        display_name="Login form",
        base_branch="develop",
        comment="from scout",
        setup="skip",
        model="opus",
        effort="high",
        keep_open=True,
    )
    made = life.env.ws.created[0]
    assert (made["name"], made["branch"], made["base"]) == ("Login form", "wk-login", "develop")
    assert (made["comment"], made["run_setup"]) == ("from scout", False)
    kw = life.env.agents.launched[0]
    assert (kw["model"], kw["effort"]) == ("opus", "high")
    opts = life.options(res)
    assert (opts["agent"], opts["mode"], opts["model"], opts["effort"], opts["worktree"]) == (
        "fake",
        "terminal",
        "opus",
        "high",
        "new",
    )
    assert res.run_created and res.dispatch.keep_open and opts["kept_by"] == "coordinator"
    assert res.next == "pepo wakes you when workers report; end your turn when you're done."
    again = await start(life.env)
    assert not again.run_created


async def test_the_permission_is_read_once_and_kept(life, monkeypatch):
    asked = []

    def permission(caller, agent, mode):
        asked.append((caller, agent, mode))
        return {"permission_mode": "bypassPermissions"}

    monkeypatch.setattr(life.orch, "launch_permission", permission)
    res = await start(life.env, worktree_id="wt_a")
    assert asked == [(life.env.coord_handle, "fake", "terminal")]
    assert res.permission_mode == "bypassPermissions"
    assert life.env.agents.launched[0]["permission_mode"] == "bypassPermissions"
    await life.report(res)
    await life.act("release", res)
    out = await life.send(res, "more")
    assert life.env.agents.launched[-1]["permission_mode"] == "bypassPermissions"
    assert out.permission_mode == "bypassPermissions" and len(asked) == 1


async def test_a_retry_goes_where_and_as_the_failed_attempt_did(life):
    res = await start(life.env, model="opus", effort="high")
    life.end(res.agent_session_id)
    await life.orch.idle()
    retry = {"task_id": res.dispatch.task_id, "retry_of": res.dispatch.id, "agent": None}
    two = await start(life.env, **retry)
    assert two.worktree_id == res.worktree_id and len(life.env.ws.created) == 1
    kw = life.env.agents.launched[-1]
    assert (kw["agent"], kw["model"], kw["effort"]) == ("fake", "opus", "high")
    assert two.dispatch.failure_count == 1 and two.dispatch.retry_of == res.dispatch.id
    # a reported failure leaves its agent open: the retry takes its place, and its own choice of
    # model drops the old effort with it
    await life.report(two, "failed")
    retry["retry_of"] = two.dispatch.id
    three = await start(life.env, **retry, model="sonnet")
    await life.orch.idle()
    assert life.env.agents.launched[-1]["model"] == "sonnet"
    assert "effort" not in life.env.agents.launched[-1]
    assert life.env.agents.stopped == [two.agent_session_id]
    life.end(three.agent_session_id)
    await life.orch.idle()
    retry["retry_of"] = three.dispatch.id
    three = await start(life.env, **retry, new_worktree=True)  # asked for another place
    assert three.worktree_id != res.worktree_id
    assert three.dispatch.status == "dispatched"
    await life.act("stop", three)
    await refused(life, "cannot combine", spec="x", worktree_id="wt_a", new_worktree=True)
    # its workspace is gone: nothing starts
    shutil.rmtree(life.env.ws.get_worktree(three.worktree_id).path)
    retry["retry_of"] = three.dispatch.id
    n = len(life.all())
    with pytest.raises(RpcError, match="no longer exists; pass --worktree"):
        await start(life.env, **retry)
    assert len(life.all()) == n


async def test_two_starts_of_one_task_make_one_worker(life):
    run = await life.env.call(
        "orchestration.run-create", {"objective": "o"}, caller=life.env.coord_handle
    )
    task = await life.env.call(
        "orchestration.task-create", {"run_id": run.id, "spec": "x"}, caller=life.env.coord_handle
    )
    both = await asyncio.gather(
        *(
            life.env.d.invoke(
                "orchestration.worker-start",
                {"task_id": task.id, "agent": "fake"},
                caller=life.env.coord_handle,
            )
            for _ in range(2)
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(r, RpcError) for r in both) == 1
    assert len(life.all()) == 1 and len(life.env.ws.created) == 1


async def test_a_failed_start_is_told(life, monkeypatch):
    async def no_room(**kw):
        raise RpcError(ErrorCode.CONFLICT, "branch exists")

    monkeypatch.setattr(life.env.ws, "create_worktree", no_room)
    with pytest.raises(RpcError, match="branch exists"):
        await start(life.env)
    (d,) = life.all()
    assert (d.status, d.failure_count, d.termination_reason) == ("failed", 1, "start_failed")
    (m,) = life.env.messages(life.env.coord_handle)
    assert m["subject"] == "Worker couldn't start" and "branch exists" in m["body"]
    assert f"worker-start --task {d.task_id} --retry-of {d.id}" in m["body"]


async def test_borrowing_an_open_agent(life):
    res = await start(life.env, worktree_id="wt_a")
    tid = res.dispatch.terminal_id
    other = {"spec": "next", "terminal_id": tid}
    await refused(life, "already has an active dispatch", **other)
    await life.works(res)
    await done(life.env, res)
    await refused(life, "is working; start on it once it rests", **other)
    await life.rests(res)
    assert life.d(res).auto_close_at
    b = await start(life.env, agent=None, **other)
    assert life.d(res).auto_close_at is None and len(life.env.agents.launched) == 1
    d = b.dispatch
    assert (d.terminal_id, d.owns_terminal, d.worker_state) == (tid, False, "ready")
    assert "=== TASK ===\rnext" in life.typed(b) and b.agent_session_id == res.agent_session_id
    # a stop fences it and closes nothing: the terminal is not pepo's
    out = await life.act("stop", b, caller=life.env.coord_handle)
    assert out.state == "stop_unknown" and "borrowed" in out.warnings[0]
    assert life.env.agents.stopped == []
    life.end(b.agent_session_id)
    await life.orch.idle()
    assert life.d(b).worker_state == "stopped" and life.escalations() == []
    worker = await start(life.env, worktree_id="wt_a")
    await refused(life, "omit --terminal", caller=worker.dispatch.assignee_handle, **other)


async def test_the_question_it_answers(life):
    asker = await start(life.env, worktree_id="wt_a")
    q = await life.env.call(
        "orchestration.ask",
        {"question": "Stripe or Toss?", "timeout_s": 0},
        caller=asker.dispatch.assignee_handle,
    )
    assert q is not None
    (mid,) = [m["id"] for m in life.env.messages() if m["type"] == "question"]
    res = await start(life.env, for_message=mid)
    assert life.options(res)["for_message"] == mid and res.warnings == []
    res = await start(life.env, for_message="msg_none")
    assert res.warnings == ["Question not linked: msg_none is not a question this pepo holds."]
    assert "for_message" not in life.options(res) and res.dispatch.status == "dispatched"
    res = await start(life.env, for_message=mid, caller="owner", project_id="prj_1")
    assert "was not sent to you" in res.warnings[0]


async def test_timeout_says_when_the_agent_was_not_seen(env):
    res = await start(env, timeout_ms=30)  # conftest's agent never sends a hook
    assert res.state == "start_unknown" and res.agent_session_id
    assert "has not seen its agent start" in res.warnings[0]
    assert env.orch.get_dispatch(res.dispatch.id).worker_state == "start_unknown"
    env.agents.set_state(res.agent_session_id, "working")
    await env.orch.idle()
    assert env.orch.get_dispatch(res.dispatch.id).worker_state == "ready"


# ---------------------------------------------------------------- worker-stop


async def test_stop_also_stops_its_workers_and_theirs(life):
    env = life.env
    top = await start(env, worktree_id="wt_a")
    h1 = await start(env, caller=top.dispatch.assignee_handle, worktree_id="wt_a")
    h2 = await start(env, caller=h1.dispatch.assignee_handle, worktree_id="wt_a")
    kept = await start(env, caller=top.dispatch.assignee_handle, worktree_id="wt_a")
    under = await start(env, caller=kept.dispatch.assignee_handle, worktree_id="wt_a")
    finished = await start(env, caller=top.dispatch.assignee_handle, worktree_id="wt_a")
    await life.report(finished)
    other = await start(env, worktree_id="wt_a")
    await life.act("keep-open", kept, client="tui")
    closed = []
    life.orch.close_approvals = lambda did, by="worker-ended": closed.append(did)
    out = await life.act("stop", top, caller=env.coord_handle)
    assert (out.state, out.process_action) == ("stopped", "closed_agent_terminal")
    assert out.helpers == [h1.dispatch.id, h2.dispatch.id]
    assert out.kept_helpers == [kept.dispatch.id, under.dispatch.id]
    for r in (top, h1, h2):
        d = life.d(r)
        assert (d.worker_state, d.status, d.failure_count) == ("stopped", "failed", 0)
        assert task_of(env, r).status == "blocked" and d.id in closed
    for r in (kept, under, other):
        assert life.d(r).status == "dispatched"
    assert env.agents.get(finished.agent_session_id).ended_at is None  # closes on its own clock
    assert [s for s in life.escalations() if "without reporting" in s] == []


async def test_stop_tells_of_mail_it_never_read(life):
    res = await start(life.env, worktree_id="wt_a")
    await life.works(res)
    await life.send(res, "use email login")
    await life.act("stop", res, caller=life.env.coord_handle)
    (m,) = [m for m in life.env.messages() if m["type"] == "escalation"]
    assert m["subject"] == "Mail did not reach the ended worker"
    assert '1 queued message (latest: "use email login")' in m["body"]


async def test_an_unproven_stop_stays_open_until_its_agent_ends(life, monkeypatch):
    res = await start(life.env, worktree_id="wt_a")

    async def stuck(sid):
        raise RpcError(ErrorCode.UNAVAILABLE, "the agent did not exit")

    monkeypatch.setattr(life.env.agents, "stop", stuck)
    out = await life.act("stop", res)
    assert out.state == "stop_unknown" and out.warnings == ["the agent did not exit"]
    assert "worker-abandon" in out.next and life.d(res).status == "dispatched"
    life.end(res.agent_session_id)
    await life.orch.idle()
    assert (life.d(res).worker_state, life.d(res).status) == ("stopped", "failed")
    assert life.escalations() == []


async def test_stop_of_a_chat_worker(life):
    res = await start(life.env, worktree_id="wt_a", mode="chat")
    await life.works(res)
    out = await life.act("stop", res)
    assert (out.state, out.process_action) == ("stopped", "interrupted_chat")
    assert life.env.agents.stopped == [res.agent_session_id]
    assert life.env.chat.released == [life.d(res).chat_session_id]
    back = await life.send(res, "go on after all")  # a stopped worker can be given more work
    assert back.delivery == "reopened"


async def test_stop_before_its_agent_opens(life, monkeypatch):
    make = life.env.ws.create_worktree

    async def slow(**kw):
        await life.pass_gate("worktree")
        return await make(**kw)

    monkeypatch.setattr(life.env.ws, "create_worktree", slow)
    go = life.gate("worktree")
    one = asyncio.create_task(
        life.env.d.invoke(
            "orchestration.worker-start",
            {"spec": "x", "agent": "fake"},
            caller=life.env.coord_handle,
        )
    )
    await life.reached["worktree"].wait()
    (d,) = life.all()
    stop = asyncio.create_task(life.orch.worker_stop("owner", d.id))
    await asyncio.sleep(0.01)
    go.set()
    with pytest.raises(RpcError, match="was stopped before its agent started"):
        await one
    assert (await stop).state == "stopped"
    await life.orch.idle()
    assert life.env.agents.launched == [] and life.escalations() == []
    assert (life.d(d).termination_reason, life.d(d).failure_count) == ("stopped", 0)


async def test_a_helper_started_under_a_stop_is_stopped_too(life):
    top = await start(life.env, worktree_id="wt_a")
    go = life.gate("launch")
    helper = asyncio.create_task(
        life.env.d.invoke(
            "orchestration.worker-start",
            {"spec": "x", "agent": "fake", "worktree_id": "wt_a"},
            caller=top.dispatch.assignee_handle,
        )
    )
    await life.reached["launch"].wait()
    stop = asyncio.create_task(life.orch.worker_stop("owner", top.dispatch.id))
    await asyncio.sleep(0.01)
    go.set()
    life.gates.clear()
    await helper
    await stop
    await life.orch.idle()
    assert [d.worker_state for d in life.all()] == ["stopped", "stopped"]


async def test_a_bots_codex_worker_falls_back_to_a_terminal(life):
    with life.env.d.store.tx() as c:
        c.execute(
            "INSERT INTO chat_sessions(id, cwd, permission_mode, created_at, updated_at)"
            " VALUES ('chat_b','/','default',1,1)"
        )
        c.execute(
            "INSERT INTO bot_chats(id, bot_id, chat_session_id, kind, created_at)"
            " VALUES ('bc_1','bot_1','chat_b','home',1)"
        )
    res = await start(life.env, caller="bot-chat:bc_1", agent="aider", project_id="prj_1")
    assert res.dispatch.mode == "terminal" and "no structured session" in res.warnings[0]
    res = await start(life.env, caller="bot-chat:bc_1", mode="terminal", project_id="prj_1")
    assert res.dispatch.mode == "chat" and "started a chat instead" in res.warnings[0]
    asked = life.env.agents.launched[-1]["permission_mode"]
    # the owner retries it: it stays a chat with the permission the bot's chat gave it
    life.end(res.agent_session_id)
    await life.orch.idle()
    again = await start(
        life.env,
        caller="owner",
        agent=None,
        task_id=res.dispatch.task_id,
        retry_of=res.dispatch.id,
    )
    assert again.dispatch.mode == "chat" and not again.dispatch.keep_open
    assert life.env.agents.launched[-1]["permission_mode"] == asked == "default"


async def test_an_agent_that_ends_before_it_is_bound_is_told(life, monkeypatch):
    launch = life.env.agents.launch

    async def dies(**kw):
        a = await launch(**kw)
        life.end(a.id)
        await asyncio.sleep(0.005)  # its exit is heard before the start goes on
        return a

    monkeypatch.setattr(life.env.agents, "launch", dies)
    res = await start(life.env, worktree_id="wt_a")
    assert life.d(res).status == "failed"
    assert life.escalations() == ["Worker exited without reporting"]


async def test_the_answer_to_its_question_is_no_new_work(life):
    res = await start(life.env, worktree_id="wt_a")
    await life.works(res)
    w = res.dispatch.assignee_handle
    await life.env.call("orchestration.ask", {"question": "Which?", "timeout_s": 0}, caller=w)
    (q,) = [m for m in life.env.messages() if m["type"] == "question"]
    await life.env.call(
        "orchestration.reply", {"message_id": q["id"], "body": "A"}, caller=life.env.coord_handle
    )
    await done(life.env, res)
    assert len(life.all()) == 1
