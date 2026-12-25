"""The real daemon on a temp socket, driven through the contract clients."""

import asyncio
import json
import logging
import os
import stat

import pytest

from pepo.client import AsyncClient, AttachConnection, SyncClient
from pepo.contracts.frames import FRAME_DATA, FRAME_EXIT, encode, read_frame, resize_payload
from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import FRAME_RESIZE, ErrorCode, Ok, P, R, RpcError
from pepo.contracts.runtime import CallContext, StreamTakeover
from pepo.daemon.testing import running_daemon
from tests.waiting import patience


class WhoParams(P):
    pass


class BoomParams(P):
    kind: str = "rpc"


class SlowParams(P):
    s: float


async def whoami(cc: CallContext, p: WhoParams):
    return {"caller": cc.caller, "conn_id": cc.conn_id}


async def boom(cc: CallContext, p: BoomParams):
    if p.kind == "rpc":
        raise RpcError(ErrorCode.NOT_FOUND, "nothing here", {"what": "x"})
    raise ValueError("kaput")


async def slow(cc: CallContext, p: SlowParams):
    await asyncio.sleep(p.s)
    return {"slept": p.s}


EXTRA_METHODS = {
    "test.whoami": (WhoParams, R),
    "test.boom": (BoomParams, R),
    "test.slow": (SlowParams, R),
    "test.ok": (WhoParams, Ok),
}


async def ok_none(cc, p):
    return None


EXTRA_HANDLERS = {"test.whoami": whoami, "test.boom": boom, "test.slow": slow, "test.ok": ok_none}


@pytest.fixture
async def daemon(tmp_path):
    async with running_daemon(
        tmp_path, extra_methods=EXTRA_METHODS, extra_handlers=EXTRA_HANDLERS
    ) as ds:
        yield ds


async def connect(sock, on_event=None, client="test"):
    return await AsyncClient(socket_path=sock, client=client).connect(on_event)


# ---------------------------------------------------------------- basics


async def test_socket_mode_and_pidfile(daemon):
    d, sock = daemon
    assert stat.S_IMODE(os.stat(sock).st_mode) == 0o600
    assert d.paths.pidfile.read_text().strip() == str(os.getpid())


async def test_hello_defaults_to_owner(daemon):
    d, sock = daemon
    c = await connect(sock)
    assert c.hello["caller"] == "owner"
    assert c.hello["pid"] == os.getpid()
    assert c.hello["contract_version"]
    who = await c.call("test.whoami")
    assert who["caller"] == "owner" and who["conn_id"]
    await c.close()


async def test_sync_client_and_status(daemon):
    d, sock = daemon

    def work():
        with SyncClient(socket_path=sock) as c:
            return c.call("system.status")

    st = await asyncio.to_thread(work)
    assert st["pid"] == os.getpid()
    assert st["projects"] == 0 and st["needs_you"] == 0


def _seed_callers(store):
    t = now_ms()
    with store.tx() as conn:
        conn.execute(
            "INSERT INTO terminals(id,title,cwd,argv,created_at) VALUES('term_1','t','/','[]',?)",
            (t,),
        )
        conn.execute(
            "INSERT INTO agent_sessions(id,agent,mode,terminal_id,caller_token,created_at) "
            "VALUES('ag_1','claude','terminal','term_1','tok-term',?)",
            (t,),
        )
        conn.execute(
            "INSERT INTO chat_sessions(id,cwd,caller_token,created_at,updated_at) "
            "VALUES('chat_1','/','tok-chat',?,?)",
            (t, t),
        )
        conn.execute(
            "INSERT INTO chat_sessions(id,cwd,caller_token,owner,created_at,updated_at) "
            "VALUES('chat_2','/','tok-bot','bot',?,?)",
            (t, t),
        )
        conn.execute(
            "INSERT INTO bots(id,name,folder,created_at,updated_at) VALUES('bot_1','b','b',?,?)",
            (t, t),
        )
        conn.execute(
            "INSERT INTO bot_chats(id,bot_id,chat_session_id,kind,created_at) "
            "VALUES('bc_1','bot_1','chat_2','home',?)",
            (t,),
        )


@pytest.mark.parametrize(
    "caller,token",
    [("terminal:term_1", "tok-term"), ("chat:chat_1", "tok-chat"), ("bot-chat:bc_1", "tok-bot")],
)
async def test_hello_binds_caller_with_token(daemon, caller, token, monkeypatch):
    d, sock = daemon
    _seed_callers(d.store)
    monkeypatch.setenv("PEPO_CALLER", caller)
    monkeypatch.setenv("PEPO_CALLER_TOKEN", token)
    c = await connect(sock, client="agent")
    assert c.hello["caller"] == caller
    assert (await c.call("test.whoami"))["caller"] == caller
    await c.close()


