import asyncio

from pepo.client import AsyncClient
from pepo.daemon.testing import running_daemon
from tests.waiting import patience


async def test_on_close_fires_when_daemon_stops(tmp_path):
    dropped = asyncio.Event()
    async with running_daemon(tmp_path, modules=[]) as (_daemon, sock):
        c = AsyncClient(socket_path=sock)
        await c.connect(on_close=dropped.set)
    await asyncio.wait_for(dropped.wait(), 5)


async def test_on_close_not_fired_on_own_close(tmp_path):
    fired = []
    async with running_daemon(tmp_path, modules=[]) as (_daemon, sock):
        c = AsyncClient(socket_path=sock)
        await c.connect(on_close=lambda: fired.append(1))
        await c.close()
        await asyncio.sleep(0.1)
    assert fired == []


async def test_add_listener_sees_publishes_in_process(tmp_path):
    seen = []
    async with running_daemon(tmp_path, modules=[]) as (daemon, _sock):
        daemon.add_listener(["agent.status"], lambda t, d: seen.append((t, d)))
        daemon.add_listener(["*"], lambda t, d: 1 / 0)  # a broken listener is logged, not raised
        daemon.publish("agent.status", {"x": 1})
        daemon.publish("bot.changed", {"y": 2})
    assert seen == [("agent.status", {"x": 1})]


async def test_event_callback_may_call_the_daemon(tmp_path):
    """Regression (found in the hands-on check): the TUI calls layout.set while handling
    terminal.changed. The read loop must not wait for the callback, or the reply never comes."""
    got = []
    async with running_daemon(tmp_path, modules=["store"]) as (daemon, sock):
        c = AsyncClient(socket_path=sock)

        async def on_event(topic, seq, data):
            got.append(await asyncio.wait_for(c.call("layout.get", {"key": "main"}), 3))

        await c.connect(on_event)
        await c.subscribe(["agent.status"])
        daemon.publish("agent.status", {"x": 1})
        daemon.publish("agent.status", {"x": 2})
        for _ in patience():
            if len(got) == 2:
                break
            await asyncio.sleep(0.05)
        await c.close()
    assert len(got) == 2
