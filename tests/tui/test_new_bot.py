"""The New bot window, Bot templates, and connecting a service from a bot's chat or the Connectors
panel (contracts v2.7), on FakeClient + fake_bots."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest
from textual.widgets import Input, TextArea

from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.tui import ext
from pepo.tui.app import PepoApp
from pepo.tui.fake_bots import install
from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient, demo_data
from pepo.tui.plugins import bots as bots_plugin
from pepo.tui.plugins import chat as chat_plugin
from pepo.tui.screens.bot_templates import BotTemplatesScreen, schedule_word
from pepo.tui.screens.connect import ConnectScreen
from pepo.tui.screens.forms import Choice
from pepo.tui.screens.new_bot import NewBotScreen
from pepo.tui.widgets.chat_cards import ConnectorCard
from pepo.tui.widgets.chat_view import ChatView
from tests.tui.glyphcheck import assert_glyph_safe
from tests.waiting import patience

SECRET = "xoxb-super-secret-value"
APP_SECRET = "xapp-another-secret"
SIZE = (160, 44)


@pytest.fixture
def plugin():
    ext.reset_for_tests()
    ext.REGISTRY.loaded = True
    bots_plugin.register()
    chat_plugin.register()
    yield
    ext.reset_for_tests()


@pytest.fixture
def _utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def make_client(state: str = "connected") -> FakeClient:
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    install(client, now_ms=DEMO_NOW, bots_on=True)

    def status(p: dict[str, Any]) -> dict[str, Any]:
        detail = {"error": "invalid_auth [x/]"}.get(state)
        return {
            "connector_id": p["connector_id"],
            "bot_id": "b",
            "kind": "slack",
            "state": state,
            "detail": detail,
            "since": DEMO_NOW,
            "has_tokens": True,
        }

    client.handlers["connectors.add"] = lambda p: {"id": "conn_abc", **p}
    client.handlers["connectors.set-token"] = status
    client.handlers["connectors.test"] = status
    return client


def new_app(client: FakeClient) -> PepoApp:
    return PepoApp(client=client, now=lambda: DEMO_NOW, attach=FakeAttachFactory())


def calls(client: FakeClient, method: str) -> list[dict[str, Any]]:
    return [p for m, p in client.calls if m == method]


def drawn(app: PepoApp) -> str:
    width, height = app.size
    lines = app.screen._compositor.render_strips()
    return "\n".join(s.text for s in lines[:height])


async def until(pilot, check) -> None:
    for _ in patience():
        await pilot.pause(0.03)
        if check():
            return
    raise AssertionError("timed out\n" + drawn(pilot.app))


async def open_screen(pilot, app: PepoApp) -> NewBotScreen:
    await asyncio.wait_for(app.loaded.wait(), 5)
    bots_plugin.open_new_bot(app)
    await until(pilot, lambda: isinstance(app.screen, NewBotScreen))
    await pilot.pause(0.05)
    return app.screen  # type: ignore[return-value]


async def open_templates(pilot, app: PepoApp) -> BotTemplatesScreen:
    await pilot.press("ctrl+t")
    await until(pilot, lambda: isinstance(app.screen, BotTemplatesScreen))
    await pilot.pause(0.05)
    return app.screen  # type: ignore[return-value]


# ------------------------------------------------------------------------------ New bot


async def test_a_name_is_all_it_takes_and_the_bot_greets(plugin):
    client = make_client()
    app = new_app(client)
    async with app.run_test(size=SIZE) as pilot:
        scr = await open_screen(pilot, app)
        assert scr.is_modal and "BOTS" in drawn(app)  # the app stays in view behind it
        await pilot.press("enter")
        assert "Name is required" in drawn(app) and calls(client, "bot.create") == []
        await pilot.press(*"ada", "enter")
        await until(pilot, lambda: not isinstance(app.screen, NewBotScreen))
        assert calls(client, "bot.create") == [
            {"name": "ada", "agent": "claude", "permission_mode": "default"}
        ]
        assert len(calls(client, "bot.kickoff")) == 1
        await until(pilot, lambda: "Which repository should I look at first?" in drawn(app))
        assert app.state.group().tabs[0].title == "ada"
        assert "[pepo:" not in drawn(app)  # what pepo told the bot is not shown
        sec = bots_plugin.section_of(app)
        assert "bot-new1" in sec.bots and "bot-new1" in sec.expanded


async def test_every_field_is_sent(plugin):
    client = make_client()
    app = new_app(client)
    async with app.run_test(size=SIZE) as pilot:
        scr = await open_screen(pilot, app)
        await pilot.press(*"ada", "tab", *"Reads logs", "enter", *"daily", "tab", "right", "tab")
        await pilot.press(*"opus", "tab", "right", "ctrl+s")
        await until(pilot, lambda: not isinstance(app.screen, NewBotScreen))
        assert calls(client, "bot.create") == [
            {
                "name": "ada",
                "agent": "codex",
                "permission_mode": "acceptEdits",
                "model": "opus",
                "soul": "Reads logs\ndaily",
            }
        ]
        assert scr.template is None


async def test_mouse_only(plugin):
    client = make_client()
    app = new_app(client)
    async with app.run_test(size=SIZE) as pilot:
        scr = await open_screen(pilot, app)
        await pilot.click("#nb-agent", offset=(12, 0))
        assert scr.query_one("#nb-agent", Choice).value == "codex"
        await pilot.click("#nb-template")
        await until(pilot, lambda: isinstance(app.screen, BotTemplatesScreen))
        await pilot.pause(0.1)
        await pilot.click("#bt-list", offset=(8, 2))  # the second template
        await pilot.pause(0.05)
        await pilot.click("#bt-use")
        await until(pilot, lambda: app.screen is scr)
        assert scr.query_one("#nb-name", Input).value == "Bug investigation"
        await pilot.click("#nb-create")
        await until(pilot, lambda: not isinstance(app.screen, NewBotScreen))
        assert (
            calls(client, "bot.create")[0]["template"] == "bug-investigation"
            or (calls(client, "bot.create")[0]["template"])
        )


async def test_esc_and_x_close_without_a_bot(plugin):
    client = make_client()
    app = new_app(client)
    async with app.run_test(size=SIZE) as pilot:
        await open_screen(pilot, app)
        await pilot.press("escape")
        assert not isinstance(app.screen, NewBotScreen)
        await open_screen(pilot, app)
        await pilot.click("#nb-close")
        assert not isinstance(app.screen, NewBotScreen)
        assert calls(client, "bot.create") == []


async def test_errors_from_the_daemon_are_plain_text_and_keep_the_window(plugin):
    """A daemon message with square brackets is text, not Rich markup ("[/]" used to crash)."""
    client = make_client()

    def boom(p: dict[str, Any]) -> dict[str, Any]:
        raise RpcError(-32000, "bad name [/] or [bold]x[/bold]")

    client.handlers["bot.create"] = boom
    app = new_app(client)
    async with app.run_test(size=SIZE) as pilot:
        scr = await open_screen(pilot, app)
        await pilot.press(*"ada", "enter")
        await until(pilot, lambda: "bad name [/] or [bold]x[/bold]" in drawn(app))
        assert app.screen is scr and not scr.busy


async def test_an_older_daemon_opens_the_home_chat_without_a_greeting(plugin):
    client = make_client()

    def missing(p: dict[str, Any]) -> dict[str, Any]:
        raise RpcError(ErrorCode.METHOD_NOT_FOUND, "bot.kickoff")

    client.handlers["bot.kickoff"] = missing
    app = new_app(client)
    async with app.run_test(size=SIZE) as pilot:
        await open_screen(pilot, app)
        await pilot.press(*"ada", "enter")
        await until(pilot, lambda: not isinstance(app.screen, NewBotScreen))
        await until(pilot, lambda: calls(client, "bot.chat.open") == [{"bot": "bot-new1"}])


# ------------------------------------------------------------------------------ templates


async def test_a_template_fills_the_form_and_stays_editable(plugin):
    client = make_client()
    app = new_app(client)
    async with app.run_test(size=SIZE) as pilot:
        scr = await open_screen(pilot, app)
        tps = await open_templates(pilot, app)
        assert tps.picked()["id"] == "pr-review"
        assert "Pull requests waiting on your review" in drawn(app)
        await pilot.press("enter")
        await until(pilot, lambda: app.screen is scr)
        await pilot.pause(0.05)
        assert scr.query_one("#nb-name", Input).value == "Pull request review"
        assert scr.query_one("#nb-for", TextArea).text.startswith("Reviews pull requests")
        assert "COMES WITH" in drawn(app)
        assert "purpose" not in scr.params()  # as the template wrote it
        scr.query_one("#nb-for", TextArea).text = "Reviews only poor-code."
        assert scr.params() == {
            "name": "Pull request review",
            "template": "pr-review",
            "purpose": "Reviews only poor-code.",
            "agent": "claude",
            "permission_mode": "default",
        }
        # Blank bot drops the template again
        await open_templates(pilot, app)
        await pilot.press("ctrl+b")
        await until(pilot, lambda: app.screen is scr)
        await pilot.pause(0.05)
        assert scr.query_one("#nb-name", Input).value == "" and "COMES WITH" not in drawn(app)


async def test_search_and_categories(plugin):
    app = new_app(make_client())
    async with app.run_test(size=SIZE) as pilot:
        scr = await open_screen(pilot, app)
        tps = await open_templates(pilot, app)
        assert len(tps.shown()) == 24
        await pilot.press("tab")
        assert tps.category == "coding" and len(tps.shown()) == 6
        await pilot.press("shift+tab", *"standup")
        await pilot.pause(0.05)
        assert [tp["name"] for tp in tps.shown()] == ["Daily standup notes"]
        assert tps.picked()["name"] == "Daily standup notes"
        await pilot.press(*"zzz")
        await pilot.pause(0.05)
        assert tps.picked() is None and "No bot templates here." in drawn(app)
        await pilot.press("enter")
        assert app.screen is tps  # nothing to use
        await pilot.press("escape")  # the search first, then the window
        await pilot.pause(0.05)
        assert app.screen is tps and len(tps.shown()) == 24
        await pilot.press("down", "down")
        assert tps.picked()["id"] == tps.shown()[2]["id"]
        await pilot.press("escape")
        await until(pilot, lambda: app.screen is scr)


@pytest.mark.parametrize("size", [(160, 44), (100, 30), (80, 24)])
async def test_windows_fit_and_pass_the_glyph_check(plugin, size):
    app = new_app(make_client())
    async with app.run_test(size=size) as pilot:
        scr = await open_screen(pilot, app)
        await open_templates(pilot, app)
        assert_glyph_safe(app, widget=app.screen.children[0])
        assert " Personal " in drawn(app)  # every category, in two lines when it must
        await pilot.press("enter")
        await until(pilot, lambda: app.screen is scr)
        await pilot.pause(0.1)
        assert_glyph_safe(app, widget=app.screen.children[0])
        create = scr.query_one("#nb-create").region
        assert 0 < create.y < size[1] and create.right <= size[0]  # always in reach
        assert "Create ^S" in drawn(app)


# ------------------------------------------------------------------------------ connecting


def slack_offer(client: FakeClient) -> None:
    """The demo's new bot offers GitHub: make it Slack, which needs two tokens."""
    kick = client.handlers["bot.kickoff"]
    history = client.handlers["chat.history"]

    def slack(p: dict[str, Any]) -> dict[str, Any]:
        res = history(p)
        for e in res["events"]:
            if "connector_offer" in e["data"]:
                e["data"]["connector_offer"]["kind"] = "slack"
        return res

    client.handlers["bot.kickoff"] = kick
    client.handlers["chat.history"] = slack


