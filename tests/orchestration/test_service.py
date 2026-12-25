"""Orchestration rules on a FakeDaemon with fake pty/agents/workspace/chat/bots services."""

from __future__ import annotations

import asyncio

import pytest

from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import CIRCUIT_BREAKER_FAILURES
from pepo.orchestration import naming, text
from pepo.orchestration.rpc import WorkerListParams, worker_list
from tests.waiting import patience


async def start(env, caller=None, **params):
    params.setdefault("spec", "fix the flaky test")
    params.setdefault("agent", "fake")
    return await env.call("orchestration.worker-start", params, caller=caller or env.coord_handle)


def worker_handle(res) -> str:
    return res.dispatch.assignee_handle


def worker_sid(res) -> str:
    return res.agent_session_id


async def test_worker_start_records_dispatch_and_launches_nested_worker(env):
    res = await start(env)
    d = res.dispatch
    assert d.status == "dispatched" and d.worker_state == "ready"
    assert d.assignee_handle.startswith("terminal:")
    # a new worktree in the caller's project, named after a sea creature
    created = env.ws.created[0]
    assert created["project_id"] == "prj_1"
    assert created["name"].split("-")[0].capitalize() in naming.MARINE_CREATURES or (
        created["name"] in {n.lower() for n in naming.MARINE_CREATURES}
    )
    assert res.worktree_id != "wt_a" and d.worktree_id == res.worktree_id
    assert d.worktree_name == created["name"]  # worker-list and worker-start name the worktree
    launch = env.agents.launched[0]
    assert launch["parent_session_id"] == env.coord.id
    assert launch["mode"] == "terminal" and launch["agent"] == "fake"
    assert launch["extra_env"]["PEPO_DISPATCH_ID"] == d.id
    prompt = launch["prompt"]
    assert f"Your task ID is: {d.task_id}" in prompt and f"--dispatch-id {d.id}" in prompt
    assert "pepo orchestration send --type worker_done" in prompt
    assert prompt.endswith("=== TASK ===\nfix the flaky test")
    # run bound to the coordinator, task dispatched
    run = env.orch.get_run(d.run_id)
    assert run.coordinator_handle == env.coord_handle
    assert env.orch.get_task(d.task_id).status == "dispatched"
    states = [e["dispatch"]["status"] for e in env.d.events_of("orchestration.dispatch")]
    assert states == ["pending", "dispatched"]
    # a second spec-only start reuses the coordinator's newest Run
    res2 = await start(env, spec="second")
    assert res2.dispatch.run_id == d.run_id


