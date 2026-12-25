"""Lane N TUI: the access view (a / d), SUGGESTIONS in the Home panel (start, dismiss, look now),
Needs you access rows opening the view, and the New bot template picker. FakeClient only."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from textual.pilot import WaitForScreenTimeout

from pepo.contracts.connectors import AccessRequest, Person, Place, Suggestion
from pepo.contracts.models import NeedsYouEntry
from pepo.contracts.rpc import ErrorCode, RpcError, dump
from pepo.tui import ext
from pepo.tui.app import PepoApp
from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient
from pepo.tui.plugins import bots as bots_plugin
from pepo.tui.plugins import items as items_plugin
from pepo.tui.plugins import people as people_plugin
from pepo.tui.widgets.access import AccessView
from pepo.tui.widgets.suggestions import SuggestionsSection
from tests.tui.test_bots import bot_client
from tests.tui.view_host import ViewApp
from tests.waiting import patience

M = 60_000


@pytest.fixture
def plugin():
    ext.reset_for_tests()
    ext.REGISTRY.loaded = True
    items_plugin.register()
    people_plugin.register()
    bots_plugin.register()
    yield
    ext.reset_for_tests()


def access_request(status: str = "pending") -> AccessRequest:
    return AccessRequest(
        id="acc_1",
        bot_id="bot-scout",
        connector_id="conn_1",
        person=Person(kind="slack", id="U123", name="Maya"),
        place=Place(
            connector_id="conn_1", kind="slack", workspace="T1", channel="C9", label="#eng"
        ),
        text="Can you look at the payment bug?",
        status=status,  # type: ignore[arg-type]
        count=2,
        created_at=DEMO_NOW - 20 * M,
        updated_at=DEMO_NOW - 5 * M,
    )


def people_client() -> FakeClient:
    client = bot_client()
    state: dict[str, Any] = {"req": access_request()}

    def decide(status: str) -> Any:
        def fn(p: dict[str, Any]) -> Any:
            if state["req"].status != "pending":
                raise RpcError(ErrorCode.BAD_STATE, "that request was already approved")
            state["req"] = state["req"].model_copy(update={"status": status})
            return dump(state["req"])

        return fn

    client.handlers["bot.access.list"] = lambda p: {"requests": [dump(state["req"])]}
    client.handlers["bot.access.approve"] = decide("approved")
    client.handlers["bot.access.deny"] = decide("denied")
    sugs = [
        Suggestion(
            id=f"sug_{i}",
            bot_id="bot-scout",
            title=f"Suggestion number {i}",
            why="because",
            ask=f"do thing {i}",
            created_at=DEMO_NOW - i * M,
        )
        for i in range(1, 5)
    ]
    client.suggestions = sugs  # type: ignore[attr-defined]
    client.handlers["bot.suggestion.list"] = lambda p: {
        "suggestions": [dump(s) for s in client.suggestions],  # type: ignore[attr-defined]
        "looked_at": {},
    }
    client.handlers["bot.suggestion.start"] = lambda p: {"ok": True}
    client.handlers["bot.suggestion.dismiss"] = lambda p: {"ok": True}
    client.handlers["bot.look-around.run"] = lambda p: {"ok": True}
    return client


async def settle(pilot, check) -> None:
    for _ in patience(75):
        try:
            await pilot.pause(0.05)
        except WaitForScreenTimeout:
            # Textual's own 30 s wait for every widget: it never ends when a widget is removed
            # while it is being waited for. A screen that is really stuck times out again here.
            continue
        if check():
            return
    raise AssertionError("not reached")


# ---------------------------------------------------------------------------------- access


async def test_access_view_shows_the_request_and_approves(plugin):
    client = people_client()
    app = ViewApp("access", "acc_1", client=client, now=lambda: DEMO_NOW)
    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot, lambda: app.query(AccessView) and app.query_one(AccessView).req)
        view = app.query_one(AccessView)
        text = "\n".join(str(w.render()) for w in view.query("Static"))
        assert "Maya asked scout for access" in text
        assert "slack:U123" in text and "in #eng on Slack" in text and "asked 2 times" in text
        assert "Can you look at the payment bug?" in text and "Waiting for you" in text
        assert "They'll act as you on this computer." in text
        assert [w.action for w in view.query(".-shown")] == ["approve", "deny"]
        await pilot.press("a")
        await settle(pilot, lambda: ("bot.access.approve", {"request_id": "acc_1"}) in client.calls)
        await settle(pilot, lambda: "Let in" in str(view.query_one("#acc-status").render()))
        assert not view.query(".-shown")
        await pilot.press("d")  # decided: keys do nothing
        await pilot.pause(0.1)
        assert "bot.access.deny" not in client.methods_called()


async def test_access_view_denies_and_follows_pushed_changes(plugin):
    client = people_client()
    app = ViewApp("access", "acc_1", client=client, now=lambda: DEMO_NOW)
    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot, lambda: app.query(AccessView) and app.query_one(AccessView).req)
        view = app.query_one(AccessView)
        await pilot.press("d")
        await settle(pilot, lambda: "Turned down" in str(view.query_one("#acc-status").render()))
        changed = access_request("approved")
        await app._on_event("bot.access.changed", 1, {"request": dump(changed)})  # host push
        await pilot.pause(0.1)
        assert "Let in" in str(view.query_one("#acc-status").render())


async def test_needs_you_access_row_opens_the_access_view(plugin):
    client = people_client()
    client.needs_you = [
        NeedsYouEntry(
            key="access:acc_1",
            kind="access",
            ref="acc_1",
            title="Maya asked scout for access",
            source="Slack",
            bot_id="bot-scout",
            at=DEMO_NOW - 5 * M,
        )
    ]
    app = PepoApp(client=client, now=lambda: DEMO_NOW, attach=FakeAttachFactory())
    async with app.run_test(size=(160, 45)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        await settle(pilot, lambda: app.query("#bot-home"))
        home = app.query_one("#bot-home")
        await settle(pilot, lambda: "n:access:acc_1" in home.refs)
        await home.open_ref("n:access:acc_1")
        await settle(pilot, lambda: app.state.layout_value.active_group == "access:acc_1")
        await settle(pilot, lambda: app.query(AccessView))


# ---------------------------------------------------------------------------------- suggestions


def home_rows(app) -> list[str]:
    from pepo.tui.widgets.bot_home import HomeList

    ol = app.query_one(HomeList)
    return [str(ol.get_option_at_index(i).prompt).rstrip() for i in range(ol.option_count)]


async def test_section_rows_and_events():
    sec = SuggestionsSection()
    client = people_client()
    await sec.load(client)
    rows = sec.rows(DEMO_NOW, 60)
    assert [r.id for r in rows] == ["s:sug_1", "s:sug_2", "s:sug_3", "more", "keys"]
    assert "Suggestion number 1" in str(rows[0].prompt) and "scout · 1m" in str(rows[0].prompt)
    assert "1 more" in str(rows[3].prompt) and rows[3].disabled
    assert sec.count() == 4
    done = client.suggestions[0].model_copy(update={"status": "started"})  # type: ignore[attr-defined]
    assert sec.apply_event("bot.suggestion.changed", {"suggestion": dump(done)})
    assert sec.count() == 3
    gone = client.suggestions[1]  # type: ignore[attr-defined]
    assert sec.apply_event("bot.suggestion.changed", {"suggestion": dump(gone), "removed": True})
    assert [r.id for r in sec.rows(DEMO_NOW, 60)][:2] == ["s:sug_3", "s:sug_4"]


async def test_empty_section_offers_look_now_per_bot():
    sec = SuggestionsSection()
    client = people_client()
    client.suggestions = []  # type: ignore[attr-defined]
    await sec.load(client)
    rows = sec.rows(DEMO_NOW, 60)
    # digest is paused: only scout looks around
    assert [r.id for r in rows] == ["b:bot-scout"]
    assert "scout: look now" in str(rows[0].prompt) and "no look yet" in str(rows[0].prompt)
    empty = SuggestionsSection()
    assert [r.prompt.plain for r in empty.rows(DEMO_NOW, 60)] == ["Suggestions arrive later."]


async def test_home_suggestions_keys_start_dismiss_and_look(plugin):
    client = people_client()
    app = PepoApp(client=client, now=lambda: DEMO_NOW, attach=FakeAttachFactory())
    async with app.run_test(size=(160, 45)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        await settle(pilot, lambda: app.query("#bot-home"))
        home = app.query_one("#bot-home")
        await settle(pilot, lambda: "s:suggestions:s:sug_1" in home.refs)
        text = "\n".join(home_rows(app))
        assert "SUGGESTIONS" in text and "Suggestion number 3" in text
        assert "Suggestion number 4" not in text and "1 more" in text
        from pepo.tui.widgets.bot_home import HomeList

        ol = app.query_one(HomeList)
        ol.focus()
        ol.highlighted = ol.get_option_index("s:suggestions:s:sug_2")
        await pilot.press("d")
        await settle(pilot, lambda: ("bot.suggestion.dismiss", {"id": "sug_2"}) in client.calls)
        await pilot.press("s")
        await settle(pilot, lambda: ("bot.suggestion.start", {"id": "sug_2"}) in client.calls)
        await pilot.press("l")
        await settle(pilot, lambda: ("bot.look-around.run", {"bot": "bot-scout"}) in client.calls)
        await pilot.press("enter")
        await settle(
            pilot,
            lambda: [c for c in client.calls if c == ("bot.suggestion.start", {"id": "sug_2"})][1:],
        )
        # the daemon says it was dismissed: the row goes
        gone = client.suggestions[1].model_copy(update={"status": "dismissed"})  # type: ignore[attr-defined]
        await client.emit("bot.suggestion.changed", {"suggestion": dump(gone)})
        await pilot.pause(0.1)
        assert "Suggestion number 2" not in "\n".join(home_rows(app))
        assert "Suggestion number 4" in "\n".join(home_rows(app))
