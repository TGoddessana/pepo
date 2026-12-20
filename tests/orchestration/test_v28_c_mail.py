"""Lane C rules on a FakeDaemon: what holds a typed line, --interrupt, --delivery immediate, groups,
check --wait, ask and reply, bots, and mail that cannot be read (docs/07 sections 3, 4 and 8)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.orchestration.followup import FollowUpPlan

RULE = "─" * 40


def box(draft: str = "") -> list[str]:
    return ["● working", RULE, f"❯ {draft}", RULE, "  ? for shortcuts"]


DIALOG = ["Do you want to proceed?", "❯ 1. Yes", "  2. No", "  Esc to cancel"]


@pytest.fixture
def orch(env):
    env.orch.backends.terminal.enter_wait_s = 0.01
    env.orch.backends.terminal.settle_s = 0.0
    return env.orch


async def start(env, caller=None, **params):
    params.setdefault("spec", "do it")
    params.setdefault("agent", "fake")
    return await env.call("orchestration.worker-start", params, caller=caller or env.coord_handle)


async def busy(env, res, screen=None):
    d = res.dispatch
    env.agents.set_state(res.agent_session_id, "working")
    if d.terminal_id:
        env.pty.screens[d.terminal_id] = box() if screen is None else screen
    await env.orch.idle()
    return d.terminal_id


async def send(env, res, caller=None, **p):
    p.setdefault("subject", "note")
    p.setdefault("to", f"dispatch:{res.dispatch.id}")
    return await env.call("orchestration.send", p, caller=caller or env.coord_handle)


def pointers(env, tid) -> int:
    return env.pty.typed(tid).count("You have")


# ------------------------------------------------------------------ typing into a working terminal


async def test_one_line_per_batch_while_it_works(env, orch):
    res = await start(env)
    tid = await busy(env, res)
    r = await send(env, res)
    assert r.warnings == [] and r.message.delivered_at
    assert env.pty.typed(tid).endswith("\r")
    await send(env, res)  # the first is not read yet: its check brings this one too
    assert pointers(env, tid) == 1
    inbox = await env.call("orchestration.check", {}, caller=f"terminal:{tid}")
    assert len(inbox.messages) == 2
    await send(env, res)
    assert pointers(env, tid) == 2  # read since: a new batch
    await send(env, res)
    env.agents.set_state(res.agent_session_id, "done")
    await orch.idle()
    assert pointers(env, tid) == 3  # the turn's end delivers what was held


@pytest.mark.parametrize(
    ("screen", "words"),
    [(box("my text"), "typed text"), (DIALOG, "needs a person"), (["?"], "can't see its prompt")],
)
async def test_held_mail_is_tried_again(env, orch, screen, words):
    orch.hold_recheck_s = 0.02
    res = await start(env)
    tid = await busy(env, res, screen)
    r = await send(env, res)
    assert words in r.warnings[0] and env.pty.typed(tid) == ""
    env.pty.screens[tid] = box()
    await asyncio.sleep(0.15)
    await orch.idle()
    assert pointers(env, tid) == 1


async def test_enter_is_held_when_a_dialog_opens_over_the_line(env, orch):
    orch.hold_recheck_s = 0.02
    res = await start(env)
    tid = await busy(env, res)
    real = env.pty.send

    async def dialog_after_text(t, data):
        await real(t, data)
        if b"You have" in data:
            env.pty.screens[t] = DIALOG

    env.pty.send = dialog_after_text
    r = await send(env, res)
    assert r.message.delivered_at is None and "\r" not in env.pty.typed(tid)
    env.pty.screens[tid] = box(env.pty.typed(tid))  # answered: the line still stands there
    await asyncio.sleep(0.15)
    await orch.idle()
    assert pointers(env, tid) == 1 and env.pty.typed(tid).endswith("\r")


# ------------------------------------------------------------------ --interrupt


async def test_interrupt_presses_esc_once_per_turn_and_waits(env, orch):
    res = await start(env)
    tid = await busy(env, res)
    r = await send(env, res, interrupt=True)
    assert r.interrupt == "stop requested"
    assert env.pty.typed(tid) == "\x1b"  # nothing typed before the turn ended
    r = await send(env, res, interrupt=True)
    assert r.interrupt == "unavailable; sent as normal mail"
    env.agents.set_state(res.agent_session_id, "done")  # the Interrupt hook
    await orch.idle()
    assert env.pty.typed(tid).count("\x1b") == 1 and pointers(env, tid) == 1
    assert "You have 2 orchestration messages" in env.pty.typed(tid)


async def test_a_stop_without_a_hook_becomes_ordinary_mail(env, orch):
    orch.backends.terminal.stop_hold_s = 0.05
    orch.hold_recheck_s = 0.02
    res = await start(env)
    tid = await busy(env, res)
    await send(env, res, interrupt=True)
    assert pointers(env, tid) == 0
    await asyncio.sleep(0.2)
    await orch.idle()
    assert pointers(env, tid) == 1


@pytest.mark.parametrize("screen", [box("draft"), DIALOG, ["?"]])
async def test_no_esc_when_it_could_do_anything_else(env, orch, screen):
    res = await start(env)
    tid = await busy(env, res, screen)
    r = await send(env, res, interrupt=True)
    assert r.interrupt == "unavailable; sent as normal mail" and env.pty.typed(tid) == ""


async def test_no_esc_after_something_was_typed_in_the_turn(env, orch):
    res = await start(env)
    tid = await busy(env, res)
    await send(env, res)
    r = await send(env, res, interrupt=True)
    assert r.interrupt == "unavailable; sent as normal mail" and "\x1b" not in env.pty.typed(tid)


async def test_the_prompt_is_checked_again_right_before_esc(env, orch):
    orch.backends.terminal.settle_s = 0.05
    res = await start(env)
    tid = await busy(env, res)
    asyncio.get_running_loop().call_later(0.02, env.pty.screens.__setitem__, tid, DIALOG)
    r = await send(env, res, interrupt=True)
    assert r.interrupt == "unavailable; sent as normal mail" and env.pty.typed(tid) == ""


async def test_chat_interrupt_queues_first_and_is_no_stop_report(env, orch):
    res = await start(env, mode="chat")
    chat = res.dispatch.chat_session_id
    await busy(env, res)
    r = await send(env, res, interrupt=True)
    assert r.interrupt == "stopped current turn"
    assert env.chat.turn_interrupts == [chat] and len(env.chat.sent) == 1
    await env.chat.turn_end[0](chat, "cancellation")
    await orch.idle()
    assert not [m for m in env.messages() if m["type"] == "escalation"]
    env.chat.turn_running = False
    r = await send(env, res, interrupt=True)
    assert r.interrupt == "unavailable; sent as normal mail" and len(env.chat.sent) == 2


@pytest.mark.parametrize(
    ("params", "words"),
    [
        ({"to": "owner", "interrupt": True}, "--interrupt requires"),
        ({"interrupt": True, "type": "escalation"}, "--interrupt cannot be used"),
        ({"delivery": "immediate", "interrupt": True}, "cannot be combined with --interrupt"),
        ({"delivery": "immediate", "to": "owner"}, "requires --to dispatch"),
        ({"to": "@all", "type": "worker_done"}, "cannot target a group"),
        ({"to": "owner", "for_message": "msg_1"}, "--for requires"),
        ({"to": "owner", "chat": "new"}, "--chat names"),
        ({"files": ["/x"]}, "--file goes with"),
        ({"item": 3}, "--item gives a finished worker"),
        ({"to": "task:t1"}, "Task recipients"),
    ],
)
async def test_options_that_do_not_go_together(env, orch, params, words):
    res = await start(env)
    before = len(env.messages())
    with pytest.raises(RpcError) as e:
        await send(env, res, **params)
    assert words in e.value.message and len(env.messages()) == before


# ------------------------------------------------------------------ --delivery immediate, follow-ups


async def test_immediate_refuses_before_anything_is_stored(env, orch):
    res = await start(env)
    tid = await busy(env, res)
    with pytest.raises(RpcError) as e:
        await send(env, res, delivery="immediate")
    assert "busy with an active turn" in e.value.message and not env.messages()
    env.agents.set_state(res.agent_session_id, "done")
    env.pty.screens[tid] = box("draft")
    with pytest.raises(RpcError) as e:
        await send(env, res, delivery="immediate")
    assert "unsent typed text" in e.value.message and not env.messages()
    env.pty.screens[tid] = box()
    assert (await send(env, res, delivery="immediate")).message.delivered_at


async def test_a_finished_worker_takes_mail_as_a_new_task(env, orch, monkeypatch):
    res = await start(env)
    other = await start(env)
    calls = []
    monkeypatch.setattr(
        orch,
        "plan_follow_up",
        lambda did, t="status": FollowUpPlan("start", did) if did == res.dispatch.id else None,
    )

    async def follow(caller, plan, **kw):
        calls.append((plan.dispatch_id, kw["subject"]))
        if len(calls) == 2:
            raise RpcError(ErrorCode.CONFLICT, "taken", {"follow_up": other.dispatch.id})
        return other

    monkeypatch.setattr(orch, "start_follow_up", follow)
    r = await send(env, res, subject="more")
    assert r.message is None and r.follow_up.dispatch.id == other.dispatch.id
    r = await send(env, res, subject="race")  # another send was first: mail to its follow-up
    assert r.message.to_handle == other.dispatch.assignee_handle
    assert calls == [(res.dispatch.id, "more"), (res.dispatch.id, "race")]


async def test_a_worker_that_finishes_under_an_interrupt_gets_the_task(env, orch, monkeypatch):
    res = await start(env)
    tid = await busy(env, res)
    finished = False
    monkeypatch.setattr(
        orch,
        "plan_follow_up",
        lambda did, t="status": FollowUpPlan("start", did) if finished else None,
    )

    async def follow(caller, plan, **kw):
        assert not orch._lock(f"terminal:{tid}").locked()
        return res

    monkeypatch.setattr(orch, "start_follow_up", follow)
    async with orch._lock(f"terminal:{tid}"):
        sending = asyncio.create_task(send(env, res, interrupt=True))
        await asyncio.sleep(0.02)
        finished = True
    r = await sending
    assert r.follow_up is not None and r.message is None and env.pty.typed(tid) == ""
    assert r.interrupt == "unavailable; sent as normal mail"


async def test_a_late_report_is_plain_mail(env, orch):
    res = await start(env)
    w = res.dispatch.assignee_handle
    done = {"to": "coordinator", "type": "worker_done", "subject": "ok", "body": "b"}
    r = await env.call("orchestration.send", done, caller=w)
    assert r.next == "Recorded. End your turn."
    task = orch.get_task(res.dispatch.task_id)
    late = {**done, "subject": "late", "payload": {"outcome": "failed"}}
    r = await env.call("orchestration.send", late, caller=w)
    assert r.message.type == "status" and "your finished task is unchanged" in r.next
    assert orch.get_task(res.dispatch.task_id) == task
    report = env.messages(env.coord_handle)[0]
    with pytest.raises(RpcError) as e:
        await env.call(
            "orchestration.reply",
            {"message_id": report["id"], "body": "x"},
            caller=env.coord_handle,
        )
    assert "a reply would never reach its worker" in e.value.message


# ------------------------------------------------------------------ mail nobody can read


async def test_mail_left_by_a_closed_worker_is_told_once(env, orch):
    res = await start(env)
    tid = await busy(env, res, box("draft"))
    await send(env, res, subject="unread one")
    env.agents.set_state(res.agent_session_id, "done", ended=True)
    with env.d.store.tx() as c:
        c.execute("UPDATE terminals SET status='exited' WHERE id=?", (tid,))
    for _ in range(2):
        orch._terminal_exited(tid, 1)
        await orch.idle()
    told = [m for m in env.messages() if m["id"].startswith("msg_undelivered_")]
    assert len(told) == 1 and told[0]["to_handle"] == env.coord_handle
    assert "unread one" in told[0]["body"]


async def test_an_unobserved_agent_is_never_typed_into(env, orch):
    res = await start(env)
    with env.d.store.tx() as c:
        c.execute("UPDATE agent_sessions SET agent='aider' WHERE id=?", (res.agent_session_id,))
    r = await send(env, res, interrupt=True)
    assert "orchestration check" in r.warnings[0] and r.message.delivered_at is None
    assert r.interrupt == "unavailable; sent as normal mail"
    assert env.pty.typed(res.dispatch.terminal_id) == ""


async def test_rehomed_mail_and_replies_follow_the_worker(env, orch):
    res = await start(env)
    old = res.dispatch.assignee_handle
    q = await env.call("orchestration.ask", {"question": "Which?", "timeout_s": 0}, caller=old)
    await send(env, res, subject="kept")
    new = f"terminal:{env.agents.add(worktree_id='wt_a').terminal_id}"
    assert orch.rehome_mail(old, new) == 1
    r = await env.call(
        "orchestration.reply",
        {"message_id": q.message_id, "body": "this"},
        caller=env.coord_handle,
    )
    assert r.message.to_handle == new
    got = await env.call("orchestration.inbox", {"handle": f"dispatch:{res.dispatch.id}"})
    assert "kept" in [m.subject for m in got.messages]


# ------------------------------------------------------------------ groups (scene 14)


async def test_groups_stay_in_the_senders_run(env, orch):
    a, b = await start(env), await start(env, mode="chat")
    other = env.agents.add(worktree_id="wt_a")
    stranger = await start(env, caller=f"terminal:{other.terminal_id}")
    env.agents.set_state(a.agent_session_id, "done")
    env.agents.set_state(b.agent_session_id, "working")

    async def to(group):
        r = await env.call(
            "orchestration.send", {"to": group, "subject": "hi"}, caller=env.coord_handle
        )
        return {m.to_handle for m in r.messages}, r

    ha, hb = a.dispatch.assignee_handle, b.dispatch.assignee_handle
    assert (await to("@all"))[0] == {ha, hb}
    assert (await to("@idle"))[0] == {ha}
    assert (await to("@fake"))[0] == {ha, hb}
    assert (await to(f"@worktree:{b.worktree_id}"))[0] == {hb}
    none, r = await to(f"@worktree:{stranger.worktree_id}")
    assert none == set() and r.message is None and "No recipients" in r.warnings[0]
    lone = env.agents.add(worktree_id="wt_a")
    with pytest.raises(RpcError) as e:
        await env.call(
            "orchestration.send",
            {"to": "@all", "subject": "x"},
            caller=f"terminal:{lone.terminal_id}",
        )
    assert "not bound to one" in e.value.message


# ------------------------------------------------------------------ check, inbox, ask, reply


async def test_check_wait_wakes_on_its_types_and_takes_the_whole_batch(env, orch):
    me = env.coord_handle
    params = {"wait": True, "types": ["question"], "timeout_ms": 5000}
    waiting = asyncio.create_task(env.d.invoke("orchestration.check", params, caller=me))
    await asyncio.sleep(0.02)
    await env.d.invoke("orchestration.send", {"to": me, "subject": "fyi"})
    await asyncio.sleep(0.02)
    assert not waiting.done()
    assert not [m for m in env.messages(me) if m["read"]]  # the wait reserves nothing
    await env.d.invoke("orchestration.send", {"to": me, "subject": "q", "type": "question"})
    got = await asyncio.wait_for(waiting, 2)
    assert [m.subject for m in got.messages] == ["fyi", "q"]
    assert "q" not in env.pty.typed(env.coord.terminal_id)
    r = await env.call("orchestration.check", {"wait": True, "timeout_ms": 20}, caller=me)
    assert r.timed_out and r.messages == []
    r = await env.call("orchestration.check", {"all": True, "types": ["question"]}, caller=me)
    assert [m.subject for m in r.messages] == ["q"]
    with pytest.raises(RpcError):
        await env.call("orchestration.check", {"all": True, "peek": True}, caller=me)


async def test_a_waiting_check_keeps_the_line_out_and_a_dead_one_does_not(env, orch):
    orch.gone_poll_s = 0.02
    gone = False
    from pepo.contracts.rpc import CheckParams

    waiting = asyncio.create_task(
        orch.check_command(env.coord_handle, CheckParams(wait=True), lambda: gone)
    )
    await asyncio.sleep(0.03)
    gone = True
    await env.d.invoke("orchestration.send", {"to": env.coord_handle, "subject": "real"})
    assert (await asyncio.wait_for(waiting, 2)).messages == []
    await orch.idle()
    assert not env.messages(env.coord_handle)[0]["read"]
    assert pointers(env, env.coord.terminal_id) == 1


async def test_a_question_is_answered_once_and_resumed(env, orch):
    res = await start(env)
    w = res.dispatch.assignee_handle
    asked = await env.call("orchestration.ask", {"question": "DB?", "timeout_s": 0}, caller=w)
    assert asked.message_id and asked.next == "End your turn; pepo wakes you with the answer."
    again = asyncio.create_task(
        env.d.invoke("orchestration.ask", {"resume": asked.message_id, "timeout_s": 5}, caller=w)
    )
    await asyncio.sleep(0.02)
    answer = {"message_id": asked.message_id, "body": "Postgres"}
    r = await env.call("orchestration.reply", answer, caller=env.coord_handle)
    assert r.next == "Finish the rest of your mail."
    assert (await asyncio.wait_for(again, 2)).answer == "Postgres"
    assert env.messages(w)[0]["read"] and pointers(env, res.dispatch.terminal_id) == 0
    same = await env.call("orchestration.reply", answer, caller=env.coord_handle)
    assert same.message.id == r.message.id and len(env.messages(w)) == 1
    with pytest.raises(RpcError) as e:
        await env.call("orchestration.reply", {**answer, "body": "MySQL"}, caller=env.coord_handle)
    assert e.value.code == ErrorCode.CONFLICT and "different answer" in e.value.message
    for bad in ({}, {"question": "x", "resume": asked.message_id}, {"resume": "msg_none"}):
        with pytest.raises(RpcError):
            await env.call("orchestration.ask", bad, caller=w)


async def test_reply_warns_about_newer_mail(env, orch):
    me = env.coord_handle
    other = f"terminal:{env.agents.add(worktree_id='wt_a').terminal_id}"
    p = {"to": me, "type": "question", "thread_id": "thr"}
    one = await env.call("orchestration.send", {**p, "subject": "a"}, caller=other)
    await asyncio.sleep(0.002)
    two = await env.call("orchestration.send", {**p, "subject": "b"}, caller=other)
    r = await env.call(
        "orchestration.reply", {"message_id": one.message.id, "body": "x"}, caller=me
    )
    assert two.message.id in r.warnings[0]


async def test_inbox_by_run_and_limit(env, orch):
    res = await start(env)
    await send(env, res, subject="to the worker")
    await env.call(
        "orchestration.send",
        {"to": "coordinator", "type": "escalation", "subject": "to the coordinator"},
        caller=res.dispatch.assignee_handle,
    )
    run = res.dispatch.run_id
    got = await env.call("orchestration.inbox", {"handle": f"run:{run}", "unread_only": False})
    assert [m.subject for m in got.messages] == ["to the coordinator"]
    got = await env.call("orchestration.inbox", {"run_id": run, "unread_only": False})
    assert len(got.messages) == 2
    got = await env.call("orchestration.inbox", {"run_id": run, "unread_only": False, "limit": 1})
    assert [m.subject for m in got.messages] == ["to the coordinator"]


# ------------------------------------------------------------------ bots


async def test_bot_chat_item_and_files(env, orch, tmp_path):
    with env.d.store.tx() as c:
        for cid, closed in (("bc_1", None), ("bc_item", None), ("bc_old", 5)):
            c.execute(
                "INSERT INTO chat_sessions(id, cwd, created_at, updated_at) VALUES (?,?,1,1)",
                (f"s_{cid}", "/"),
            )
            c.execute(
                "INSERT INTO bot_chats(id, bot_id, chat_session_id, kind, created_at, closed_at)"
                " VALUES (?,'bot_1',?,'chat',1,?)",
                (cid, f"s_{cid}", closed),
            )
        c.execute(
            "INSERT INTO bot_items(uid, number, owner_bot_id, chat_id, title, status,"
            " last_activity_at, created_at, updated_at) VALUES ('i1',7,'bot_1','bc_item','t',"
            "'working',1,1,1)"
        )
    f = tmp_path / "a.txt"
    f.write_text("x")

    async def to_bot(**p):
        return await env.call(
            "orchestration.send",
            {"to": "bot:scout", "subject": "s", "type": "question", **p},
            caller=env.coord_handle,
        )

    await to_bot(item=7, files=[str(f)])
    assert env.bots.woken[-1]["bot_chat_id"] == "bc_item" and f"@{f}" in env.bots.woken[-1]["text"]
    await to_bot(chat="chat:bc_1")
    assert env.bots.woken[-1]["bot_chat_id"] == "bc_1"
    before = len(env.messages())
    for bad in ({"chat": "bc_old"}, {"chat": "nope"}, {"item": 9}, {"item": 7, "chat": "bc_1"}):
        with pytest.raises(RpcError):
            await to_bot(**bad)
    with pytest.raises(RpcError):
        await to_bot(chat="new", type="status")
    with pytest.raises(RpcError):
        await to_bot(item=7, files=["/no/such/file"])
    assert len(env.messages()) == before

    async def ensure_chat(bot_id, *, kind="home", title=None):
        return SimpleNamespace(id="bc_item", kind=kind)

    env.bots.ensure_chat = ensure_chat
    await to_bot(chat="new", type="handoff")
    assert env.bots.woken[-1]["bot_chat_id"] == "bc_item"