async def test_worker_done_settles_and_wakes_idle_terminal_coordinator(env):
    res = await start(env)
    w = worker_handle(res)
    sent = await env.call(
        "orchestration.send",
        {
            "to": "coordinator",
            "type": "worker_done",
            "subject": "fixed",
            "body": "Did it. Found X. Nothing left.",
            "payload": {"outcome": "succeeded"},
        },
        caller=w,
    )
    m = sent.message
    assert m.to_handle == env.coord_handle and m.from_handle == w
    assert m.run_id == res.dispatch.run_id and m.delivered_at
    typed = env.pty.typed(env.coord.terminal_id)
    assert typed == text.format_message_pointer(1, [m.id]) + "\r"
    assert "Run `pepo orchestration check`" in typed
    d = env.orch.get_dispatch(res.dispatch.id)
    assert d.status == "completed" and d.worker_state == "succeeded"
    task = env.orch.get_task(d.task_id)
    assert task.status == "completed" and task.result.startswith("fixed\nDid it.")
    assert env.d.events_of("orchestration.message")[-1]["message"]["id"] == m.id

    # the coordinator reads it: consuming check marks it handled and records the batch
    inbox = await env.call("orchestration.check", {}, caller=env.coord_handle)
    assert [x.id for x in inbox.messages] == [m.id] and inbox.messages[0].read
    # the banner names the worker's worktree, not only its handle
    wt_name = env.ws.created[0]["name"]
    assert inbox.messages[0].from_worktree_name == wt_name
    assert f"({w}) in worktree {wt_name} (worker_done)" in text.format_message_banner(
        inbox.messages[0]
    )
    row = env.d.store.conn.execute("SELECT * FROM deliveries").fetchone()
    assert row["mailbox_handle"] == env.coord_handle and m.id in row["message_ids"]
    again = await env.call("orchestration.check", {}, caller=env.coord_handle)
    assert again.messages == []
    allm = await env.call("orchestration.inbox", {"unread_only": False}, caller=env.coord_handle)
    assert [x.id for x in allm.messages] == [m.id]
    # the worker's turn ends after it reported: no escalation
    env.agents.set_state(worker_sid(res), "done", transition="turn-finished")
    await env.orch.idle()
    assert [x["type"] for x in env.messages()] == ["worker_done"]
    # worker-stop leaves a finished worker as it is; worker-release closes it, the outcome stands
    out = await env.call(
        "orchestration.worker-stop", {"dispatch_id": res.dispatch.id}, caller=env.coord_handle
    )
    assert env.agents.stopped == [] and out.state == "succeeded"
    assert out.next == f"pepo orchestration worker-release --dispatch {res.dispatch.id}"
    await env.call(
        "orchestration.worker-release", {"dispatch_id": res.dispatch.id}, caller=env.coord_handle
    )
    assert env.agents.stopped == [worker_sid(res)]
    d = env.orch.get_dispatch(res.dispatch.id)
    assert d.status == "completed" and d.worker_state == "succeeded"
    env.agents.set_state(worker_sid(res), "done", ended=True)  # its PTY hangs up
    await env.orch.idle()
    assert [x["type"] for x in env.messages()] == ["worker_done"]  # no escalation
    await env.call(
        "orchestration.worker-stop", {"dispatch_id": res.dispatch.id}, caller=env.coord_handle
    )
    assert env.agents.stopped == [worker_sid(res)]  # already ended: nothing to close


async def test_mail_is_held_while_the_terminal_agent_works(env):
    res = await start(env)
    env.agents.set_state(env.coord.id, "working", transition="prompt-submitted")
    await env.orch.idle()
    await env.call(
        "orchestration.send",
        {
            "type": "worker_done",
            "subject": "done",
            "payload": {"outcome": "succeeded"},
            "to": "coordinator",
        },
        caller=worker_handle(res),
    )
    assert env.pty.typed(env.coord.terminal_id) == ""
    assert env.messages(env.coord_handle)[0]["delivered_at"] is None
    peek = await env.call("orchestration.check", {"peek": True}, caller=env.coord_handle)
    assert len(peek.messages) == 1 and not peek.messages[0].read
    env.agents.set_state(env.coord.id, "done", transition="turn-finished")
    await env.orch.idle()
    assert "You have 1 orchestration message" in env.pty.typed(env.coord.terminal_id)
    # a second message right after the pointer waits for the agent's next turn
    await env.call("orchestration.send", {"to": env.coord_handle, "subject": "fyi"})
    assert env.pty.typed(env.coord.terminal_id).count("You have") == 1
    env.agents.set_state(env.coord.id, "working")
    env.agents.set_state(env.coord.id, "done", transition="turn-finished")
    await env.orch.idle()
    assert env.pty.typed(env.coord.terminal_id).count("You have") == 2


async def test_worker_exit_without_report_escalates_and_circuit_breaks(env):
    res = await start(env)
    task_id = res.dispatch.task_id
    for attempt in range(1, CIRCUIT_BREAKER_FAILURES + 1):
        if attempt > 1:
            res = await start(env, spec=None, task_id=task_id, retry_of=res.dispatch.id)
            assert res.dispatch.retry_of and res.dispatch.failure_count == attempt - 1
        env.agents.set_state(worker_sid(res), "done", ended=True)
        await env.orch.idle()
        d = env.orch.get_dispatch(res.dispatch.id)
        assert d.failure_count == attempt and d.worker_state == "failed"
        esc = env.messages(env.coord_handle)[-1]
        assert esc["type"] == "escalation" and esc["priority"] == "high"
        assert esc["subject"] == "Worker exited without reporting"
        assert esc["payload"]["stopReason"] == "exited"
        assert esc["payload"]["dispatch_id"] == d.id
    assert d.status == "circuit_broken"
    assert env.orch.get_task(task_id).status == "failed"
    with pytest.raises(RpcError) as e:
        await start(env, spec=None, task_id=task_id, retry_of=res.dispatch.id)
    assert e.value.code == ErrorCode.REFUSED and "failed 3 times" in e.value.message


