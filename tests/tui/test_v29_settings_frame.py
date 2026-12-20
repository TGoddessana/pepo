"""v2.9 prep: the settings page frame (docs/08 section 3): palette entry, orca's groups, phase rows,
a row sends only its key, a refusal shows and the old value comes back, Esc clears then closes."""

from __future__ import annotations

import asyncio
from typing import Any

from textual.widgets import Input, OptionList

from pepo.tui.app import PepoApp
from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient, demo_data
from pepo.tui.screens.forms import Choice
from pepo.tui.settings.rows import SettingRow
from pepo.tui.settings.screen import SettingsScreen
from pepo.tui.widgets.palette import collect
from tests.tui.test_people import settle


def app_of(client: FakeClient) -> PepoApp:
    return PepoApp(client=client, now=lambda: DEMO_NOW, attach=FakeAttachFactory())


async def open_page(app: PepoApp, pilot: Any, key: str = "act:settings") -> SettingsScreen:
    await asyncio.wait_for(app.loaded.wait(), 5)
    next(i for i in collect(app) if i.key == key).run(app)
    await settle(pilot, lambda: isinstance(app.screen, SettingsScreen) and app.screen.ctx.loaded)
    assert isinstance(app.screen, SettingsScreen)
    return app.screen


def rows(scr: SettingsScreen) -> list[str]:
    lst = scr.query_one("#st-list", OptionList)
    return [str(lst.get_option_at_index(i).prompt).strip() for i in range(lst.option_count)]


async def test_groups_in_orcas_order_with_phase_rows():
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = app_of(client)
    async with app.run_test(size=(120, 40)) as pilot:
        scr = await open_page(app, pilot)
        names = rows(scr)
        assert names.index("AI CAPABILITIES") < names.index("Orchestration")
        assert names.index("AI CAPABILITIES") < names.index("SET UP") < names.index("WORKFLOWS")
        assert (
            "Git & Source Control" in names
            and "Workspace Cleanup" in names
            and "MCP servers" in names  # v2.13: the four P5 rows are real sections now
            and "AI Provider Accounts" in names
            and not any(n.endswith("  P5") for n in names)
        )
        assert scr.current == "agents"  # first section of AI CAPABILITIES


async def test_a_row_sends_only_its_key_and_a_refusal_comes_back():
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = app_of(client)
    async with app.run_test(size=(120, 40)) as pilot:
        scr = await open_page(app, pilot, "act:settings:orchestration")
        approvals = scr.query_one("#c-coordinator_approvals", Choice)
        assert approvals.value == "off"
        approvals.focus()
        await pilot.press("left")
        await settle(pilot, lambda: client.settings.coordinator_approvals)
        assert [p for m, p in client.calls if m == "settings.update"] == [
            {"coordinator_approvals": True}
        ]
        client.refuse_settings = "only a person in pepo's app can change settings"
        auto = scr.query_one("#c-worker_auto_close", Choice)
        auto.focus()
        await pilot.press("right")
        row = next(r for r in scr.query(SettingRow) if r.key == "worker_auto_close")
        await settle(pilot, lambda: "only a person" in str(row.query_one(".r-error").render()))
        assert auto.value == "on"  # the old value is back


async def test_search_filters_and_esc_clears_then_closes():
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = app_of(client)
    async with app.run_test(size=(120, 40)) as pilot:
        scr = await open_page(app, pilot)
        await pilot.press("slash")
        await pilot.press(*"coordinators")
        await pilot.pause(0.05)
        assert rows(scr) == ["Orchestration › Let coordinators approve worker permission prompts"]
        await pilot.press("escape")
        assert scr.query_one("#st-search", Input).value == ""
        await pilot.press("escape")
        await settle(pilot, lambda: not isinstance(app.screen, SettingsScreen))