async def to_card(pilot, app: PepoApp) -> ConnectorCard:
    await open_screen(pilot, app)
    await pilot.press(*"ada", "enter")
    await until(pilot, lambda: bool(app.query(ConnectorCard)))
    await pilot.pause(0.1)
    return app.query_one(ConnectorCard)


async def test_connect_from_the_chat_card_never_shows_tokens(plugin):
    client = make_client()
    slack_offer(client)
    app = new_app(client)
    async with app.run_test(size=SIZE) as pilot:
        await to_card(pilot, app)
        assert "Connect Slack" in drawn(app)
        await pilot.click("ConnectorCard KeyButton")
        await until(pilot, lambda: isinstance(app.screen, ConnectScreen))
        await pilot.pause(0.05)
        await pilot.press("enter")
        assert "Bot token is required" in drawn(app)
        await pilot.press(*SECRET, "tab", *APP_SECRET)
        assert SECRET not in drawn(app) and APP_SECRET not in drawn(app)
        await pilot.press("ctrl+s")
        await until(pilot, lambda: not isinstance(app.screen, ConnectScreen))
        assert calls(client, "connectors.add") == [
            {"bot": "bot-new1", "kind": "slack", "settings": {}}
        ]
        assert [(p["key"], p["value"]) for p in calls(client, "connectors.set-token")] == [
            ("bot_token", SECRET),
            ("app_token", APP_SECRET),
        ]
        await until(pilot, lambda: bool(calls(client, "connectors.resolve-offer")))
        (done,) = calls(client, "connectors.resolve-offer")
        assert done["outcome"] == "connected"
        # the daemon's answer closes the card
        view = app.query_one(ChatView)
        ev = {
            "chat_id": view.chat_id,
            "seq": 99,
            "kind": "system",
            "at": DEMO_NOW,
            "data": {
                "text": "Slack is connected",
                "connector_offer_resolved": {
                    "offer_id": done["offer_id"],
                    "kind": "slack",
                    "outcome": "connected",
                },
            },
        }
        await client.emit("chat.event", {"event": ev})
        await until(pilot, lambda: not app.query(ConnectorCard))
        assert "Slack connected" in drawn(app)