async def test_turn_finished_without_report_escalates_once(env):
    res = await start(env)
    env.agents.set_state(worker_sid(res), "working", transition="prompt-submitted")
    env.agents.set_state(worker_sid(res), "done", transition="turn-finished")
    await env.orch.idle()
    esc = [m for m in env.messages() if m["type"] == "escalation"]
    assert [m["subject"] for m in esc] == ["Worker stopped without reporting"]
    assert env.orch.get_dispatch(res.dispatch.id).status == "dispatched"
    env.agents.set_state(worker_sid(res), "done", transition="errored")
    await env.orch.idle()
    esc = [m for m in env.messages() if m["type"] == "escalation"]
    assert esc[-1]["subject"] == "Worker stopped on an error without reporting"


async def test_turn_that_reported_blocked_does_not_escalate_again(env):
    res = await start(env)
    w = worker_handle(res)

    async def turn(*mail_subjects: str) -> list[str]:
        env.agents.set_state(worker_sid(res), "working", transition="prompt-submitted")
        await env.orch.idle()
        for subject in mail_subjects:
            await env.call(
                "orchestration.send",
                {"to": "coordinator", "type": "escalation", "subject": subject},
                caller=w,
            )
        env.agents.set_state(worker_sid(res), "done", transition="turn-finished")
        await env.orch.idle()
        return [m["subject"] for m in env.messages(env.coord_handle)]

    # the preamble's "Blocked" escalation is the report: no automatic one on top
    assert await turn("Blocked: no repo access") == ["Blocked: no repo access"]
    # a later turn that says nothing is a stop again (the earlier report was another turn's)
    assert (await turn())[-1] == "Worker stopped without reporting"


async def test_failed_report_ends_the_task_and_does_not_count(env):
    res = await start(env)
    await env.call(
        "orchestration.send",
        {
            "to": "coordinator",
            "type": "worker_done",
            "subject": "no access",
            "payload": {"outcome": "failed"},
        },
        caller=worker_handle(res),
    )
    d = env.orch.get_dispatch(res.dispatch.id)
    assert d.status == "failed" and d.failure_count == 0
    assert env.orch.get_task(d.task_id).status == "failed"


async def test_worker_done_from_someone_else_is_refused(env):
    res = await start(env)
    with pytest.raises(RpcError) as e:
        await env.call(
            "orchestration.send",
            {
                "to": "coordinator",
                "type": "worker_done",
                "subject": "x",
                "payload": {"outcome": "succeeded", "dispatch_id": res.dispatch.id},
            },
            caller=env.coord_handle,
        )
    assert e.value.code == ErrorCode.INVALID_PARAMS  # the coordinator has no coordinator
    other = env.agents.add(worktree_id="wt_a")
    with pytest.raises(RpcError) as e:
        await env.call(
            "orchestration.send",
            {
                "to": env.coord_handle,
                "type": "worker_done",
                "subject": "x",
                "payload": {"outcome": "succeeded", "dispatch_id": res.dispatch.id},
            },
            caller=f"terminal:{other.terminal_id}",
        )
    assert e.value.code == ErrorCode.REFUSED
    with pytest.raises(RpcError) as e:
        await env.call(
            "orchestration.send",
            {
                "to": env.coord_handle,
                "type": "worker_done",
                "subject": "x",
                "payload": {"outcome": "succeeded", "dispatch_id": "dispatch_missing"},
            },
            caller=f"terminal:{other.terminal_id}",
        )
    assert e.value.code == ErrorCode.NOT_FOUND
    # refused reports are not stored, so no later wake hands them to the coordinator
    assert not [m for m in env.messages() if m["type"] == "worker_done"]
    assert env.orch.get_dispatch(res.dispatch.id).status == "dispatched"


