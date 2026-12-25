"""Lane J TUI: the Automations Home section and the automation view on FakeClient."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from pepo.contracts.automations import Automation, AutomationRun, BotTarget, ResultsTo
from pepo.contracts.rpc import dump
from pepo.tui import ext
from pepo.tui.app import PepoApp
from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient, demo_data
from pepo.tui.widgets.automations import AutomationsSection, next_text
from pepo.tui.widgets.automations_form import form_params
from tests.tui.view_host import ViewApp
from tests.waiting import patience

M = 60_000


def auto(i: int, name: str, **kw: Any) -> Automation:
    base: dict[str, Any] = dict(
        id=f"auto_{i}", name=name, prompt="Say what changed overnight",
        bot=BotTarget(bot_id="bot-scout", results_to=ResultsTo(kind="channel", ref="C1", label="C1 (Slack)")),
        rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0", dtstart=0, timezone="UTC",
        next_run_at=DEMO_NOW + 120 * M, created_at=0, updated_at=0,
    )  # fmt: skip
    return Automation.model_validate(base | kw)


def run(aid: str, status: str, ago_m: int = 30, **kw: Any) -> AutomationRun:
    return AutomationRun.model_validate(
        dict(id=f"arun_{aid}_{ago_m}", automation_id=aid, status=status, trigger="scheduled",
             scheduled_for=DEMO_NOW - ago_m * M, created_at=DEMO_NOW - ago_m * M) | kw
    )  # fmt: skip


def automation_client() -> FakeClient:
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    autos = {a.id: a for a in [
        auto(1, "Morning digest"),
        auto(2, "Deploy pings", rrule=None, next_run_at=None,
             on=[{"id": "t", "source": "slack", "event": "mentioned", "in": ["C1"]}]),
        auto(3, "Old report", enabled=False, next_run_at=None),
    ]}  # fmt: skip
    runs = [
        run("auto_1", "completed", 60 * 24, result_text="All quiet."),
        run(
            "auto_1",
            "dispatch_failed",
            30,
            error="The bot's turn ended without finishing (failure).",
        ),
        run("auto_2", "skipped_missed", 90, occurrence_count=3),
    ]

    def show(p: dict[str, Any]) -> dict[str, Any]:
        from pepo.contracts.rpc import ErrorCode, RpcError

        if p["id"] not in autos:
            raise RpcError(ErrorCode.NOT_FOUND, "no automation")
        a = autos[p["id"]]
        mine = sorted((r for r in runs if r.automation_id == a.id), key=lambda r: -r.scheduled_for)
        return {"automation": dump(a), "runs": [dump(r) for r in mine],
                "schedule_text": "Daily at 09:00 (UTC)", "results_text": "results to: C1 (Slack)"}  # fmt: skip

    def edit(p: dict[str, Any]) -> dict[str, Any]:
        a = autos[p["id"]].model_copy(update={k: v for k, v in p.items() if k != "id"})
        autos[a.id] = a
        return dump(a)

    def remove(p: dict[str, Any]) -> dict[str, Any]:
        autos.pop(p["id"])
        return {"ok": True}

    client.handlers.update({
        "automations.list": lambda p: {"automations": [dump(a) for a in autos.values()]},
        "automations.runs": lambda p: {"runs": [dump(r) for r in runs]},
        "automations.show": show,
        "automations.run": lambda p: dump(run(p["id"], "dispatched", 0, trigger="manual")),
        "automations.edit": edit,
        "automations.remove": remove,
        "bot.list": lambda p: {"bots": [{"id": "bot-scout", "name": "scout", "stale_days": 5}]},
        "bot.item.list": lambda p: {"items": []},
    })  # fmt: skip
    return client


@pytest.fixture(autouse=True)
def _utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.fixture
def plugin():
    from pepo.tui.plugins import automations as plugin_auto
    from pepo.tui.plugins import items as plugin_items

    ext.reset_for_tests()
    plugin_items.register()
    plugin_auto.register()
    ext.REGISTRY.loaded = True
    yield
    ext.reset_for_tests()


async def test_section_rows_and_events():
    sec = AutomationsSection()
    await sec.load(automation_client())
    rows = [str(r.prompt).rstrip() for r in sec.rows(DEMO_NOW, 50)]
    assert rows[0].startswith("✗ Morning digest · scout") and rows[0].endswith("in 2h")
    assert rows[1].startswith("- Deploy pings · scout") and rows[1].endswith("on events")
    assert rows[2].startswith("· Old report") and rows[2].endswith("off")
    assert sec.count() == 3
    newer = run("auto_1", "completed", 1)
    assert sec.apply_event("automation.run", {"run": dump(newer)})
    assert str(sec.rows(DEMO_NOW, 50)[0].prompt).startswith("✓ Morning digest")
    assert sec.apply_event(
        "automation.changed", {"automation": dump(auto(1, "x")), "removed": True}
    )
    assert sec.count() == 2
    assert next_text(auto(9, "x", next_run_at=DEMO_NOW - 1), DEMO_NOW) == "due"
    empty = AutomationsSection()
    assert "No automations yet" in str(empty.rows(DEMO_NOW, 60)[0].prompt)


def home_rows(app) -> list[str]:
    from pepo.tui.widgets.bot_home import HomeList

    ol = app.query_one(HomeList)
    return [str(ol.get_option_at_index(i).prompt).rstrip() for i in range(ol.option_count)]


async def test_home_shows_automations_and_keys_act_on_them(plugin):
    client = automation_client()
    app = PepoApp(client=client, now=lambda: DEMO_NOW, attach=FakeAttachFactory())
    async with app.run_test(size=(160, 45)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        for _ in patience():
            await pilot.pause(0.05)
            if app.query("#bot-home") and any("Morning digest" in r for r in home_rows(app)):
                break
        rows = home_rows(app)
        label = next(i for i, r in enumerate(rows) if r.startswith("AUTOMATIONS"))
        assert rows[label].endswith("3")
        assert "Morning digest" in rows[label + 1]
        home = app.query_one("#bot-home")
        from pepo.tui.widgets.bot_home import HomeList

        ol = app.query_one(HomeList)
        ol.focus()
        ol.highlighted = ol.get_option_index("s:automations:auto_1")
        await pilot.press("r")
        await pilot.pause(0.1)
        assert ("automations.run", {"id": "auto_1"}) in client.calls
        await pilot.press("e")
        await pilot.pause(0.1)
        assert ("automations.edit", {"id": "auto_1", "enabled": False}) in client.calls
        await home.open_ref("s:automations:auto_1")
        await pilot.pause(0.2)
        assert app.state.layout_value.active_group == "automation:auto_1"


async def test_automation_view_shows_runs_and_keys(plugin):
    client = automation_client()
    app = ViewApp("automation", "auto_1", client=client, now=lambda: DEMO_NOW)
    async with app.run_test(size=(100, 40)) as pilot:
        from textual.widgets import Static

        for _ in patience():
            await pilot.pause(0.05)
            if app.query("#auto-text") and "Daily at" in str(
                app.query_one("#auto-text", Static).render()
            ):
                break
        text = str(app.query_one("#auto-text", Static).render())
        assert "when Daily at 09:00 (UTC)" in text and "results to: C1 (Slack)" in text
        assert "next in 2h" in text and "Say what changed overnight" in text
        runs = str(app.query_one("#auto-runs", Static).render())
        assert "✗ failed  scheduled" in runs and "The bot's turn ended" in runs
        assert "✓ completed" in runs and "All quiet." in runs
        await pilot.press("r")
        await pilot.pause(0.1)
        assert ("automations.run", {"id": "auto_1"}) in client.calls
        await pilot.press("e")
        await pilot.pause(0.1)
        assert ("automations.edit", {"id": "auto_1", "enabled": False}) in client.calls
        head = str(app.query_one("#auto-head", Static).render())
        assert "off" in head
        await pilot.press("x")
        await pilot.pause(0.05)
        assert "Press x again" in str(app.query_one("#auto-hint", Static).render())
        assert "automations.remove" not in client.methods_called()
        await pilot.press("x")
        await pilot.pause(0.1)
        assert ("automations.remove", {"id": "auto_1"}) in client.calls
        assert "Removed." in str(app.query_one("#auto-head", Static).render())


async def test_view_of_a_missing_automation(plugin):
    app = ViewApp("automation", "auto_404", client=automation_client(), now=lambda: DEMO_NOW)
    async with app.run_test(size=(80, 20)) as pilot:
        from textual.widgets import Static

        for _ in patience():
            await pilot.pause(0.05)
            if app.query("#auto-head"):
                break
        await pilot.pause(0.1)
        assert "gone" in str(app.query_one("#auto-head", Static).render())


async def test_new_automation_form(plugin):
    from pepo.tui.widgets.automations_form import NewAutomationScreen

    assert form_params({"name": " n ", "bot": "scout", "trigger": "", "time": "08:00", "prompt": "p"}) == {
        "name": "n", "bot": "scout", "prompt": "p", "trigger": "daily", "time": "08:00",
    }  # fmt: skip
    assert "time" not in form_params({"trigger": "0 9 * * *", "time": "08:00"})
    client = automation_client()
    made: list[dict] = []
    client.handlers["automations.create"] = lambda p: (made.append(p), dump(auto(7, p["name"])))[1]
    app = ViewApp("automation", "auto_1", client=client, now=lambda: DEMO_NOW)
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause(0.1)
        screen = NewAutomationScreen(ext.ViewContext(app))
        await app.push_screen(screen)
        await pilot.pause(0.05)
        for ch in "digest":
            await pilot.press(ch)
        await pilot.press("enter")
        for ch in "scout":
            await pilot.press(ch)
        await pilot.press("enter", "enter", "enter")
        for ch in "say hi":
            await pilot.press(ch if ch != " " else "space")
        await pilot.press("enter")
        await pilot.pause(0.1)
        assert made == [{"name": "digest", "bot": "scout", "prompt": "say hi", "trigger": "daily",
                         "time": "09:00"}]  # fmt: skip


async def test_a_refused_key_on_a_home_row_does_not_take_the_app_down(plugin):
    # The row can be stale (removed from the CLI a moment ago) or the daemon can refuse: the
    # error is shown, and the app keeps running.
    from pepo.contracts.rpc import ErrorCode, RpcError

    client = automation_client()

    def gone(p: dict[str, Any]) -> dict[str, Any]:
        raise RpcError(ErrorCode.NOT_FOUND, "no automation auto_1")

    client.handlers["automations.run"] = gone
    client.handlers["automations.edit"] = gone
    app = PepoApp(client=client, now=lambda: DEMO_NOW, attach=FakeAttachFactory())
    async with app.run_test(size=(160, 45)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        for _ in patience():
            await pilot.pause(0.05)
            if app.query("#bot-home") and any("Morning digest" in r for r in home_rows(app)):
                break
        from pepo.tui.widgets.bot_home import HomeList

        ol = app.query_one(HomeList)
        ol.focus()
        ol.highlighted = ol.get_option_index("s:automations:auto_1")
        await pilot.press("r")
        await pilot.pause(0.1)
        await pilot.press("e")
        await pilot.pause(0.1)
        assert app.is_running
        shown = [str(n.message) for n in app._notifications]
        assert any("no automation auto_1" in m for m in shown)
