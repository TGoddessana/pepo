"""Lane M: the Linear connector against tests/fakes/linear.py."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest

from pepo.bots.core_testing import FakeChatService
from pepo.connectors.linear import LinearConnector, make
from pepo.contracts.connectors import ConnectorConfig, ConnectorPostError, Place
from pepo.contracts.ids import now_ms
from pepo.contracts.testing import FakeDaemon
from tests.connectors_github.fake_ctx import FakeContext, MemoryTokens, SqlContext, make_config
from tests.fakes.linear import FakeLinear
from tests.waiting import patience

KEY = "lin_api_" + "Q7w8E9r0T1" * 4
CID = "conn_linear000001"


@pytest.fixture
async def lin(monkeypatch):
    async with FakeLinear(api_key=KEY) as fake:
        for k, v in fake.env().items():
            monkeypatch.setenv(k, v)
        yield fake


def new_ctx(lin: FakeLinear, settings: dict | None = None, key: str | None = KEY) -> FakeContext:
    tokens = MemoryTokens({(CID, "api_key"): key} if key else {})
    return FakeContext(
        config=make_config("linear", settings or {"team_keys": ["ENG"]}, id=CID),
        tokens=tokens,
        base=lin.url,
    )


@pytest.fixture
def ctx(lin):
    return new_ctx(lin)


@pytest.fixture
async def conn(ctx):
    c = LinearConnector(ctx)
    yield c
    await c.stop()


def place_of(issue: dict) -> Place:
    return Place(connector_id=CID, kind="linear", workspace="org-acme", channel=issue["id"],
                 label=issue["identifier"])  # fmt: skip


async def test_viewer_learned_and_check(lin, ctx, conn):
    assert isinstance(make(ctx), LinearConnector)
    await conn.poll_once()
    assert ctx.learned == {"viewer_id": "user-owner", "org_id": "org-acme",
                           "owner_id": "user-owner"}  # fmt: skip
    st = await conn.check()
    assert st.state == "connected" and st.has_tokens


async def test_label_pickup_sweep_and_live(lin, ctx, conn):
    old = lin.add_issue("ENG", "Old bug", "Steps", creator="maya")
    lin.add_label(old, "bot:scout", actor="lee")
    done = lin.add_issue("ENG", "Done", creator="maya", state=("Done", "completed"))
    lin.add_label(done, "bot:scout", actor="lee")
    other_team = lin.add_issue("OPS", "Elsewhere", creator="maya")
    lin.add_label(other_team, "bot:scout", actor="lee")
    await conn.poll_once()
    assert [(m.place.label, m.person.name, m.text) for m in ctx.delivered] == [
        ("ENG-1", "lee", "Old bug\n\nSteps")
    ]
    assert ctx.delivered[0].place.workspace == "org-acme"
    assert ctx.events == []

    fresh = lin.add_issue("ENG", "New one", creator="kim")
    lin.add_label(fresh, "Bot:Scout", actor="kim")
    await conn.poll_once()
    assert [m.place.label for m in ctx.delivered] == ["ENG-1", "ENG-3"]
    assert ctx.delivered[1].person.id == "user-kim"
    assert ctx.event_kinds() == ["issue_created", "labeled"]
    await conn.poll_once()
    assert len(ctx.delivered) == 2


async def test_mentions_owned_threads_and_events(lin, ctx, conn):
    issue = lin.add_issue("ENG", "Bug", creator="maya")
    await conn.poll_once()
    lin.add_comment(issue, "@scout can you look?", user="maya")
    lin.add_comment(issue, "cc @scout-bot", user="lee")  # a different handle
    lin.add_comment(issue, "from an integration @scout", user=None)
    lin.move(issue, "In Progress", actor="lee")
    lin.assign(issue, "owner", actor="lee")
    created = lin.add_issue("ENG", "Help", "hey @scout, it crashes", creator="kim")
    await conn.poll_once()
    assert [(m.place.label, m.text, m.mentioned) for m in ctx.delivered] == [
        ("ENG-2", "Help\n\nhey @scout, it crashes", True),
        ("ENG-1", "@scout can you look?", True),
    ]
    kinds = ctx.event_kinds()
    assert kinds == ["issue_moved", "assigned", "issue_created", "mentioned", "mentioned"]
    moved = ctx.events[0]
    assert moved.data["from_state"] == "Todo" and moved.data["to_state"] == "In Progress"
    assert moved.data["issue"] == "ENG-1" and moved.source == "linear"
    assert ctx.events[1].data["to_owner"] is True

    ctx.owned.add(place_of(issue).key)
    lin.add_comment(issue, "logs attached", user="maya")
    lin.add_comment(created, "not owned, no mention", user="maya")
    await conn.poll_once()
    assert [(m.text, m.mentioned) for m in ctx.delivered[2:]] == [("logs attached", False)]


async def test_own_comment_loop_and_asked_by(lin, ctx, conn):
    issue = lin.add_issue("ENG", "Bug", creator="maya")
    await conn.poll_once()
    ctx.owned.add(place_of(issue).key)
    lin.add_comment(issue, "@scout please fix", user="maya")
    await conn.poll_once()
    cid = await conn.post(place_of(issue), "Fixed. @scout out.")
    assert lin.posted() == [
        {"issue": "ENG-1", "body": "Fixed. @scout out.\n\nasked by maya via Scout", "id": cid}
    ]
    await conn.poll_once()
    assert len(ctx.delivered) == 1  # pepo's own comment is not delivered back
    lin.add_comment(issue, "@scout and the docs", user="owner")  # the owner by hand
    await conn.poll_once()
    assert ctx.delivered[-1].person.id == "user-owner" and len(ctx.delivered) == 2
    assert all(e.person is None or e.person.id != "user-owner" for e in ctx.events)
    await conn.post(place_of(issue), "Done.")
    assert lin.posted()[-1]["body"] == "Done."
    await conn.notice(place_of(issue), ctx.delivered[0].person, "Ask my owner.")
    assert lin.posted()[-1]["body"] == "@maya Ask my owner."


async def test_cursor_across_restart_on_a_daemon(lin, tmp_path):
    d = FakeDaemon.open(tmp_path)
    d.register_service("chat", FakeChatService(d))
    await d.setup_modules("bots")
    bot = await d.invoke("bot.create", {"name": "Scout"})
    t = now_ms()
    cfg = ConnectorConfig(id=CID, bot_id=bot.id, kind="linear",
                          settings={"team_keys": ["ENG"]}, created_at=t, updated_at=t)  # fmt: skip
    with d.store.tx() as c:
        c.execute("INSERT INTO connectors(id,bot_id,kind,settings,created_at,updated_at) "
                  "VALUES(?,?,?,?,?,?)", (CID, bot.id, "linear", json.dumps(cfg.settings), t, t))  # fmt: skip

    def ctx() -> SqlContext:
        return SqlContext(config=cfg.model_copy(deep=True), conn=d.store.conn, base=lin.url,
                          bot_name=bot.name, tokens=MemoryTokens({(CID, "api_key"): KEY}))  # fmt: skip

    issue = lin.add_issue("ENG", "Bug", creator="maya")
    a = ctx()
    c1 = make(a)
    await c1.poll_once()
    lin.add_comment(issue, "@scout one", user="maya")
    await c1.poll_once()
    await c1.stop()
    lin.add_comment(issue, "@scout two", user="lee")
    lin.add_label(issue, "bot:scout", actor="lee")
    b = ctx()
    c2 = make(b)
    await c2.poll_once()
    await c2.stop()
    assert [m.text for m in a.delivered] == ["@scout one"]
    assert [(m.message_id.split(":")[0], m.person.name) for m in b.delivered] == [
        ("labeled", "lee"),
        (lin.comments[1]["id"], "lee"),
    ]
    d.store.conn.close()


async def test_missing_key_and_bad_key(lin):
    ctx = new_ctx(lin, key=None)
    c = LinearConnector(ctx)
    st = await c.check()
    assert st.state == "needs_token" and not st.has_tokens
    bad = new_ctx(lin, key="lin_api_" + "w" * 40)
    c2 = LinearConnector(bad)
    st = await c2.check()
    assert st.state == "needs_token" and "refused the API key" in (st.detail or "")
    await c2.stop()


async def test_error_mapping_and_rate_limit_status(lin, ctx, conn, monkeypatch):
    monkeypatch.setenv("PEPO_CONNECTOR_POLL_S", "0.05")
    lin.fail_next("Viewer", 400, "RATELIMITED", "Rate limit exceeded")
    await conn.start()
    for _ in patience():
        if ctx.state == "error":
            break
        await asyncio.sleep(0.05)
    assert "rate limit" in (ctx.statuses[-1][1] or "").lower()
    assert "retrying in 60s" in (ctx.statuses[-1][1] or "")
    await conn.stop()
    assert ctx.state == "off"

    issue = lin.add_issue("ENG", "Bug")
    gone = Place(connector_id=CID, kind="linear", channel="iss-missing")
    with pytest.raises(ConnectorPostError) as e:
        await conn.post(gone, "hi")
    assert e.value.retryable is False
    lin.fail_next("CommentCreate", 429, "RATELIMITED")
    with pytest.raises(ConnectorPostError) as e:
        await conn.post(place_of(issue), "hi")
    assert e.value.retryable is True


async def test_run_loop_needs_token_then_connects(lin, monkeypatch):
    monkeypatch.setenv("PEPO_CONNECTOR_POLL_S", "0.05")
    ctx = new_ctx(lin, key=None)
    c = LinearConnector(ctx)
    await c.start()
    for _ in patience():
        if ctx.state == "needs_token":
            break
        await asyncio.sleep(0.02)
    assert ctx.state == "needs_token"
    ctx.tokens.set(CID, "api_key", KEY)  # `pepo connectors set-token` while it runs
    c.poke()
    for _ in patience():
        if ctx.state == "connected":
            break
        await asyncio.sleep(0.05)
    await c.stop()
    assert ("connected", "polling every 0.05s") in ctx.statuses


async def test_key_never_logged(lin, ctx, conn, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("PEPO_CONNECTOR_POLL_S", "0.05")
    lin.fail_next("Viewer", 500, "INTERNAL", f"boom with key {KEY}")
    await conn.start()
    for _ in patience():
        if ctx.state == "error":
            break
        await asyncio.sleep(0.05)
    await conn.stop()
    lin.fail_next("CommentCreate", 500, "INTERNAL", f"echo Authorization: {KEY}")
    issue = lin.add_issue("ENG", "Bug")
    with pytest.raises(ConnectorPostError) as e:
        await conn.post(place_of(issue), "hi")
    blob = caplog.text + repr(ctx.statuses) + str(e.value) + repr(conn._client)
    assert KEY not in blob and "***" in blob


async def test_pagination(lin, ctx, conn):
    lin.page_size = 2
    await conn.poll_once()
    issue = lin.add_issue("ENG", "Bug")
    for i in range(5):
        lin.add_comment(issue, f"@scout {i}", user="maya")
    await conn.poll_once()
    assert [m.text for m in ctx.delivered] == [f"@scout {i}" for i in range(5)]


async def test_new_issue_with_label_and_mention_is_delivered_once(lin, ctx, conn):
    await conn.poll_once()
    issue = lin.add_issue("ENG", "Crash", "@scout please look", creator="maya")
    lin.add_label(issue, "bot:scout", actor="maya")
    await conn.poll_once()
    await conn.poll_once()
    assert [m.place.label for m in ctx.delivered] == ["ENG-1"]