async def test_passive_status_and_dispatch_recipient(env):
    res = await start(env)
    w = worker_handle(res)
    s = await env.call("orchestration.send", {"subject": "halfway", "to": "coordinator"}, caller=w)
    assert s.message.delivered_at is not None  # recorded, wakes no one
    assert env.pty.typed(env.coord.terminal_id) == ""
    # coordinator -> dispatch:<id> reaches the worker's terminal (idle -> pointer typed)
    env.agents.set_state(worker_sid(res), "done")
    await env.orch.idle()
    r = await env.call(
        "orchestration.send",
        {"to": f"dispatch:{res.dispatch.id}", "subject": "also do Y"},
        caller=env.coord_handle,
    )
    assert r.message.to_handle == w
    assert "You have 1 orchestration message" in env.pty.typed(w.split(":", 1)[1])


async def test_chat_coordinator_gets_whole_messages(env):
    with env.d.store.tx() as c:
        c.execute(
            "INSERT INTO chat_sessions(id, cwd, created_at, updated_at) VALUES ('c1',?,1,1)",
            (str(env.ws.get_worktree("wt_a").path),),
        )
    res = await start(env, caller="chat:c1")
    assert env.agents.launched[0]["parent_session_id"] is None
    assert env.ws.created[0]["project_id"] == "prj_1"  # found through the chat's cwd
    await env.call(
        "orchestration.send",
        {
            "to": "coordinator",
            "type": "worker_done",
            "subject": "fixed it",
            "body": "details",
            "payload": {"outcome": "succeeded"},
        },
        caller=worker_handle(res),
    )
    assert len(env.chat.sent) == 1
    chat_id, body, author = env.chat.sent[0]
    assert chat_id == "c1" and author == "pepo"
    assert "Subject: fixed it" in body and "(worker_done)" in body and "details" in body
    # a finished task's report offers its follow-up, not a reply (v2.8)
    assert f"pepo orchestration send --to dispatch:{res.dispatch.id}" in body
    assert "pepo orchestration reply --id" not in body
    assert f"in worktree {env.ws.created[0]['name']} (worker_done)" in body
    # the dock lists workers by chat
    lst = await worker_list(env.d.call("owner"), WorkerListParams(chat_id="c1"))
    assert [x.id for x in lst.dispatches] == [res.dispatch.id]


async def test_failed_chat_wake_keeps_the_rest_held(env, monkeypatch):
    calls: list[str] = []

    async def flaky(chat_id: str, text: str, author: str | None = None, display=None) -> None:
        calls.append(text)
        if len(calls) == 2:
            raise ValueError("chat closed")

    # two held messages for chat:c9, then a wake whose second send fails
    monkeypatch.setattr(env.chat, "send", flaky)
    for subject in ("one", "two"):
        env.orch._insert_message(
            frm="owner",
            to="chat:c9",
            subject=subject,
            body="",
            mtype="status",
            priority="normal",
            run_id=None,
            payload=None,
            thread_id=None,
        )
    sent = await env.call("orchestration.send", {"to": "chat:c9", "subject": "three"})
    assert sent.message.subject == "three"  # the sender sees no error
    held = [m["subject"] for m in env.messages("chat:c9") if m["delivered_at"] is None]
    assert held == ["two", "three"]


async def test_chat_worker_turn_end_escalates(env):
    res = await start(env, mode="chat")
    assert res.dispatch.assignee_handle.startswith("chat:")
    assert env.chat.turn_end, "on_turn_end hooked"
    chat_id = res.dispatch.assignee_handle.split(":", 1)[1]
    await env.chat.turn_end[0](chat_id, "success")
    await env.orch.idle()
    assert env.messages(env.coord_handle)[-1]["subject"] == "Worker stopped without reporting"


async def test_chat_worker_turn_end_and_agent_status_escalate_once(env):
    res = await start(env, mode="chat")
    sid = worker_sid(res)
    chat_id = res.dispatch.assignee_handle.split(":", 1)[1]
    env.agents.set_state(sid, "working")
    await env.orch.idle()
    # the agents service publishes the turn end (chat-mode sync), then on_turn_end fires
    env.agents.set_state(sid, "done", transition="turn-finished")
    await env.chat.turn_end[0](chat_id, "success")
    await env.orch.idle()
    stops = [m for m in env.messages(env.coord_handle) if m["type"] == "escalation"]
    assert len(stops) == 1


