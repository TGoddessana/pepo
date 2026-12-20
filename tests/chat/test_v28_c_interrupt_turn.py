"""ChatService.interrupt_turn (contracts v2.8): end the running turn, keep the queue."""

from __future__ import annotations

import asyncio

from pepo.contracts.status import ChatTurnStatus


async def finished(env, chat_id, n=1):
    return await env.wait_event(chat_id, "turn_finished", n)


async def test_only_the_running_turn_ends_and_the_queue_runs(env):
    mgr = env.chat
    ends: list[str] = []
    mgr.on_turn_end(lambda cid, outcome: ends.append(outcome))
    chat = await mgr.start(cwd=env.cwd, agent="fake", prompt="!sleep 30")
    await env.wait_event(chat.id, "turn_started")
    for text in ("one", "two", "three"):
        await mgr.send(chat.id, text, author="pepo")
    assert await mgr.interrupt_turn(chat.id) is True
    await finished(env, chat.id, 4)
    said = env.events(chat.id, "assistant_text")
    assert [e["data"]["text"] for e in said] == ["echo: one", "echo: two", "echo: three"]
    assert not [e for e in env.events(chat.id, "system") if "dropped" in e["data"]]
    await mgr._rt[chat.id].idle.wait()
    assert ends == ["cancellation", "success", "success", "success"]


async def test_nothing_to_end(env):
    mgr = env.chat
    chat = await mgr.start(cwd=env.cwd, agent="fake", prompt="hi")
    await finished(env, chat.id)
    await mgr._rt[chat.id].idle.wait()
    assert await mgr.interrupt_turn(chat.id) is False
    assert mgr.status(chat.id) == ChatTurnStatus.DONE
    mgr._rt.pop(chat.id)
    assert await mgr.interrupt_turn(chat.id) is False  # not loaded since a restart


async def test_an_open_card_is_never_cancelled(env):
    mgr = env.chat
    chat = await mgr.start(cwd=env.cwd, agent="fake", prompt="!bash echo hi")
    await env.wait_event(chat.id, "permission_request")
    await mgr.send(chat.id, "mail", author="pepo")
    assert await mgr.interrupt_turn(chat.id) is False
    rt = mgr._rt[chat.id]
    assert len(rt.pending) == 1 and rt.turn_running and len(rt.queue) == 1
    assert mgr.status(chat.id) == ChatTurnStatus.WAITING
    rid = next(iter(rt.pending))
    from pepo.contracts.models import PermissionDecision

    await mgr.respond_permission(chat.id, rid, PermissionDecision(decision="allow_once"))
    await finished(env, chat.id, 2)
    assert env.events(chat.id, "assistant_text")[-1]["data"]["text"] == "echo: mail"


async def test_a_turn_that_will_not_stop_is_cancelled_and_the_queue_still_runs(env):
    """The grace timeout cancels the worker task: the queue must run afterwards."""
    mgr = env.chat
    mgr.interrupt_grace_s = 0.1
    chat = await mgr.start(cwd=env.cwd, agent="fake", prompt="!sleep 30")
    await env.wait_event(chat.id, "turn_started")
    rt = mgr._rt[chat.id]
    while rt.client is None:
        await asyncio.sleep(0.01)

    async def deaf():
        await asyncio.sleep(30)

    first = rt.client
    first.interrupt = deaf
    await mgr.send(chat.id, "mail", author="pepo")
    assert await mgr.interrupt_turn(chat.id) is True
    assert (await finished(env, chat.id))["data"]["outcome"] == "cancellation"
    assert (await finished(env, chat.id, 2))["data"]["outcome"] == "success"
    assert env.events(chat.id, "assistant_text")[-1]["data"]["text"] == "echo: mail"
    assert rt.client is not first
    await asyncio.wait_for(rt.idle.wait(), 5)


async def test_a_message_not_sent_yet_is_not_lost(env):
    """Stopped while the agent still connects: the turn's own message goes out with the mail."""
    mgr = env.chat
    real = mgr.client_factory
    gate = asyncio.Event()

    def slow(**kw):
        c = real(**kw)
        orig = c.connect

        async def connect(*a, **k):
            await gate.wait()
            return await orig(*a, **k)

        c.connect = connect
        return c

    mgr.client_factory = slow
    chat = await mgr.start(cwd=env.cwd, agent="fake", prompt="the task")
    await env.wait_event(chat.id, "turn_started")
    await mgr.send(chat.id, "mail", author="pepo")
    stop = asyncio.create_task(mgr.interrupt_turn(chat.id))
    await asyncio.sleep(0.02)
    gate.set()
    assert await asyncio.wait_for(stop, 5) is True
    await finished(env, chat.id, 3)
    assert [e["data"]["text"] for e in env.events(chat.id, "assistant_text")] == [
        "echo: the task",
        "echo: mail",
    ]


async def test_the_users_stop_wins(env):
    mgr = env.chat
    chat = await mgr.start(cwd=env.cwd, agent="fake", prompt="!sleep 30")
    await env.wait_event(chat.id, "turn_started")
    rt = mgr._rt[chat.id]
    while rt.client is None:
        await asyncio.sleep(0.01)
    real = rt.client.interrupt
    gate = asyncio.Event()

    async def slow():
        await gate.wait()
        await real()

    rt.client.interrupt = slow
    await mgr.send(chat.id, "mail", author="pepo")
    mine = asyncio.create_task(mgr.interrupt_turn(chat.id))
    await asyncio.sleep(0.02)
    again = await mgr.interrupt_turn(chat.id)  # a second interrupting mail: already ending
    assert again is True
    users = asyncio.create_task(mgr.interrupt(chat.id))
    await asyncio.sleep(0.02)
    assert await mgr.interrupt_turn(chat.id) is False
    gate.set()
    await asyncio.wait_for(asyncio.gather(mine, users), 5)
    assert (await finished(env, chat.id))["data"]["outcome"] == "cancellation"
    await asyncio.sleep(0.05)
    assert len(env.events(chat.id, "turn_started")) == 1  # the queue was dropped


async def test_only_a_person_allows_a_workers_prompt(env):
    """An untokened `pepo chat respond` is "owner" too, and any agent can run it."""
    import pytest

    from pepo.contracts.rpc import ErrorCode, RpcError

    mgr = env.chat
    chat = await mgr.start(cwd=env.cwd, agent="fake", prompt="!bash echo hi", owner="worker")

    async def respond(decision, client, n, **kw):
        rid = (await env.wait_event(chat.id, "permission_request", n))["data"]["request_id"]
        params = {
            "chat_id": chat.id,
            "request_id": rid,
            "decision": {"decision": decision, **kw},
        }
        return await env.daemon.invoke("chat.permission.respond", params, client=client)

    for decision in ("allow_once", "allow_session"):
        with pytest.raises(RpcError) as e:
            await respond(decision, "cli", 1)
        assert e.value.code == ErrorCode.REFUSED and "only a person" in e.value.message
    assert len(mgr._rt[chat.id].pending) == 1
    await respond("allow_once", "tui", 1)
    await finished(env, chat.id)
    await mgr.send(chat.id, "!bash echo hi")
    await respond("deny", "cli", 2, message="no")  # a refusal is always safe
    await finished(env, chat.id, 2)


def test_a_denied_worker_is_told_who_said_so():
    from pepo.chat.adapter import permission_reply
    from pepo.contracts.models import PermissionDecision

    no = PermissionDecision(decision="deny", message="only build/")
    assert permission_reply(no, [], by="coordinator").message == (
        "Your coordinator denied this action and said:\nonly build/"
    )
    assert permission_reply(no, []).message.startswith("The user denied this action")