@pytest.mark.parametrize(
    "caller,token",
    [
        ("terminal:term_1", "wrong"),
        ("terminal:term_1", None),
        ("chat:chat_1", "tok-term"),
        ("bot-chat:bc_1", "tok-chat"),
        ("chat:missing", "tok-chat"),
        ("martian:1", "x"),
    ],
)
async def test_hello_refuses_bad_tokens(daemon, caller, token):
    d, sock = daemon
    _seed_callers(d.store)
    c = await connect(sock)
    params = {"client": "agent", "caller": caller}
    if token is not None:
        params["token"] = token
    with pytest.raises(RpcError) as e:
        await c.call("system.hello", params)
    assert e.value.code == ErrorCode.REFUSED
    # a refused hello leaves the earlier binding alone
    assert (await c.call("test.whoami"))["caller"] == "owner"
    await c.close()


async def test_unknown_method_and_absent_lane(daemon):
    d, sock = daemon
    c = await connect(sock)
    with pytest.raises(RpcError) as e:
        await c.call("no.such.method")
    assert e.value.code == ErrorCode.METHOD_NOT_FOUND
    if "bot.list" not in d.handlers:
        with pytest.raises(RpcError) as e:
            await c.call("bot.list")
        assert e.value.code == ErrorCode.METHOD_NOT_FOUND
        assert "not available" in e.value.message
    await c.close()


async def test_validation_errors(daemon):
    d, sock = daemon
    c = await connect(sock)
    with pytest.raises(RpcError) as e:
        await c.call("layout.set", {"value": {"visible": "sideways"}, "typo": 1})
    assert e.value.code == ErrorCode.INVALID_PARAMS
    locs = {tuple(err["loc"]) for err in e.value.data["errors"]}
    assert ("typo",) in locs and ("value", "visible") in locs
    with pytest.raises(RpcError) as e:
        await c.call("system.subscribe", {})
    assert e.value.code == ErrorCode.INVALID_PARAMS
    await c.close()


async def test_handler_errors(daemon, caplog):
    d, sock = daemon
    c = await connect(sock)
    with pytest.raises(RpcError) as e:
        await c.call("test.boom", {"kind": "rpc"})
    assert (e.value.code, e.value.data) == (ErrorCode.NOT_FOUND, {"what": "x"})
    with caplog.at_level(logging.ERROR, logger="pepo"):
        with pytest.raises(RpcError) as e:
            await c.call("test.boom", {"kind": "crash"})
    assert e.value.code == ErrorCode.INTERNAL
    assert "kaput" in e.value.message
    assert any("test.boom" in r.getMessage() and r.exc_info for r in caplog.records)
    # the connection survives both
    assert (await c.call("test.ok")) == {"ok": True}
    await c.close()


async def test_raw_protocol_edges(daemon):
    d, sock = daemon
    reader, writer = await asyncio.open_unix_connection(str(sock))

    async def roundtrip(raw: bytes):
        writer.write(raw)
        await writer.drain()
        return json.loads(await asyncio.wait_for(reader.readline(), 2))

    msg = await roundtrip(b"{not json\n")
    assert msg["error"]["code"] == ErrorCode.PARSE_ERROR and msg["id"] is None
    msg = await roundtrip(b'{"jsonrpc":"2.0","id":7,"params":{}}\n')
    assert msg["error"]["code"] == ErrorCode.INVALID_REQUEST and msg["id"] == 7
    msg = await roundtrip(b'{"jsonrpc":"2.0","id":8,"method":"layout.get","params":[1]}\n')
    assert msg["error"]["code"] == ErrorCode.INVALID_PARAMS
    # a notification (no id) gets no reply: the next line answered is id 9
    writer.write(b'{"jsonrpc":"2.0","method":"test.boom","params":{"kind":"rpc"}}\n')
    msg = await roundtrip(b'{"jsonrpc":"2.0","id":9,"method":"test.ok"}\n')
    assert msg == {"jsonrpc": "2.0", "id": 9, "result": {"ok": True}}
    writer.close()


async def test_requests_on_one_connection_run_concurrently(daemon):
    d, sock = daemon
    c = await connect(sock)
    order = []

    async def call(name, params):
        await c.call(name, params)
        order.append(name)

    await asyncio.gather(call("test.slow", {"s": 0.3}), call("test.whoami", {}))
    assert order == ["test.whoami", "test.slow"]
    await c.close()


# ---------------------------------------------------------------- events