async def test_creator_title_model_and_note(env):
    res = await start(env, title="Flaky test", model="sonnet")
    d = res.dispatch
    assert d.creator_handle == env.coord_handle  # Dispatch.creator_handle (contracts 1.6)
    assert env.orch.get_task(d.task_id).title == "Flaky test"
    assert env.agents.launched[-1]["model"] == "sonnet"
    w = worker_handle(res)
    params = {"task_id": d.task_id, "note": "halfway through"}
    task = await env.call("orchestration.task-update", params, caller=w)
    assert task.status == "dispatched"  # a note never moves the Task
    (note,) = [m for m in env.messages(env.coord_handle) if m["subject"] == "halfway through"]
    assert note["delivered_at"] is not None and note["payload"]["progress_note"] is True
    assert env.pty.typed(env.coord.terminal_id) == ""  # passive: wakes no one
    assert not env.orch._reported_this_turn(env.orch._dispatch_row(d.id), worker_sid(res))
    for bad, caller in (
        ({**params, "status": "completed"}, w),  # not with --status
        (params, env.coord_handle),  # workers only
        ({**params, "note": "x" * 501}, w),
    ):
        with pytest.raises(RpcError):
            await env.call("orchestration.task-update", bad, caller=caller)
    run = await env.call("orchestration.run-current", {}, caller=env.coord_handle)
    assert run.run.id == d.run_id


async def test_item_mail_goes_to_the_items_chat(env):
    payload = {"bot_items": [{"uid": "item_1"}], "bot_chat_id": "bc_item"}
    await env.orch.send(frm="pepo:items", to="bot:scout", subject="answered", payload=payload)
    await env.orch.idle()
    assert env.bots.woken[-1]["bot_chat_id"] == "bc_item"
    # the item's chat is gone: its Home Chat takes the mail
    payload["bot_chat_id"] = "bc_gone"
    await env.orch.send(frm="pepo:items", to="bot:scout", subject="again", payload=payload)
    await env.orch.idle()
    assert env.bots.woken[-1]["bot_chat_id"] is None
    assert "Subject: again" in env.bots.woken[-1]["text"]


async def test_mail_to_a_bot_follows_the_request_policy(env):
    with pytest.raises(RpcError) as e:
        await env.call(
            "orchestration.send",
            {"to": "bot:scout", "subject": "x", "type": "worker_done", "payload": {}},
            caller=env.coord_handle,
        )
    assert e.value.code == ErrorCode.REFUSED and e.value.data["code"] == "bot_request_type"
    with pytest.raises(RpcError) as e:
        await env.call(
            "orchestration.send",
            {"to": "bot:scout", "subject": "x", "type": "question"},
            caller="bot-chat:bc_1",
        )
    assert e.value.data["code"] == "bot_self"
    ok = await env.call(
        "orchestration.send",
        {"to": "bot:scout", "subject": "fyi", "type": "status"},
        caller=env.coord_handle,
    )
    assert ok.message.to_handle == "bot:scout"


async def test_bot_chat_coordinator_records_bot_work_and_wakes_bot(env):
    res = await start(env, caller="bot-chat:bc_1", project_id="prj_1")
    bw = env.d.store.conn.execute("SELECT * FROM bot_work").fetchone()
    assert bw["bot_id"] == "bot_1" and bw["bot_chat_id"] == "bc_1"
    assert bw["dispatch_id"] == res.dispatch.id and bw["state"] == "open"
    assert bw["worktree_id"] == res.worktree_id
    await env.call(
        "orchestration.send",
        {
            "to": "coordinator",
            "type": "worker_done",
            "subject": "ok",
            "payload": {"outcome": "succeeded"},
        },
        caller=worker_handle(res),
    )
    assert env.bots.woken[0]["bot_chat_id"] == "bc_1" and "Subject: ok" in env.bots.woken[0]["text"]
    # the screen gets the words, not the banner lines the agent reads (contracts v2.6)
    assert env.bots.woken[0]["display"] == {
        "display_text": "ok",
        "source": {"kind": "mail", "label": "ok"},
    }
    # bot:<name> goes to the Home Chat
    hello = await env.call("orchestration.send", {"to": "bot:scout", "subject": "hello"})
    assert env.bots.woken[-1]["bot_chat_id"] is None
    # the bot's chat answers mail addressed to the bot; another agent may not
    r = await env.call(
        "orchestration.reply",
        {"message_id": hello.message.id, "body": "hi"},
        caller="bot-chat:bc_1",
    )
    assert r.message.to_handle == "owner" and r.message.from_handle == "bot-chat:bc_1"
    with pytest.raises(RpcError) as e:
        await env.call(
            "orchestration.reply",
            {"message_id": hello.message.id, "body": "x"},
            caller=env.coord_handle,
        )
    assert e.value.code == ErrorCode.REFUSED
    # worker-stop closes the bot work
    res2 = await start(env, caller="bot-chat:bc_1", project_id="prj_1")
    await env.call(
        "orchestration.worker-stop", {"dispatch_id": res2.dispatch.id}, caller="bot-chat:bc_1"
    )
    row = env.d.store.conn.execute(
        "SELECT * FROM bot_work WHERE dispatch_id=?", (res2.dispatch.id,)
    ).fetchone()
    assert row["state"] == "closed" and row["close_reason"] == "stopped"