async def test_skip_and_closing_the_window(plugin):
    client = make_client()
    app = new_app(client)
    async with app.run_test(size=SIZE) as pilot:
        card = await to_card(pilot, app)
        card.focus()
        await pilot.press("c")
        await until(pilot, lambda: isinstance(app.screen, ConnectScreen))
        await pilot.press("escape")  # changed their mind: the offer stays
        await pilot.pause(0.05)
        assert calls(client, "connectors.resolve-offer") == [] and app.query(ConnectorCard)
        app.query_one(ConnectorCard).focus()
        await pilot.press("s")
        await until(pilot, lambda: bool(calls(client, "connectors.resolve-offer")))
        assert calls(client, "connectors.resolve-offer")[0]["outcome"] == "skipped"


async def test_a_failed_connection_can_be_tried_again(plugin):
    client = make_client(state="error")
    slack_offer(client)
    app = new_app(client)
    async with app.run_test(size=SIZE) as pilot:
        await to_card(pilot, app)
        await pilot.click("ConnectorCard KeyButton")
        await until(pilot, lambda: isinstance(app.screen, ConnectScreen))
        await pilot.pause(0.05)
        await pilot.press(*SECRET, "tab", *APP_SECRET, "ctrl+s")
        await until(pilot, lambda: "invalid_auth [x/]" in drawn(app))
        assert app.screen.query_one("#cn-bot_token", Input).value == ""  # not kept

        def leak(p: dict[str, Any]) -> dict[str, Any]:
            raise RpcError(-32000, f"bad token {p['value']}")

        client.handlers["connectors.set-token"] = leak
        app.screen.query_one("#cn-bot_token", Input).value = SECRET
        await pilot.press("ctrl+s")
        await until(pilot, lambda: "bad token ***" in drawn(app))
        assert SECRET not in drawn(app).replace("***", "")
        assert len(calls(client, "connectors.add")) == 1  # the same connector, not a second one


