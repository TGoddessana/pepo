"""Lane F: the worker settings window, and the warning before a person is added to a bot (docs/07
scene 20)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from pepo.contracts.models import Bot, BotMember
from pepo.contracts.rpc import ErrorCode, RpcError, dump
from pepo.tui import ext
from pepo.tui.app import PepoApp
from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient, demo_data
from pepo.tui.plugins import people as people_plugin
from pepo.tui.screens.forms import Choice
from pepo.tui.settings.rows import SettingRow
from pepo.tui.settings.screen import SettingsScreen
from pepo.tui.widgets.access import AccessView, AccessWarning, asks_first
from pepo.tui.widgets.palette import collect
from tests.tui.test_people import people_client, settle
from tests.tui.view_host import ViewApp

# ---------------------------------------------------------------------------------- settings


async def settings(app: PepoApp, pilot: Any) -> SettingsScreen:
    """The palette row "Settings: Orchestration" opens Settings > Orchestration (one row, not two)."""
    await asyncio.wait_for(app.loaded.wait(), 5)
    rows = [i for i in collect(app) if "rchestration" in i.title]
    assert [i.key for i in rows] == ["act:settings:orchestration"]
    rows[0].run(app)
    await settle(pilot, lambda: isinstance(app.screen, SettingsScreen) and app.screen.ctx.loaded)
    assert isinstance(app.screen, SettingsScreen)
    await settle(pilot, lambda: app.screen.query("#c-coordinator_approvals"))
    return app.screen


def app_of(client: FakeClient) -> PepoApp:
    return PepoApp(client=client, now=lambda: DEMO_NOW, attach=FakeAttachFactory())


async def test_settings_from_the_palette_send_only_what_changed():
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = app_of(client)
    async with app.run_test(size=(120, 40)) as pilot:
        scr = await settings(app, pilot)
        assert scr.current == "orchestration"
        assert scr.query_one("#c-worker_permission", Choice).value == "full-access"
        on = {
            c.id: c.value
            for c in scr.query(Choice)
            if c.id
            in ("c-coordinator_approvals", "c-worker_auto_close", "c-resume_work_on_restart")
        }
        assert on == {
            "c-coordinator_approvals": "off",
            "c-worker_auto_close": "on",
            "c-resume_work_on_restart": "on",
        }
        words = " ".join(str(w.render()) for w in scr.query("Static"))
        assert "Let coordinators approve worker permission prompts" in words
        scr.query_one("#c-worker_permission", Choice).focus()
        await pilot.press("right")
        scr.query_one("#c-coordinator_approvals", Choice).focus()
        await pilot.press("left")
        await pilot.pause(0.1)
        sent = [p for m, p in client.calls if m == "settings.update"]
        assert sent == [{"worker_permission": "auto"}, {"coordinator_approvals": True}]
        # another window's change shows here
        await client.call("settings.update", {"resume_work_on_restart": False})
        await pilot.pause()
        assert scr.query_one("#c-resume_work_on_restart", Choice).value == "off"
        await pilot.press("escape")  # out of the section, then out of the page
        await pilot.press("escape")
        await pilot.pause(0.1)
        assert app.screen is not scr


@pytest.mark.parametrize("size", [(120, 40), (80, 24)])
async def test_a_refused_change_goes_back_and_says_why(size):
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)

    def refuse(p: dict[str, Any]) -> Any:
        raise RpcError(ErrorCode.REFUSED, "only a person in pepo's app can change settings")

    client.handlers["settings.update"] = refuse
    app = app_of(client)
    async with app.run_test(size=size) as pilot:
        scr = await settings(app, pilot)
        approvals = scr.query_one("#c-coordinator_approvals", Choice)
        approvals.focus()
        await pilot.press("left")
        row = next(r for r in scr.query(SettingRow) if r.key == "coordinator_approvals")
        await settle(pilot, lambda: "only a person" in str(row.query_one(".r-error").render()))
        assert approvals.value == "off"
        error = row.query_one(".r-error")
        assert error.region.height >= 1 and error.region.right <= scr.region.right


# ---------------------------------------------------------------------------------- access


@pytest.fixture
def plugin():
    ext.reset_for_tests()
    ext.REGISTRY.loaded = True
    people_plugin.register()
    yield
    ext.reset_for_tests()


def bot_of(mode: str, *members: str) -> Bot:
    return Bot.model_validate(
        {
            "id": "bot-scout",
            "name": "scout",
            "folder": "scout",
            "permission_mode": mode,
            "members": [BotMember(kind="slack", id=f"U{n}", name=n) for n in members],
            "created_at": 1,
            "updated_at": 1,
        }
    )


def client_with(bot: Bot) -> FakeClient:
    client = people_client()
    box = {"bot": bot}

    def update(p: dict[str, Any]) -> Any:
        box["bot"] = Bot.model_validate(
            {**dump(box["bot"]), **{k: v for k, v in p.items() if k != "bot"}}
        )
        return dump(box["bot"])

    client.handlers["bot.get"] = lambda p: {"bot": dump(box["bot"]), "chats": []}
    client.handlers["bot.update"] = update
    return client


def words(view: AccessView) -> str:
    return "\n".join(str(w.render()) for w in view.query_one(AccessWarning).query("Static"))


def offers(view: AccessView) -> list[str]:
    return [w.action for w in view.query("KeyAct.-shown")]  # type: ignore[attr-defined]


async def view_of(app: ViewApp, pilot: Any) -> AccessView:
    await settle(pilot, lambda: app.query(AccessView) and app.query_one(AccessView).bot)
    return app.query_one(AccessView)


def test_which_modes_ask():
    assert asks_first(bot_of("default")) and asks_first(bot_of("acceptEdits"))
    assert asks_first(bot_of("bypassPermissions")) is False
    assert asks_first(bot_of("dontAsk")) is None and asks_first(None) is None


async def test_every_bot_warns_and_full_access_offers_to_switch_right_here(plugin):
    app = ViewApp("access", "acc_1", client=client_with(bot_of("default")), now=lambda: DEMO_NOW)
    async with app.run_test(size=(100, 40)) as pilot:
        view = await view_of(app, pilot)
        assert "They'll act as you on this computer." in words(view)
        assert "Approvals still require you." in words(view)
        assert offers(view) == ["approve", "deny"]

    client = client_with(bot_of("bypassPermissions"))
    app = ViewApp("access", "acc_1", client=client, now=lambda: DEMO_NOW)
    async with app.run_test(size=(100, 40)) as pilot:
        view = await view_of(app, pilot)
        assert "Acts without asking first" in words(view)
        assert "Keep scout to yourself" in words(view) and "Ask for approval" in words(view)
        assert offers(view) == ["approve", "deny", "only_me", "switch"]
        await pilot.press("s")
        want = ("bot.update", {"bot": "bot-scout", "permission_mode": "default"})
        await settle(pilot, lambda: want in client.calls and view.switched)
        assert "New conversations start in Ask for approval." in words(view)
        assert "Acts without asking first" not in words(view)
        assert offers(view) == ["approve", "deny"]
        assert "bot.access.approve" not in client.methods_called()  # nobody was let in by it


async def test_a_switch_that_fails_says_so_and_keeps_the_warning(plugin):
    client = client_with(bot_of("bypassPermissions"))

    def refuse(p: dict[str, Any]) -> Any:
        raise RpcError(ErrorCode.REFUSED, "only the owner can change it")

    client.handlers["bot.update"] = refuse
    app = ViewApp("access", "acc_1", client=client, now=lambda: DEMO_NOW)
    async with app.run_test(size=(100, 40)) as pilot:
        view = await view_of(app, pilot)
        await pilot.press("s")
        await settle(pilot, lambda: view.error)
        assert "only the owner" in str(view.query_one("#acc-status").render())
        assert "Acts without asking first" in words(view) and "switch" in offers(view)


async def test_keep_only_me_asks_before_it_removes_people(plugin):
    client = client_with(bot_of("bypassPermissions", "Ana", "Bo"))
    app = ViewApp("access", "acc_1", client=client, now=lambda: DEMO_NOW)
    async with app.run_test(size=(100, 40)) as pilot:
        view = await view_of(app, pilot)
        await pilot.press("k", "k")
        await settle(pilot, lambda: view.confirming)
        assert "Ana, Bo can no longer ask scout" in str(view.query_one("#acc-status").render())
        assert "bot.update" not in client.methods_called()
        await pilot.press("escape")
        await settle(pilot, lambda: not view.confirming)
        await pilot.press("k")
        await pilot.press("enter")
        await settle(pilot, lambda: ("bot.access.deny", {"request_id": "acc_1"}) in client.calls)
        assert ("bot.update", {"bot": "bot-scout", "members": []}) in client.calls
        await settle(
            pilot, lambda: "Only you can ask" in str(view.query_one("#acc-status").render())
        )


async def test_a_change_elsewhere_changes_the_warning(plugin):
    client = client_with(bot_of("default"))
    app = ViewApp("access", "acc_1", client=client, now=lambda: DEMO_NOW)
    async with app.run_test(size=(100, 40)) as pilot:
        view = await view_of(app, pilot)
        await app._on_event("bot.changed", 1, {"bot": dump(bot_of("bypassPermissions"))})
        await pilot.pause()
        assert "Acts without asking first" in words(view) and "switch" in offers(view)