async def test_worker_stop_is_not_a_failure(env):
    res = await start(env)
    with pytest.raises(RpcError) as e:
        await env.call(
            "orchestration.worker-stop", {"dispatch_id": res.dispatch.id}, caller=worker_handle(res)
        )
    assert e.value.code == ErrorCode.REFUSED
    await env.call(
        "orchestration.worker-stop", {"dispatch_id": res.dispatch.id}, caller=env.coord_handle
    )
    assert env.agents.stopped == [res.agent_session_id]
    d = env.orch.get_dispatch(res.dispatch.id)
    assert d.worker_state == "stopped" and d.status == "failed" and d.failure_count == 0
    assert env.orch.get_task(d.task_id).status == "blocked"
    env.agents.set_state(worker_sid(res), "done", ended=True)  # the PTY hangs up
    await env.orch.idle()
    assert not [m for m in env.messages() if m["type"] == "escalation"]


async def test_start_failure_marks_dispatch_failed(env):
    env.agents.fail_next = True
    with pytest.raises(RpcError):
        await start(env)
    row = env.d.store.conn.execute("SELECT id FROM dispatch_contexts").fetchone()
    d = env.orch.get_dispatch(row[0])
    assert d.status == "failed" and d.worker_state == "failed" and d.failure_count == 1
    assert "start failed" in d.last_error


async def test_unexpected_start_error_does_not_leave_an_active_dispatch(env, monkeypatch):
    async def boom(**kw):
        raise OSError("no such file: fake-agent")

    monkeypatch.setattr(env.agents, "launch", boom)
    with pytest.raises(Exception):  # noqa: B017 - the daemon maps it to an internal error
        await start(env)
    row = env.d.store.conn.execute("SELECT id FROM dispatch_contexts").fetchone()
    d = env.orch.get_dispatch(row[0])
    assert d.status == "failed" and "OSError" in d.last_error
    assert env.orch.get_task(d.task_id).status == "ready"  # retryable, not stuck dispatched