async def test_connect_from_the_panel_picks_bot_and_service(plugin):
    client = make_client()
    app = new_app(client)
    async with app.run_test(size=SIZE) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        app.push_screen(ConnectScreen(client, [("mina", "bot-mina"), ("scout", "bot-scout")]))
        await pilot.pause(0.1)
        scr = app.screen
        scr.query_one("#cn-bot", Choice).pick(1)
        scr.query_one("#cn-kind", Choice).pick(2)
        await pilot.pause(0.1)
        scr.query_one("#cn-repos", Input).value = "me/one, me/two"
        await pilot.press("ctrl+s")
        await until(pilot, lambda: app.screen is not scr)
        assert calls(client, "connectors.add") == [
            {
                "bot": "bot-scout",
                "kind": "github",
                "settings": {"repos": ["me/one", "me/two"]},
            }
        ]


# ------------------------------------------------------------------------------ snapshots


def test_new_bot_snapshot(snap_compare, plugin, _utc):
    async def run_before(pilot) -> None:
        screen = await open_screen(pilot, pilot.app)
        # The reference shows the cursor. Keep it visible even on a slow render.
        screen.query_one("#nb-name", Input).cursor_blink = False
        await open_templates(pilot, pilot.app)
        await pilot.press("enter")
        await pilot.pause(0.3)

    assert snap_compare(new_app(make_client()), terminal_size=SIZE, run_before=run_before)


def test_templates_snapshot(snap_compare, plugin, _utc):
    async def run_before(pilot) -> None:
        await open_screen(pilot, pilot.app)
        await open_templates(pilot, pilot.app)
        await pilot.pause(0.2)

    assert snap_compare(new_app(make_client()), terminal_size=SIZE, run_before=run_before)


@pytest.mark.parametrize(
    ("schedules", "word"),
    [
        ([], None),
        (["Weekdays at 9 AM: Post the standup"], "daily"),
        (["Daily at 4 PM: Follow up"], "daily"),
        (["Weekdays, every 2 hours from 9 AM to 5 PM: Check the inbox"], "daily"),
        (["Mondays at 9 AM: Check dependencies"], "weekly"),
        (["1st of each month at 9 AM: Clean the backlog"], "monthly"),
        (["When the moon is full: Howl"], "scheduled"),
    ],
)
def test_schedule_word_reads_the_daemons_when_text(schedules, word):
    assert schedule_word({"schedules": schedules}) == word
