"""Lane F TUI: the BOTS sidebar section (rows, glyphs, live events, selection) and New bot."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from pepo.contracts.models import AgentSession, Bot, BotChat, NeedsYouEntry
from pepo.contracts.rpc import dump
from pepo.contracts.status import AgentListStatus, AgentState
from pepo.tui import ext
from pepo.tui.app import PepoApp
from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient, demo_data
from pepo.tui.plugins import bots as bots_plugin
from pepo.tui.widgets.bot_tree import BotsSection
from pepo.tui.widgets.sidebar import Sidebar, SidebarItem
from tests.waiting import patience

M = 60_000


def bot_data(now: int = DEMO_NOW) -> dict[str, Any]:
    scout = Bot(
        id="bot-scout",
        name="scout",
        folder="scout",
        model="sonnet",
        home_chat_id="bc-home",
        created_at=now - 300 * M,
        updated_at=now - 2 * M,
    )
    digest = Bot(
        id="bot-digest",
        name="digest",
        folder="digest",
        paused=True,
        created_at=now - 200 * M,
        updated_at=now - 60 * M,
    )
    chats = {
        "bot-scout": [
            BotChat(
                id="bc-home",
                bot_id="bot-scout",
                chat_session_id="cs-home",
                kind="home",
                title="Home Chat",
                created_at=now - 300 * M,
            ),
            BotChat(
                id="bc-pr",
                bot_id="bot-scout",
                chat_session_id="cs-pr",
                kind="chat",
                title="PR 881 review",
                created_at=now - 50 * M,
            ),
        ],
        "bot-digest": [],
    }
    worker = AgentSession(
        id="a-wk",
        agent="claude",
        mode="terminal",
        worktree_id="wt-round",
        parent_session_id="cs-home",
        state=AgentState.WORKING,
        list_status=AgentListStatus.WORKING,
        state_at=now - 4 * M,
        last_text="fixing rounding",
        created_at=now - 10 * M,
    )
    return {"bots": [scout, digest], "chats": chats, "worker": worker}


def bot_client(now: int = DEMO_NOW) -> FakeClient:
    client = FakeClient(demo_data(), now_ms=now)
    data = bot_data(now)
    bots = {b.id: b for b in data["bots"]}
    client.agents.append(data["worker"])
    client.bots = bots  # type: ignore[attr-defined]

    def get(p: dict[str, Any]) -> dict[str, Any]:
        b = next(x for x in bots.values() if p["bot"] in (x.id, x.name))
        chats = data["chats"][b.id]
        return {
            "bot": dump(b),
            "chats": [dump(c) for c in chats],
            "needs_you": 0,
            "working": 1 if b.id == "bot-scout" else 0,
            "chat_status": {"cs-home": "working"} if b.id == "bot-scout" else {},
        }

    def create(p: dict[str, Any]) -> dict[str, Any]:
        b = Bot(
            id=f"bot-{p['name']}",
            name=p["name"],
            folder=p["name"],
            agent=p.get("agent", "claude"),
            model=p.get("model"),
            permission_mode=p.get("permission_mode", "default"),
            created_at=now,
            updated_at=now,
        )
        bots[b.id] = b
        data["chats"][b.id] = []
        return dump(b)

    def chat_open(p: dict[str, Any]) -> dict[str, Any]:
        b = (
            bots[p["bot"]]
            if p["bot"] in bots
            else next(x for x in bots.values() if x.name == p["bot"])
        )
        bc = BotChat(
            id=f"bc-{b.name}",
            bot_id=b.id,
            chat_session_id=f"cs-{b.name}",
            kind="home",
            created_at=now,
        )
        if not data["chats"][b.id]:
            data["chats"][b.id].append(bc)
        bots[b.id] = b.model_copy(update={"home_chat_id": bc.id})
        chat = {"id": bc.chat_session_id, "cwd": "/b", "created_at": now, "updated_at": now}
        return {"bot_chat": dump(bc), "chat": chat}

    client.handlers["bot.list"] = lambda p: {"bots": [dump(b) for b in bots.values()]}
    client.handlers["bot.get"] = get
    client.handlers["bot.create"] = create
    client.handlers["bot.chat.open"] = chat_open
    return client


@pytest.fixture
def plugin():
    ext.reset_for_tests()
    ext.REGISTRY.loaded = True  # only this lane's plugin
    bots_plugin.register()
    yield
    ext.reset_for_tests()


def texts(app: PepoApp) -> list[str]:
    items = [c for c in app.query_one(Sidebar).list.children if isinstance(c, SidebarItem)]
    return [i.render().plain.rstrip() for i in items if i.spec.kind != "space"]


def section(app: PepoApp) -> BotsSection:
    sec = bots_plugin.section_of(app)
    assert sec is not None
    return sec


# ------------------------------------------------------------------------------ section unit


async def test_section_rows_glyphs_and_workers():
    sec = BotsSection()
    await sec.load(bot_client())
    rows = sec.rows(DEMO_NOW)
    assert [r.key for r in rows] == ["sec:bots", "bot:bot-scout", "bot:bot-digest"]
    assert rows[0].lines[0][0].plain == "+_+ BOTS 2" and rows[0].add
    scout, digest = rows[1].lines[0], rows[2].lines[0]
    assert scout[0].plain.startswith("(^_^) scout") and scout[1].plain == "working"
    assert digest[0].plain.startswith("(-_-) digest") and digest[1].plain == "paused"
    sec.expanded.add("bot-scout")
    rows = sec.rows(DEMO_NOW)
    keys = [r.key for r in rows]
    assert keys == [
        "sec:bots",
        "bot:bot-scout",
        "bc:bc-home",
        "bw:a-wk",
        "bc:bc-pr",
        "new-chat:bot-scout",
        "bot:bot-digest",
    ]
    plain = {r.key: r.lines[0][0].plain for r in rows}
    assert plain["bc:bc-home"].strip().startswith("● Home Chat")
    assert plain["bw:a-wk"].startswith("    › ● claude · fixing rounding")
    assert plain["bc:bc-pr"].strip() == "○ PR 881 review"


async def test_section_live_events():
    sec = BotsSection()
    await sec.load(bot_client())
    scout = sec.bots["bot-scout"]
    # turn ends in the Home Chat, worker finishes -> idle
    assert sec.apply_event("chat.event", {"event": {"chat_id": "cs-home", "kind": "turn_finished"}})
    worker = sec.agents["a-wk"].model_copy(
        update={"state": AgentState.DONE, "list_status": AgentListStatus.DONE}
    )
    assert sec.apply_event("agent.status", {"agent": dump(worker)})
    assert sec.bot_look(scout)[0].glyph == "○"
    # needs you wins over everything, counted from entries with the bot's id
    entry = NeedsYouEntry(key="item:1", kind="item", ref="1", title="?", bot_id=scout.id, at=0)
    assert sec.apply_event("needs_you.changed", {"count": 1, "entries": [dump(entry)]})
    look, n = sec.bot_look(scout)
    assert (look.glyph, n) == ("?", 1)
    assert sec.rows(DEMO_NOW)[1].lines[0][1].plain == "needs you"
    # bot.activity marks a chat working and shows its text under the bot
    sec.apply_event("needs_you.changed", {"count": 0, "entries": []})
    sec.apply_event(
        "bot.activity",
        {"bot_id": scout.id, "bot_chat_id": "bc-pr", "status": "working", "text": "Replying…"},
    )
    row = sec.rows(DEMO_NOW)[1]
    assert (
        row.lines[0][0].plain.startswith("(^_^) scout")
        and row.lines[1][0].plain == "      Replying…"
    )
    # a new bot arrives with its chats; a removed one goes
    nova = Bot(id="bot-nova", name="nova", folder="nova", created_at=DEMO_NOW, updated_at=DEMO_NOW)
    sec.apply_event("bot.changed", {"bot": dump(nova), "chats": []})
    sec.apply_event("bot.changed", {"bot": dump(sec.bots["bot-digest"]), "removed": True})
    assert [b.name for b in sec.sorted_bots()] == ["scout", "nova"]
    # events for chats that are not a bot's are ignored
    assert not sec.apply_event(
        "chat.event", {"event": {"chat_id": "other", "kind": "turn_started"}}
    )


async def test_section_without_bots_lane():
    sec = BotsSection()
    await sec.load(FakeClient(demo_data(), now_ms=DEMO_NOW))  # no bot.* methods
    rows = sec.rows(DEMO_NOW)
    assert [r.kind for r in rows] == ["bots-header", "bot-new"]
    assert rows[1].lines[0][0].plain == "+ New bot"


# ------------------------------------------------------------------------------- in the app


async def test_select_bot_opens_home_chat_and_expands(plugin):
    client = bot_client()
    app = PepoApp(client=client, now=lambda: DEMO_NOW, attach=FakeAttachFactory())
    async with app.run_test(size=(200, 50)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        await pilot.pause()
        rows = texts(app)
        assert rows[0].strip().startswith("Search")
        assert rows[1].startswith("  +_+ BOTS 2") and rows[1].endswith(" +")
        assert rows[2].startswith("› (^_^) scout") and rows[3].startswith("› (-_-) digest")

        await app.on_sidebar_selected(Sidebar.Selected("bot", "bot-scout", ""))
        await pilot.pause()
        g = app.state.group()
        assert g is not None and g.id == "bot-chat:cs-home"
        assert g.tabs[0].kind == "bot-chat" and g.tabs[0].title == "scout"
        rows = texts(app)
        assert any("Home Chat" in r for r in rows), rows
        assert any("› ● claude" in r for r in rows), rows

        await app.on_sidebar_selected(Sidebar.Selected("bot-chat", "bc-pr", ""))
        await pilot.pause()
        assert app.state.group().tabs[0].title == "scout · PR 881 review"

        # live: the daemon says digest was resumed and got a Home Chat
        digest = client.bots["bot-digest"].model_copy(update={"paused": False})
        await client.emit("bot.changed", {"bot": dump(digest), "chats": []})
        await pilot.pause()
        assert not any("paused" in r for r in texts(app))


async def test_select_bot_without_home_chat_creates_it(plugin):
    client = bot_client()
    app = PepoApp(client=client, now=lambda: DEMO_NOW, attach=FakeAttachFactory())
    async with app.run_test(size=(200, 50)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        await app.on_sidebar_selected(Sidebar.Selected("bot", "bot-digest", ""))
        for _ in patience():
            await pilot.pause()
            if app.state.group() is not None:
                break
        assert ("bot.chat.open", {"bot": "bot-digest"}) in client.calls
        assert app.state.group().id == "bot-chat:cs-digest"


# ---------------------------------------------------------------------------------- snapshot


@pytest.fixture
def _utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_bots_sidebar_snapshot(snap_compare, plugin, _utc):
    """2 bots: scout working with its Home Chat, a worker indented under it and a second chat;
    digest paused. A 120-col window: sidebar and tabs, the panel folded away."""

    async def run_before(pilot) -> None:
        app: PepoApp = pilot.app
        await asyncio.wait_for(app.loaded.wait(), 5)
        section(app).expanded.add("bot-scout")
        await app.query_one(Sidebar).sync(app.state, app.now())
        await pilot.pause()

    app = PepoApp(client=bot_client(), now=lambda: DEMO_NOW, attach=FakeAttachFactory())
    assert snap_compare(app, terminal_size=(120, 30), run_before=run_before)


async def test_select_holds_its_background_task_until_it_ends():
    """on_select starts the Home Chat open in the background; the loop only keeps a weak reference
    to a task, so the section must hold it until it ends."""
    from pepo.tui.widgets import bot_tree

    gate = asyncio.Event()

    async def work() -> None:
        await gate.wait()

    sec = BotsSection()
    sec._later(work())
    held = [t for t in bot_tree._PENDING if not t.done()]
    assert len(held) == 1
    gate.set()
    await asyncio.wait_for(held[0], 1)
    await asyncio.sleep(0)
    assert held[0] not in bot_tree._PENDING
