"""The Connectors panel tab on FakeClient: grouped by bot, state glyphs, live connector.status /
connector.changed updates, + Connect a service; and the plugin registers the tab."""

from __future__ import annotations

import pytest

from pepo.tui import ext
from pepo.tui.fake_client import FakeClient
from tests.tui.view_host import ViewApp
from tests.waiting import patience


def conn(cid: str, bot: str, kind: str, label: str | None = None, at: int = 1) -> dict:
    return {
        "id": cid,
        "bot_id": bot,
        "kind": kind,
        "label": label,
        "settings": {},
        "enabled": True,
        "created_at": at,
        "updated_at": at,
    }


def status(cid: str, bot: str, kind: str, state: str, detail: str | None = None) -> dict:
    return {
        "connector_id": cid,
        "bot_id": bot,
        "kind": kind,
        "state": state,
        "detail": detail,
        "since": 1,
        "has_tokens": state != "needs_token",
    }


def client() -> FakeClient:
    c = FakeClient()
    c.handlers["connectors.list"] = lambda p: {
        "connectors": [
            conn("conn_1", "bot_s", "slack", "acme", at=1),
            conn("conn_2", "bot_s", "telegram", at=2),
            conn("conn_3", "bot_n", "github", at=3),
        ],
        "statuses": [
            status("conn_1", "bot_s", "slack", "connected"),
            status("conn_2", "bot_s", "telegram", "needs_token", "missing: bot_token"),
            status("conn_3", "bot_n", "github", "error", "gh: not logged in"),
        ],
    }
    c.handlers["bot.list"] = lambda p: {
        "bots": [{"id": "bot_s", "name": "scout"}, {"id": "bot_n", "name": "nova"}]
    }
    return c


@pytest.fixture
def plugin():
    from pepo.tui.plugins import connectors as plugin_connectors
    from pepo.tui.widgets.connectors import ConnectorsPanel

    ext.reset_for_tests()
    plugin_connectors.register()
    ext.register_view("connectors", lambda ctx: ConnectorsPanel(ctx))
    ext.REGISTRY.loaded = True
    yield
    ext.reset_for_tests()


def test_plugin_registers_the_panel_tab(plugin):
    tabs = ext.REGISTRY.panel_tabs
    assert [(p.tab_id, p.title_key, p.order) for p in tabs] == [
        ("connectors", "panel.connectors", 10)
    ]


async def body_text(pilot, app) -> str:
    from pepo.tui.widgets.connectors import ConnectorsPanel

    for _ in patience():
        await pilot.pause(0.05)
        panels = list(app.query(ConnectorsPanel))
        if panels and panels[0].loaded:
            return panels[0].body().plain
    raise AssertionError("panel did not load")


async def test_panel_lists_connectors_and_follows_events(plugin):
    from pepo.tui.widgets.connectors import ConnectorsPanel

    c = client()
    app = ViewApp("connectors", "", client=c)
    async with app.run_test(size=(40, 30)) as pilot:
        text = await body_text(pilot, app)
        assert text.splitlines() == [
            "NOVA",
            "x GitHub",
            "  error: gh: not logged in",
            "",
            "SCOUT",
            "● Slack  acme",
            "  connected",
            "! Telegram",
            "  needs a token: missing: bot_token",
        ]
        await app._on_event(
            "connector.status",
            0,
            {"status": status("conn_2", "bot_s", "telegram", "connecting", None)},
        )
        panel = app.query_one(ConnectorsPanel)
        assert "... Telegram\n  connecting" in panel.body().plain
        await app._on_event(
            "connector.changed",
            0,
            {"connector": conn("conn_3", "bot_n", "github"), "removed": True},
        )
        assert "NOVA" not in panel.body().plain
        await app._on_event(
            "connector.changed", 0, {"connector": conn("conn_4", "bot_n", "linear", at=4)}
        )
        assert "NOVA\n... Linear" in panel.body().plain  # no status yet: connecting
        hint = str(app.query_one("#connectors-hint").render())
        assert "pepo connectors" in hint
        app.query_one("#connectors-add").action_press()
        await pilot.pause(0.1)
        assert [name for name, _ in app.screen.bots] == ["nova", "scout"]
        await pilot.press("escape")


async def test_empty_panel_says_what_a_connector_is(plugin):
    c = FakeClient()
    c.handlers["connectors.list"] = lambda p: {"connectors": [], "statuses": []}
    c.handlers["bot.list"] = lambda p: {"bots": []}
    app = ViewApp("connectors", "", client=c)
    async with app.run_test(size=(40, 20)) as pilot:
        text = await body_text(pilot, app)
        assert text.startswith("No connectors yet.")


async def test_the_real_app_mounts_the_tab(plugin):
    from pepo.tui.app import PepoApp
    from pepo.tui.fake_client import FakeAttachFactory, demo_data
    from pepo.tui.widgets.connectors import ConnectorsPanel
    from pepo.tui.widgets.panel import Panel

    ext.REGISTRY.views.pop("connectors", None)
    c = client()
    data = demo_data(now_ms=1_700_000_000_000)
    c2 = FakeClient(data, now_ms=1_700_000_000_000)
    c2.handlers["connectors.list"] = c.handlers["connectors.list"]
    c2.handlers["bot.list"] = c.handlers["bot.list"]
    app = PepoApp(client=c2, now=lambda: 1_700_000_000_000, attach=FakeAttachFactory())
    async with app.run_test(size=(160, 45)) as pilot:
        for _ in patience():
            await pilot.pause(0.05)
            if app.query(ConnectorsPanel) and app.query_one(ConnectorsPanel).loaded:
                break
        panel = app.query_one(Panel)
        assert "connectors" in [tid for tid, _, _ in panel.tabs]
        panel.select("connectors")
        await pilot.pause()
        cp = app.query_one(ConnectorsPanel)
        assert cp.loaded and "● Slack  acme" in cp.body().plain