async def test_events_seq_and_topics(daemon):
    d, sock = daemon
    got_all, got_layout = [], []
    c_all = await connect(sock, lambda t, s, data: got_all.append((t, s, data)))
    c_lay = await connect(sock, lambda t, s, data: got_layout.append((t, s, data)))
    c_none = await connect(sock, lambda t, s, data: pytest.fail("not subscribed"))
    await c_all.subscribe(["*"])
    await c_lay.subscribe(["layout.changed"])

    d.publish("needs_you.changed", {"count": 0, "entries": []})
    for _ in range(3):
        await c_all.call("layout.set", {"value": {}})
    d.publish("bot.activity", {"bot_id": "b", "status": "idle"})
    await asyncio.sleep(0.1)

    seqs = [s for _, s, _ in got_all]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs) == 5
    assert [t for t, _, _ in got_all] == [
        "needs_you.changed",
        "layout.changed",
        "layout.changed",
        "layout.changed",
        "bot.activity",
    ]
    assert [t for t, _, _ in got_layout] == ["layout.changed"] * 3
    assert [d_["layout"]["rev"] for _, _, d_ in got_layout] == [1, 2, 3]
    # the same seq numbers as the "*" subscriber saw
    assert [s for _, s, _ in got_layout] == seqs[1:4]

    await c_lay.call("system.unsubscribe", {"topics": ["layout.changed"]})
    await c_all.call("layout.set", {"value": {}})
    await asyncio.sleep(0.05)
    assert len(got_layout) == 3
    for c in (c_all, c_lay, c_none):
        await c.close()


async def test_prefix_subscription(daemon):
    d, sock = daemon
    got = []
    c = await connect(sock, lambda t, s, data: got.append(t))
    await c.subscribe(["bot.*"])
    d.publish("bot.activity", {"x": 1})
    d.publish("bot.item.changed", {"x": 1})
    d.publish("layout.changed", {"x": 1})
    await asyncio.sleep(0.05)
    assert got == ["bot.activity", "bot.item.changed"]
    await c.close()


async def test_slow_client_is_dropped_without_blocking(tmp_path, caplog):
    async with running_daemon(tmp_path, queue_max=16) as (d, sock):
        fast_got = []
        fast = await connect(sock, lambda t, s, data: fast_got.append(s))
        await fast.subscribe(["*"])
        # The slow client subscribes, then never reads again.
        reader, writer = await asyncio.open_unix_connection(str(sock))
        writer.write(
            b'{"jsonrpc":"2.0","id":1,"method":"system.subscribe","params":{"topics":["*"]}}\n'
        )
        await writer.drain()
        await asyncio.wait_for(reader.readline(), 2)
        assert len(d.connections) == 2

        big = {"blob": "x" * 65536}
        with caplog.at_level(logging.WARNING, logger="pepo"):
            for _ in range(200):
                d.publish("bot.activity", big)
                # the clients share this loop: give the fast one time to read
                await asyncio.sleep(0.005)
            for _ in patience():
                if len(d.connections) == 1:
                    break
                await asyncio.sleep(0.02)
        assert len(d.connections) == 1, "slow client should have been dropped"
        assert any("dropping conn" in r.getMessage() for r in caplog.records)
        # the daemon is still responsive and the fast client got everything
        assert (await fast.call("system.status"))["pid"] == os.getpid()
        for _ in patience():
            if len(fast_got) == 200:
                break
            await asyncio.sleep(0.02)
        assert len(fast_got) == 200
        writer.close()
        await fast.close()


# ---------------------------------------------------------------- stream takeover


class EchoAttach:
    """A dummy terminal.attach: says hello in its first synchronous step, then echoes."""

    def __init__(self):
        self.registered_before_first_await = False
        self.sizes = []

    async def handler(self, cc, p):
        async def run(reader, writer):
            # first synchronous step: the response line must already be in the writer buffer
            writer.write(encode(FRAME_DATA, b"snapshot"))
            self.registered_before_first_await = True
            while (f := await read_frame(reader)) is not None:
                kind, payload = f
                if kind == FRAME_EXIT:
                    break
                if kind == FRAME_RESIZE:
                    self.sizes.append(resize_payload(payload))
                    continue
                writer.write(encode(FRAME_DATA, payload.upper()))
                await writer.drain()

        await asyncio.sleep(0.05)  # let events race the response
        cc.daemon.publish("bot.activity", {"during": "handler"})
        return StreamTakeover(result={"ok": True, "cols": p.cols}, run=run)


