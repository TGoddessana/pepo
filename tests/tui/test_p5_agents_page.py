"""Settings > Agents with the whole catalog (contracts v2.12, docs/10 section 3)."""

from __future__ import annotations

from textual.widgets import Static

from pepo.tui.fake_client import DEMO_NOW, FakeClient, demo_data
from pepo.tui.screens.forms import Choice
from pepo.tui.settings.agent_rows import EnabledRow
from tests.tui.test_people import settle
from tests.tui.test_v29_settings_frame import app_of, open_page

GEMINI = {
    "id": "gemini",
    "name": "Gemini",
    "command": "gemini",
    "path": "/opt/bin/gemini",
    "version": "0.70.1",
    "chat": True,
    "disabled": False,
    "chat_kind": "acp",
    "prompt_mode": "flag-prompt-interactive",
    "permissions": ["own", "ask", "full-access"],
    "resume": True,
    "hooks": "managed",
    "hooks_state": "not_installed",
}
AIDER = {
    "id": "aider",
    "name": "Aider",
    "command": "aider",
    "path": None,
    "chat": False,
    "disabled": False,
    "chat_kind": None,
    "permissions": ["own", "full-access"],
    "hooks": None,
}


def client_with(*found: dict) -> FakeClient:
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    client.detected = [*client.detected, *found]
    return client


def text(widget: Static) -> str:
    return str(widget.render())


async def test_a_found_agent_gets_its_rows_and_the_rest_are_named():
    client = client_with(GEMINI, AIDER)
    app = app_of(client)
    async with app.run_test(size=(130, 60)) as pilot:
        scr = await open_page(app, pilot, "act:settings:agents")
        await settle(pilot, lambda: scr.query("#c-enabled-gemini"))
        shown = [r.agent for r in scr.query(EnabledRow)]
        assert shown == ["claude", "codex", "gemini"]  # Aider is not installed: no rows
        row = next(r for r in scr.query(EnabledRow) if r.agent == "gemini")
        detail = text(row.query_one(".r-desc"))
        assert "gemini  0.70.1  /opt/bin/gemini" in detail
        assert "chat: ACP" in detail and "status hooks: off" in detail
        # only the choices Gemini takes, plus Default
        perm = scr.query_one("#c-agent_permission_overrides-gemini", Choice)
        assert [v for _, v in perm.options] == ["default", "ask", "full-access", "own"]
        available = text(scr.query_one("#ag-available", Static))
        assert available.startswith("44 agents: ") and "Aider" in available  # v2.14: 47 in all
        assert "Gemini" not in available and "Codex" not in available
        # the default agent can be any agent that was found
        default = scr.query_one("#c-default_agent", Choice)
        assert [v for _, v in default.options] == ["auto", "blank", "claude", "codex", "gemini"]


async def test_status_hooks_are_turned_on_per_agent_through_the_daemon():
    client = client_with(GEMINI)
    app = app_of(client)
    async with app.run_test(size=(130, 60)) as pilot:
        scr = await open_page(app, pilot, "act:settings:agents")
        await settle(pilot, lambda: scr.query("#c-hooks-gemini"))
        hooks = scr.query_one("#c-hooks-gemini", Choice)
        assert hooks.value == "off"
        assert not scr.query("#c-hooks-claude")  # Claude's ride on each start: nothing to install
        hooks.focus()
        await pilot.press("left")
        await settle(pilot, lambda: client.settings.managed_agent_hooks == ["gemini"])
        assert ("agent.hooks.install", {"agent": "gemini"}) in client.calls
        await settle(pilot, lambda: scr.query_one("#c-hooks-gemini", Choice).value == "on")
        row = next(r for r in scr.query(EnabledRow) if r.agent == "gemini")
        await settle(pilot, lambda: "status hooks: installed" in text(row.query_one(".r-desc")))
        scr.query_one("#c-hooks-gemini", Choice).focus()
        await pilot.press("right")
        await settle(pilot, lambda: client.settings.managed_agent_hooks == [])
        assert ("agent.hooks.remove", {"agent": "gemini"}) in client.calls


async def test_an_agent_with_settings_keeps_its_rows_when_it_is_not_found():
    client = client_with(AIDER)
    client.settings = client.settings.model_copy(update={"disabled_agents": ["aider"]})
    app = app_of(client)
    async with app.run_test(size=(130, 60)) as pilot:
        scr = await open_page(app, pilot, "act:settings:agents")
        await settle(pilot, lambda: scr.query("#c-enabled-aider"))
        assert scr.query_one("#c-enabled-aider", Choice).value == "off"
        row = next(r for r in scr.query(EnabledRow) if r.agent == "aider")
        assert "Not on your PATH" in text(row.query_one(".r-desc"))
        assert "Aider" not in text(scr.query_one("#ag-available", Static))


async def test_an_acp_agent_shares_one_process_and_lists_its_models():
    """v2.14: the two rows of an agent that chats through ACP (settings/acp_rows.py)."""
    from textual.widgets import OptionList

    from pepo.tui.screens.forms import FormButton

    client = client_with(GEMINI)
    client.agent_models["gemini"] = {
        "agent": "gemini",
        "current": "gemini-pro",
        "detail": None,
        "models": [
            {"id": "gemini-pro", "name": "Gemini Pro", "current": True},
            {"id": "gemini-flash", "name": "gemini-flash", "current": False},
        ],
    }
    app = app_of(client)
    copied: list[str] = []
    app.copy_to_clipboard = copied.append  # type: ignore[method-assign]
    async with app.run_test(size=(130, 70)) as pilot:
        scr = await open_page(app, pilot, "act:settings:agents")
        await settle(pilot, lambda: scr.query("#c-shared-gemini"))
        assert not scr.query("#c-shared-claude") and not scr.query("#models-codex")
        shared = scr.query_one("#c-shared-gemini", Choice)
        assert shared.value == "off"  # off unless the person turns it on
        shared.focus()
        await pilot.press("left")
        await settle(pilot, lambda: client.settings.acp_shared_servers == ["gemini"])
        scr.query_one("#models-gemini", FormButton).action_press()
        await settle(pilot, lambda: app.screen is not scr)
        assert ("agent.models", {"agent": "gemini"}) in client.calls
        rows = [str(o.prompt) for o in app.screen.query_one(OptionList).options]
        assert rows == ["* gemini-pro  Gemini Pro", "  gemini-flash"]
        await pilot.press("down", "enter")
        await settle(pilot, lambda: copied == ["gemini-flash"])
        # an agent that names no models says why
        client.agent_models["gemini"] = {"agent": "gemini", "models": [], "detail": "signed out"}
        scr.query_one("#models-gemini", FormButton).action_press()
        await pilot.pause(0.3)
        assert app.screen is scr
