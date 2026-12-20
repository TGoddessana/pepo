"""Faults the race and parity reviews proved in a worker's life, each by the number it had there."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from pepo.client import AsyncClient
from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import RpcError
from pepo.daemon.testing import running_daemon

from .test_e2e import fast_fake, rows, setup_project, wait_for  # noqa: F401
from .test_v28_b_restart import restart, working
from .v28_b import done, start

NEVER = "Worker stopped without reporting"
BYPASS = [
    "WARNING: Claude Code running in Bypass Permissions mode",
    "❯ 1. No, exit",
    "  2. Yes, I accept",
    "Enter to confirm · Esc to exit",
]
CODEX_ASKS = [
    "Would you like to run the following command?",
    "  $ rm x",
    "",
    "› 1. Yes, proceed (y)",
]
CODEX_ASKS += ["  Press enter to confirm or esc to cancel"]


async def a_task(env, spec: str = "do it"):
    run = await env.call("orchestration.run-create", {"objective": "x"}, caller=env.coord_handle)
    return await env.call(
        "orchestration.task-create", {"spec": spec, "run_id": run.id}, caller=env.coord_handle
    )


async def inject(env, task, terminal_id: str):
    return await env.call(
        "orchestration.dispatch",
        {"task_id": task.id, "to": f"terminal:{terminal_id}", "inject": True},
        caller=env.coord_handle,
    )


# ---------------------------------------------------------------- race review


async def test_6_an_unsupervised_brief_read_inside_a_running_turn(life):
    env = life.env
    task = await a_task(env)
    a = env.agents.add(worktree_id="wt_a")
    env.agents.set_state(a.id, "working")
    await env.orch.idle()
    await asyncio.sleep(0.01)
    r = await inject(env, task, a.terminal_id)
    env.agents.set_state(a.id, "done", transition="turn-finished")  # that turn read the paste
    await env.orch.idle()
    assert life.escalations() == []  # or the paste is queued behind it, and its turn comes next
    await asyncio.sleep(0.06)
    await env.orch.idle()
    assert life.escalations() == [NEVER] and r.dispatch.supervised is False


async def test_9_a_plain_terminal_that_closes_ends_its_dispatch(env):
    task, listeners = await a_task(env), []
    env.pty.add_exit_listener = listeners.append
    with env.d.store.tx() as c:
        c.execute(
            "INSERT INTO terminals(id, worktree_id, kind, title, cwd, argv, created_at)"
            " VALUES ('t_plain','wt_a','shell','x','/','[]',?)",
            (now_ms(),),
        )
    r = await env.call(
        "orchestration.dispatch",
        {"task_id": task.id, "to": "terminal:t_plain"},
        caller=env.coord_handle,
    )
    env.orch._pty_hooked = False
    await env.orch.deliver("owner")
    with env.d.store.tx() as c:
        c.execute("UPDATE terminals SET status='exited', exit_code=0 WHERE id='t_plain'")
    for exited in listeners:
        exited("t_plain", 0)
    await env.orch.idle()
    d = env.orch.get_dispatch(r.dispatch.id)
    assert (d.status, d.termination_reason) == ("failed", "exited")
    subjects = [m["subject"] for m in env.messages(env.coord_handle)]
    assert subjects == ["Worker exited without reporting"]


async def test_10_an_abandon_while_it_opens_leaves_no_agent(life):
    env = life.env
    go = life.gate("launch")
    begun = asyncio.create_task(
        env.d.invoke(
            "orchestration.worker-start",
            {"spec": "x", "agent": "fake", "worktree_id": "wt_a"},
            caller=env.coord_handle,
        )
    )
    await life.reached["launch"].wait()
    did = life.all()[-1].id
    await life.act("abandon", did, caller=env.coord_handle)
    go.set()
    assert (await begun).state == "failed"
    await env.orch.idle()
    live = [
        r[0]
        for r in env.d.store.conn.execute("SELECT id FROM agent_sessions WHERE ended_at IS NULL")
    ]
    assert live == [env.coord.id] and life.d(did).worker_state == "abandoned"


async def test_8_an_agent_that_never_reaches_its_prompt_is_told_once(env):
    env.orch.start_deadline_s = 0.03
    res = await start(env)  # conftest's agent never sends a hook
    did, tid = res.dispatch.id, res.dispatch.terminal_id
    env.pty.screens[tid] = ["Welcome to something new", "Pick a theme"]
    await asyncio.sleep(0.06)
    await env.orch.idle()
    (m,) = env.messages(env.coord_handle)
    assert m["subject"] == "Worker never became ready" and "Pick a theme" in m["body"]
    assert m["payload"]["stopReason"] == "never-ready"
    d = env.orch.get_dispatch(did)
    assert (d.worker_state, d.status) == ("start_unknown", "dispatched")
    await env.orch.shutdown()
    await env.d.setup_modules("orchestration")  # a new daemon does not say it again
    orch = env.orch = env.d.service("orchestration")
    orch.start_deadline_s = 0.0
    orch._watch_start(did, res.agent_session_id)
    await asyncio.sleep(0.01)
    await orch.idle()
    assert len(env.messages(env.coord_handle)) == 1
    env.agents.set_state(res.agent_session_id, "done")  # its SessionStart, late
    await orch.idle()
    assert orch.get_dispatch(did).worker_state == "ready"


async def test_8_a_start_seen_in_time_is_no_news(env):
    env.orch.start_deadline_s = 0.03
    res = await start(env)
    env.agents.set_state(res.agent_session_id, "working")
    await asyncio.sleep(0.06)
    await env.orch.idle()
    assert env.messages(env.coord_handle) == []


async def test_12_a_stop_between_the_paste_and_the_enter(life):
    res = await working(life)
    await life.report(res)
    life.orch.backends.terminal.paste_enter_delay_s = 0.3
    life.env.pty.sent.clear()
    sending = asyncio.create_task(life.send(res, "second"))
    while not life.env.pty.sent:
        await asyncio.sleep(0.005)
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)
    await restart(life)
    d = life.all()[-1]
    assert (d.status, d.worker_state, d.failure_count) == ("dispatched", "start_unknown", 0)
    assert life.escalations() == ["Worker's brief may not have been submitted"]
    await life.rests(d, None)
    assert life.d(d).worker_state == "start_unknown"  # at rest proves nothing
    await life.works(d)  # the Enter was in after all, or someone pressed it
    assert life.d(d).worker_state == "ready" and "brief_unconfirmed" not in life.options(d)
    await done(life.env, life.d(d))
    assert life.d(d).status == "completed"
    await restart(life)
    assert len(life.escalations()) == 1


async def test_12_a_brief_claude_already_took_is_no_doubt(life):
    res = await working(life)
    await life.report(res)
    life.orch.backends.terminal.paste_enter_delay_s = 0.3
    life.env.pty.sent.clear()
    sending = asyncio.create_task(life.send(res, "second"))
    while not life.env.pty.sent:
        await asyncio.sleep(0.005)
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)
    d = life.all()[-1]
    with life.env.d.store.tx() as c:
        c.execute(
            "INSERT INTO hook_events(agent_session_id, source, event_name, payload, at)"
            " VALUES (?,'claude','UserPromptSubmit',?,1)",
            (d.agent_session_id, json.dumps({"prompt": f"Your dispatch ID is: {d.id}\n"})),
        )
    await restart(life)
    assert life.d(d).worker_state == "ready" and life.escalations() == []


@pytest.fixture
async def chat(tmp_path, fast_fake):  # noqa: F811
    """A real daemon and ChatService over the fake Claude transport."""
    async with running_daemon(tmp_path) as (daemon, sock):
        client = await AsyncClient(socket_path=sock, client="test").connect()
        wt = await setup_project(client, tmp_path)

        async def begin(spec: str) -> tuple[str, str]:
            res = await client.call(
                "orchestration.worker-start",
                {"spec": spec, "agent": "fake", "mode": "chat", "worktree_id": wt["id"]},
            )
            d = res["dispatch"]
            sql = "SELECT 1 FROM chat_sessions WHERE id=? AND provider_session_id IS NOT NULL"
            await wait_for(lambda: rows(daemon, sql, d["chat_session_id"]), what="its session")
            return d["id"], d["chat_session_id"]

        yield SimpleNamespace(
            daemon=daemon,
            client=client,
            begin=begin,
            orch=daemon.service("orchestration"),
            chat=daemon.service("chat"),
        )
        await client.close()


def escalated(daemon) -> list[str]:
    return [
        r["subject"]
        for r in rows(daemon, "SELECT subject FROM messages WHERE type='escalation' ORDER BY seq")
    ]


async def test_4_mail_under_a_stop_starts_nothing(chat):
    did, cid = await chat.begin("!sleep 30")
    client = chat.chat._rt[cid].client
    interrupt = client.interrupt

    async def slow():
        await asyncio.sleep(0.3)  # the real CLI takes 0.1 s to seconds
        await interrupt()

    client.interrupt = slow
    stop = asyncio.create_task(chat.client.call("orchestration.worker-stop", {"dispatch_id": did}))
    await wait_for(lambda: chat.orch.get_dispatch(did).worker_state == "stopping", step=0.01)
    late = await chat.orch.send(frm="owner", to=f"dispatch:{did}", subject="LATE")
    assert (await stop)["state"] == "stopped"
    await chat.orch.deliver(f"chat:{cid}")  # any later wake
    await asyncio.sleep(0.2)
    turns = rows(
        chat.daemon, "SELECT 1 FROM chat_events WHERE chat_id=? AND kind='turn_started'", cid
    )
    assert len(turns) == 1 and chat.orch.get_message(late.id).delivered_at is None
    assert rows(chat.daemon, "SELECT ended_at FROM agent_sessions WHERE chat_session_id=?", cid)[0][
        "ended_at"
    ]
    assert escalated(chat.daemon) == ["Mail did not reach the ended worker"]


async def test_7_a_turn_with_mail_behind_it_is_no_rest(chat):
    did, cid = await chat.begin("!sleep 0.5")
    await chat.orch.send(frm="owner", to=f"dispatch:{did}", subject="next", body="!sleep 1.5")

    def turns(kind: str) -> int:
        sql = "SELECT 1 FROM chat_events WHERE chat_id=? AND kind=?"
        return len(rows(chat.daemon, sql, cid, kind))

    await wait_for(lambda: turns("turn_started") == 2, what="the mail's turn")
    await asyncio.sleep(0.3)
    assert escalated(chat.daemon) == []
    await wait_for(lambda: turns("turn_finished") == 2, what="its end")
    await wait_for(lambda: escalated(chat.daemon), what="the stop")
    await asyncio.sleep(0.2)
    assert escalated(chat.daemon) == [NEVER]  # once, though two paths tell of it


# ---------------------------------------------------------------- never an Enter into a dialog


async def test_nothing_is_typed_at_a_dialog(life):
    env = life.env
    task = await a_task(env)
    a = env.agents.add(worktree_id="wt_a")
    with pytest.raises(RpcError, match="has not reached its prompt yet"):
        await inject(env, task, a.terminal_id)  # no hook yet: trust, the full-access warning, ...
    for state in ("waiting", "done"):
        env.agents.set_state(a.id, state)
        env.pty.screens[a.terminal_id] = BYPASS if state == "done" else []
        with pytest.raises(RpcError, match="waiting on a prompt"):
            await inject(env, task, a.terminal_id)
        with pytest.raises(RpcError, match="waiting on a prompt"):
            await start(env, agent=None, terminal_id=a.terminal_id, task_id=task.id)
    assert env.pty.sent == [] and life.all() == []


async def test_codexs_prompt_is_read_from_its_screen(life):
    env = life.env
    task = await a_task(env)
    a = env.agents.add(worktree_id="wt_a")
    with env.d.store.tx() as c:
        c.execute("UPDATE agent_sessions SET agent='aider' WHERE id=?", (a.id,))
    env.pty.screens[a.terminal_id] = CODEX_ASKS
    for params in ({"terminal_id": a.terminal_id}, {"to": f"terminal:{a.terminal_id}"}):
        with pytest.raises(RpcError, match="waiting on a prompt"):
            if "to" in params:
                await inject(env, task, a.terminal_id)
            else:
                await start(env, agent=None, task_id=task.id, **params)
    assert env.pty.sent == []
    env.pty.screens[a.terminal_id] = ["› Explain this codebase", "", "  gpt-5 · ~/repo"]
    r = await start(env, agent=None, terminal_id=a.terminal_id, task_id=task.id)
    assert (
        env.pty.typed(a.terminal_id).endswith("\x1b[201~\r") and r.dispatch.status == "dispatched"
    )


async def test_a_dialog_that_opens_after_the_paste_gets_no_enter(life):
    env = life.env
    backend = life.orch.backends.terminal
    backend.dialog_wait_s, backend.paste_enter_delay_s = 0.15, 0.01
    res = await start(env, worktree_id="wt_a")
    await life.report(res)
    tid = res.dispatch.terminal_id

    async def brief_into(after) -> object:
        env.pty.sent.clear()
        sending = asyncio.create_task(life.send(res, "more"))
        while not env.pty.sent:
            await asyncio.sleep(0)
        env.pty.screens[tid] = BYPASS
        await asyncio.sleep(0.05)
        assert [d for _, d in env.pty.sent if d == b"\r"] == []
        env.pty.screens[tid] = after
        return (await asyncio.gather(sending, return_exceptions=True))[0]

    err = await brief_into(BYPASS)  # it stays: the start fails and says why
    assert isinstance(err, RpcError) and "pepo pressed no key" in err.message
    assert b"\r" not in [d for _, d in env.pty.sent]
    await env.orch.idle()
    assert life.all()[-1].status == "failed" and "waiting on a prompt" in life.all()[-1].last_error
    assert life.escalations() == ["Worker couldn't start"]
    env.pty.screens[tid] = []
    rule = "─" * 40
    ok = await brief_into([rule, "❯ ", rule])  # answered: the dialog swallowed the paste
    await env.orch.idle()
    assert ok.delivery == "follow_up"
    typed = [d for _, d in env.pty.sent]
    assert len(typed) == 3 and typed[0] == typed[1] and typed[2] == b"\r"


# ---------------------------------------------------------------- orca parity review


async def test_p1_its_own_question_dialog_is_told_once(life):
    res = await working(life)
    life.env.agents.set_state(res.agent_session_id, "waiting", transition="needs-input")
    life.env.agents.set_state(res.agent_session_id, "waiting")
    await life.orch.idle()
    assert life.escalations() == ["Worker is waiting on a prompt"]
    assert "A message does not answer it" in life.env.messages(life.env.coord_handle)[-1]["body"]
    with life.env.d.store.tx() as c:  # a permission has its own mail (approvals)
        c.execute("UPDATE agent_sessions SET list_status='permission', state_at=state_at+9")
    agent = life.env.agents.get(res.agent_session_id).model_dump(mode="json")
    await life.orch._worker_status(res.dispatch.id, agent, "needs-input")
    assert len(life.escalations()) == 1


async def test_p1_a_chat_workers_question_card(chat):
    await chat.begin("!ask Which one?|a|b")
    await wait_for(lambda: escalated(chat.daemon), what="its prompt")
    await asyncio.sleep(0.2)
    assert escalated(chat.daemon) == ["Worker is waiting on a prompt"]


async def test_p2_a_helper_joins_the_workers_run(life):
    res = await working(life)
    w = res.dispatch.assignee_handle
    h = await start(life.env, caller=w, worktree_id="wt_a")
    assert h.dispatch.run_id == res.dispatch.run_id and not h.run_created
    assert life.orch.get_run(h.dispatch.run_id).coordinator_handle == life.env.coord_handle
    assert h.dispatch.creator_handle == w


async def test_p3_only_the_runs_coordinator_starts_its_tasks(life):
    env = life.env
    res = await working(life)
    worker = res.dispatch.assignee_handle
    task = await a_task(env)
    other = env.agents.add(worktree_id="wt_a")
    with pytest.raises(RpcError, match="not bound to Run"):
        await start(env, caller=f"terminal:{other.terminal_id}", task_id=task.id)
    with pytest.raises(RpcError, match="was not last run by a helper"):
        await start(env, caller=worker, task_id=task.id)
    helper = await start(env, caller=worker, worktree_id="wt_a")
    life.end(helper.agent_session_id)
    await life.orch.idle()
    again = {"task_id": helper.dispatch.task_id, "retry_of": helper.dispatch.id}
    assert (await start(env, caller=worker, **again)).dispatch.status == "dispatched"
    owner = await start(env, caller="owner", task_id=task.id, worktree_id="wt_a")
    assert owner.dispatch.status == "dispatched"


async def test_p5_later_idle_turns_wait_until_its_coordinator_writes(life):
    res = await working(life)
    await life.rests(res)
    body = life.env.messages(life.env.coord_handle)[-1]["body"]
    assert life.escalations() == [NEVER] and "not reported until you write to it" in body
    for _ in range(2):
        await life.works(res)
        await life.rests(res)
    assert life.escalations() == [NEVER]
    await life.send(res, "go on")
    await life.works(res)
    await life.rests(res)
    assert life.escalations() == [NEVER, NEVER]
    await life.works(res)
    await life.rests(res, "errored")  # an error is news each time
    assert life.escalations()[-1] == "Worker stopped on an error without reporting"


async def test_p7_workers_nest_four_deep(life):
    caller, line = None, []
    for _ in range(4):
        line.append(await start(life.env, caller=caller, worktree_id="wt_a"))
        caller = line[-1].dispatch.assignee_handle
    told = ["=== SUB-DISPATCH ===" in kw["prompt"] for kw in life.env.agents.launched]
    assert told == [True, True, True, False]
    n = len(life.all())
    with pytest.raises(RpcError, match="nest at most 4 levels deep") as e:
        await start(life.env, caller=caller, worktree_id="wt_a")
    assert e.value.data["code"] == "nested_worker_depth_exceeded" and len(life.all()) == n
    with life.env.d.store.tx() as c:  # rows from before the depth was saved
        c.execute("UPDATE worker_dispatches SET start_options=json_remove(start_options,'$.depth')")
    assert [life.orch._depth(life.row(r)) for r in line] == [1, 2, 3, 4]


async def test_p11_stop_leaves_a_finished_worker_to_release(life):
    res = await start(life.env)  # its own new worktree: kept open
    await life.report(res)
    out = await life.act("stop", res, client="tui")
    assert (out.state, out.process_action) == ("succeeded", "none")
    assert out.next.endswith(f"worker-release --dispatch {res.dispatch.id}")
    assert life.env.agents.stopped == []
    assert (await life.act("release", res)).state == "released"
    assert (await life.act("stop", res)).next is None
