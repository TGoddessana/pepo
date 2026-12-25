"""Lane H TUI: the group-room view, the rooms in the sidebar, palette entries, and a snapshot of
a room with 3 members mid-chain. FakeClient with handlers added here (no daemon)."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from pepo.contracts.models import BotGroup, BotGroupMember, BotGroupMessage
from pepo.contracts.rpc import ErrorCode, RpcError, dump
from pepo.tui import ext
from pepo.tui.app import PepoApp
from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient, demo_data
from pepo.tui.plugins import groups as plugin
from pepo.tui.widgets.group_room import GroupRoomView, MemberRow, NewGroupScreen, RoomMessage
from pepo.tui.widgets.sidebar import Sidebar, SidebarItem
from tests.tui.view_host import ViewApp
from tests.waiting import patience

M = 60_000
BOTS = [
    {"id": f"bot-{n}", "name": n, "folder": n, "created_at": 1, "updated_at": 1}
    for n in ("scout", "reviewer", "digest")
]


def room(turns: dict[str, str] | None = None) -> BotGroup:
    turns = turns or {}
    return BotGroup(
        id="grp-release",
        name="release-room",
        members=[
            BotGroupMember(
                bot_id=b["id"], chat_session_id=f"chat-{b['name']}", turn=turns.get(b["id"], "idle")
            )
            for b in BOTS
        ],
        created_at=DEMO_NOW - 60 * M,
    )


def lines() -> list[BotGroupMessage]:
    return [
        BotGroupMessage(
            seq=1,
            group_id="grp-release",
            author="owner",
            text="@scout cut a hotfix for the rounding bug, then get it reviewed",
            mentions=["bot-scout"],
            at=DEMO_NOW - 16 * M,
        ),
        BotGroupMessage(
            seq=2,
            group_id="grp-release",
            author="bot",
            bot_id="bot-scout",
            text="PR #881 is up, checks green. @reviewer over to you.",
            mentions=["bot-reviewer"],
            at=DEMO_NOW - 3 * M,
        ),
        BotGroupMessage(
            seq=3,
            group_id="grp-release",
            author="owner",
            text="@digest add this to tomorrow's summary",
            mentions=["bot-digest"],
            at=DEMO_NOW - 1 * M,
        ),
    ]


class RoomClient(FakeClient):
    def __init__(self, turns: dict[str, str] | None = None) -> None:
        super().__init__(demo_data(), now_ms=DEMO_NOW)
        self.group = room(turns)
        self.messages = lines()
        self.handlers.update(
            {
                "bot.list": lambda p: {"bots": BOTS},
                "bot.group.list": lambda p: {"groups": [dump(self.group)]},
                "bot.group.members": self._members,
                "bot.group.post": self._post,
                "bot.group.stop": lambda p: {"ok": True},
                "bot.group.create": self._create,
            }
        )

    def _members(self, p: dict[str, Any]) -> dict[str, Any]:
        if p["group_id"] not in (self.group.id, self.group.name):
            raise RpcError(ErrorCode.NOT_FOUND, "no group")
        return {"group": dump(self.group), "messages": [dump(m) for m in self.messages]}

    def _post(self, p: dict[str, Any]) -> dict[str, Any]:
        if p["text"].startswith("@carol"):
            raise RpcError(ErrorCode.REFUSED, "A bot mentioned at the start is not in this group.")
        m = BotGroupMessage(
            seq=len(self.messages) + 1,
            group_id=self.group.id,
            author="owner",
            text=p["text"],
            at=DEMO_NOW,
        )
        self.messages.append(m)
        return {"message": dump(m), "woke": []}

    def _create(self, p: dict[str, Any]) -> dict[str, Any]:
        g = BotGroup(id="grp-new", name=p["name"], created_at=DEMO_NOW)
        return dump(g)


MID_CHAIN = {"bot-scout": "idle", "bot-reviewer": "working", "bot-digest": "reserved"}


@pytest.fixture(autouse=True)
def _plugins():
    ext.reset_for_tests()
    yield
    ext.reset_for_tests()


@pytest.fixture
def _utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


async def until(pilot, cond) -> None:
    for _ in patience():
        await pilot.pause()
        if cond():
            return
    raise AssertionError("condition not met")


def view_of(app) -> GroupRoomView:
    return app.query_one(GroupRoomView)


async def test_room_shows_lines_members_and_posts(_utc):
    client = RoomClient(MID_CHAIN)
    app = ViewApp("group-room", "grp-release", client=client, layout_key="main")
    async with app.run_test(size=(120, 30)) as pilot:
        await until(pilot, lambda: len(app.query(RoomMessage)) == 3)
        v = view_of(app)
        texts = [m.render().plain for m in app.query(RoomMessage)]
        assert texts[0].startswith("you") and "@scout cut a hotfix" in texts[0]
        assert "› to scout" in texts[0]
        assert texts[1].startswith("scout") and "› handed off to reviewer (mention)" in texts[1]
        assert {r.name_: r.turn for r in app.query(MemberRow)} == {
            "scout": "idle",
            "reviewer": "working",
            "digest": "reserved",
        }

        inp = app.query_one("#room-input")
        inp.focus()
        await pilot.press(*"@scout status?")
        await pilot.press("enter")
        await until(pilot, lambda: len(app.query(RoomMessage)) == 4)
        assert ("bot.group.post", {"group_id": "grp-release", "text": "@scout status?"}) in (
            client.calls
        )
        assert inp.value == ""

        # a refused post keeps the text and says why
        await pilot.press(*"@carol hi")
        await pilot.press("enter")
        await until(pilot, lambda: "not in this group" in str(app.query_one("#room-hint").render()))
        assert inp.value == "@carol hi"

        await pilot.press("ctrl+s")
        await until(pilot, lambda: "bot.group.stop" in client.methods_called())
        assert v.group_id == "grp-release"


async def test_room_follows_live_events(_utc):
    client = RoomClient()
    app = ViewApp("group-room", "grp-release", client=client, layout_key="main")
    async with app.run_test(size=(120, 30)) as pilot:
        await until(pilot, lambda: len(app.query(RoomMessage)) == 3)

        def turns() -> dict[str, str]:
            return {r.name_: r.turn for r in app.query(MemberRow)}

        # a member's chat starts a turn
        await app._on_event(
            "chat.event",
            1,
            {"event": {"chat_id": "chat-reviewer", "seq": 3, "kind": "turn_started", "at": 0}},
        )
        await pilot.pause()
        assert turns()["reviewer"] == "working"
        # its reply arrives as a room line with the new member snapshot (digest reserved)
        g = room({"bot-digest": "reserved"})
        reply = BotGroupMessage(
            seq=4,
            group_id=g.id,
            author="bot",
            bot_id="bot-reviewer",
            text="Two nits. @digest note them.",
            mentions=["bot-digest"],
            at=DEMO_NOW,
        )
        await app._on_event("bot.group.message", 2, {"message": dump(reply), "group": dump(g)})
        await pilot.pause()
        assert len(app.query(RoomMessage)) == 4
        assert turns() == {"scout": "idle", "reviewer": "idle", "digest": "reserved"}
        # another room's line is ignored
        other = dump(room())
        other["id"] = "grp-other"
        await app._on_event("bot.group.message", 3, {"message": dump(reply), "group": other})
        await pilot.pause()
        assert len(app.query(RoomMessage)) == 4


async def test_missing_room_says_so():
    client = RoomClient()
    app = ViewApp("group-room", "grp-gone", client=client, layout_key="main")
    async with app.run_test(size=(100, 20)) as pilot:
        await until(pilot, lambda: "gone" in str(app.query_one("#room-head").render()))


async def test_sidebar_section_lists_rooms_and_opens_one():
    client = RoomClient(MID_CHAIN)
    app = PepoApp(client=client, now=lambda: DEMO_NOW, attach=FakeAttachFactory())
    async with app.run_test(size=(200, 50)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        await pilot.pause()
        sb = app.query_one(Sidebar)
        rows = [i.render().plain.strip() for i in sb.list.children if isinstance(i, SidebarItem)]
        g = next(i for i, r in enumerate(rows) if "release-room" in r)  # under the bots
        assert rows[g].startswith("(3)") and rows[g].endswith("● working")

        await app.on_sidebar_selected(Sidebar.Selected("group", "grp-release", ""))
        await until(pilot, lambda: bool(app.query(GroupRoomView)))
        assert app.state.layout_value.active_group == "group-room:grp-release"

        # a live line updates the row (nobody busy any more)
        msg = lines()[0]
        await client.emit("bot.group.message", {"message": dump(msg), "group": dump(room())})
        await pilot.pause()
        rows = [i.render().plain.strip() for i in sb.list.children if isinstance(i, SidebarItem)]
        assert rows[g].endswith("group")

        # palette: the room and the new-room action
        items = plugin.palette_items(app)
        assert [i.key for i in items] == ["group:new", "group:grp-release"]

        # new room: modal -> bot.group.create -> the room opens
        await plugin.new_room(app)
        await until(pilot, lambda: isinstance(app.screen, NewGroupScreen))
        await pilot.press(*"triage")
        await pilot.press("tab")
        await pilot.press(*"scout, digest")
        await pilot.press("enter")
        await until(pilot, lambda: app.state.layout_value.active_group == "group-room:grp-new")
        assert (
            "bot.group.create",
            {"name": "triage", "bots": ["scout", "digest"], "reply_mode": "mentions"},
        ) in client.calls


async def test_new_room_modal_validates():
    client = RoomClient()
    app = ViewApp("group-room", "grp-release", client=client, layout_key="main")
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        app.push_screen(NewGroupScreen(client, ["scout"]))
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert "needs a name" in str(app.screen.query_one("#ng-error").render())
        await pilot.press(*"x")
        await pilot.press("enter")
        await pilot.pause()
        assert "at least one bot" in str(app.screen.query_one("#ng-error").render())
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, NewGroupScreen)


def test_group_room_mid_chain_snapshot(snap_compare, _utc):
    """A room with 3 members mid-chain: scout handed off to reviewer (working), digest reserved."""

    async def ready(pilot) -> None:
        await until(pilot, lambda: len(pilot.app.query(RoomMessage)) == 3)
        await pilot.pause()

    app = ViewApp(
        "group-room",
        "grp-release",
        client=RoomClient(MID_CHAIN),
        layout_key="main",
        now=lambda: DEMO_NOW,
    )
    assert snap_compare(app, terminal_size=(120, 30), run_before=ready)