async def test_ask_and_reply(env):
    res = await start(env)
    w = worker_handle(res)
    r = await env.call("orchestration.ask", {"question": "Which DB?", "timeout_s": 0}, caller=w)
    assert r.answer is None and not r.timed_out
    q = env.messages(env.coord_handle)[-1]
    assert q["type"] == "question" and q["thread_id"] == q["id"]
    gate = env.d.store.conn.execute("SELECT * FROM decision_gates").fetchone()
    assert gate["asker"] == w and gate["status"] == "pending"
    # resting on its own question does not escalate
    env.agents.set_state(worker_sid(res), "done", transition="turn-finished")
    await env.orch.idle()
    assert not [m for m in env.messages() if m["type"] == "escalation"]
    # only the recipient may reply
    with pytest.raises(RpcError):
        await env.call("orchestration.reply", {"message_id": q["id"], "body": "x"}, caller=w)
    rep = await env.call(
        "orchestration.reply",
        {"message_id": q["id"], "body": "Postgres"},
        caller=env.coord_handle,
    )
    assert rep.message.to_handle == w and rep.message.thread_id == q["id"]
    gate = env.d.store.conn.execute("SELECT * FROM decision_gates").fetchone()
    assert gate["status"] == "resolved" and gate["resolution"] == "Postgres"
    assert "You have 1 orchestration message" in env.pty.typed(w.split(":", 1)[1])

    # a waiting ask gets the answer back
    async def answer_later():
        for _ in patience():
            await asyncio.sleep(0.01)
            rows = [m for m in env.messages(env.coord_handle) if m["subject"] == "Ready?"]
            if rows:
                await env.d.invoke(
                    "orchestration.reply",
                    {"message_id": rows[0]["id"], "body": "yes"},
                    caller=env.coord_handle,
                )
                return

    t = asyncio.create_task(answer_later())
    r = await env.d.invoke("orchestration.ask", {"question": "Ready?", "timeout_s": 5}, caller=w)
    await t
    assert r.answer == "yes"
    r = await env.d.invoke("orchestration.ask", {"question": "Never?", "timeout_s": 1}, caller=w)
    assert r.timed_out


async def test_owner_mail_goes_to_activity(env):
    res = await start(env, caller="owner", project_id="prj_1")
    assert res.dispatch.assignee_handle
    await env.call(
        "orchestration.send",
        {
            "type": "worker_done",
            "subject": "all good",
            "payload": {"outcome": "succeeded"},
            "to": "coordinator",
        },
        caller=worker_handle(res),
    )
    assert env.att.records[-1]["kind"] == "done" and env.att.records[-1]["title"] == "all good"


async def test_task_dag_promotes_dependents(env):
    run = await env.call("orchestration.run-create", {"objective": "ship"}, caller=env.coord_handle)
    a = await env.call("orchestration.task-create", {"run_id": run.id, "spec": "A"})
    b = await env.call("orchestration.task-create", {"run_id": run.id, "spec": "B", "deps": [a.id]})
    assert a.status == "ready" and b.status == "pending"
    ready = await env.call(
        "orchestration.task-list", {"status": ["ready"]}, caller=env.coord_handle
    )
    assert [t.id for t in ready.tasks] == [a.id]
    with pytest.raises(RpcError) as e:  # B waits on A
        await start(env, spec=None, task_id=b.id)
    assert e.value.code == ErrorCode.BAD_STATE and "pending" in e.value.message
    res = await start(env, spec=None, task_id=a.id)
    await env.call(
        "orchestration.send",
        {
            "to": "coordinator",
            "type": "worker_done",
            "subject": "A done",
            "payload": {"outcome": "succeeded"},
        },
        caller=worker_handle(res),
    )
    assert env.orch.get_task(b.id).status == "ready"
    t = await env.call("orchestration.task-update", {"task_id": b.id, "status": "blocked"})
    assert t.status == "blocked"
    with pytest.raises(RpcError):
        await env.call("orchestration.task-update", {"task_id": b.id, "status": "nope"})
    with pytest.raises(RpcError) as e:
        await start(env, spec=None, task_id=a.id)
    assert e.value.code == ErrorCode.BAD_STATE


async def test_bad_recipients(env):
    with pytest.raises(RpcError) as e:
        await env.call("orchestration.send", {"to": "coordinator", "subject": "x"})
    assert e.value.code == ErrorCode.INVALID_PARAMS
    with pytest.raises(RpcError) as e:
        await env.call("orchestration.send", {"to": "nobody", "subject": "x"})
    assert e.value.code == ErrorCode.INVALID_PARAMS
    with pytest.raises(RpcError) as e:
        await env.call("orchestration.send", {"to": "dispatch:dsp_x", "subject": "x"})
    assert e.value.code == ErrorCode.NOT_FOUND


def test_creature_names():
    assert len(naming.MARINE_CREATURES) > 500
    used = {n.lower() for n in naming.MARINE_CREATURES}
    assert naming.select_suggested_creature_name(used, lambda: 0.0) == (
        naming.MARINE_CREATURES[0].lower() + "-2"
    )
    assert naming.suggest_creature_name_for_paths(["/x/nautilus"], lambda: 0.0) == "seahorse"