async def test_stream_takeover(tmp_path):
    echo = EchoAttach()
    async with running_daemon(tmp_path, extra_handlers={"terminal.attach": echo.handler}) as (
        d,
        sock,
    ):
        conn = await AttachConnection.open("term_x", cols=100, rows=30, socket_path=sock)
        assert conn.result == {"ok": True, "cols": 100}
        assert await conn.read_frame() == (FRAME_DATA, b"snapshot")
        d.publish("bot.activity", {"after": "takeover"})  # must not leak into the frame stream
        await conn.send_input(b"hello")
        assert await asyncio.wait_for(conn.read_frame(), 2) == (FRAME_DATA, b"HELLO")
        await conn.resize(90, 20)
        await conn.send_input(b"again")
        assert await asyncio.wait_for(conn.read_frame(), 2) == (FRAME_DATA, b"AGAIN")
        assert echo.sizes == [(90, 20)]
        await conn.detach()
        for _ in patience():
            if not d.connections:
                break
            await asyncio.sleep(0.02)
        assert not d.connections
        assert echo.registered_before_first_await


async def test_takeover_with_subscribed_connection_skips_events(tmp_path):
    """Events queued before the response are flushed before it; none follow it."""
    echo = EchoAttach()
    async with running_daemon(tmp_path, extra_handlers={"terminal.attach": echo.handler}) as (
        d,
        sock,
    ):
        reader, writer = await asyncio.open_unix_connection(str(sock))
        for i, (m, p) in enumerate(
            [
                ("system.subscribe", {"topics": ["*"]}),
                ("terminal.attach", {"terminal_id": "t", "cols": 80, "rows": 24}),
            ],
            1,
        ):
            writer.write(
                json.dumps({"jsonrpc": "2.0", "id": i, "method": m, "params": p}).encode() + b"\n"
            )
        await writer.drain()
        lines = []
        while True:
            msg = json.loads(await asyncio.wait_for(reader.readline(), 2))
            lines.append(msg)
            if msg.get("id") == 2:
                break
        assert lines[0]["id"] == 1
        assert any(m.get("method") == "event" for m in lines[1:-1])
        d.publish("bot.activity", {"after": "takeover"})
        assert await asyncio.wait_for(read_frame(reader), 2) == (FRAME_DATA, b"snapshot")
        writer.write(encode(FRAME_DATA, b"x"))
        await writer.drain()
        assert await asyncio.wait_for(read_frame(reader), 2) == (FRAME_DATA, b"X")
        writer.write(encode(FRAME_EXIT))
        await writer.drain()
        assert await asyncio.wait_for(reader.read(), 2) == b""
        writer.close()


# ---------------------------------------------------------------- layout


async def test_layout_rev_conflict_over_socket(daemon):
    d, sock = daemon
    c = await connect(sock)
    st = await c.call("layout.get", {})
    assert st["key"] == "main" and st["rev"] == 0
    v = {"active_group": "wt1"}
    st = await c.call("layout.set", {"key": "main", "value": v, "if_rev": 0})
    assert st["rev"] == 1 and st["value"]["active_group"] == "wt1"
    with pytest.raises(RpcError) as e:
        await c.call("layout.set", {"key": "main", "value": {}, "if_rev": 0})
    assert e.value.code == ErrorCode.CONFLICT and e.value.data["rev"] == 1
    st = await c.call("layout.set", {"key": "main", "value": {}, "if_rev": 1})
    assert st["rev"] == 2
    assert (await c.call("layout.get", {"key": "main"}))["rev"] == 2
    assert [e["layout"]["rev"] for e in d.events_of("layout.changed")] == [1, 2]
    await c.close()


# ---------------------------------------------------------------- shutdown


async def test_system_shutdown(tmp_path):
    async with running_daemon(tmp_path) as (d, sock):
        _seed_callers(d.store)
        c = await connect(sock)
        await c.call(
            "system.hello", {"client": "agent", "caller": "chat:chat_1", "token": "tok-chat"}
        )
        with pytest.raises(RpcError) as e:
            await c.call("system.shutdown")
        assert e.value.code == ErrorCode.REFUSED
        await c.close()
        c = await connect(sock)
        assert await c.call("system.shutdown") == {"ok": True}
        await asyncio.wait_for(d.wait_stopped(), 5)
        assert not sock.exists()
        assert not d.paths.pidfile.exists()
        await c.close()


async def test_publish_from_another_thread(daemon):
    d, sock = daemon
    got = []
    c = await connect(sock, lambda t, s, data: got.append(data))
    await c.subscribe(["bot.activity"])
    await asyncio.to_thread(d.publish, "bot.activity", {"from": "thread"})
    for _ in patience():
        if got:
            break
        await asyncio.sleep(0.01)
    assert got == [{"from": "thread"}]
    await c.close()
