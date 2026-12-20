"""v2.9 lane 2: Settings > Agents and Chat UI (docs/08 section 4)."""

from __future__ import annotations

import asyncio

from textual.widgets import Input

from pepo.tui.fake_client import DEMO_NOW, FakeClient, demo_data
from pepo.tui.screens.forms import Choice, FormButton
from pepo.tui.settings.agent_rows import TextRow
from pepo.tui.settings.rows import SettingRow
from tests.tui.test_people import settle
from tests.tui.test_v29_settings_frame import app_of, open_page


def updates(client: FakeClient) -> list[dict]:
    return [p for m, p in client.calls if m == "settings.update"]


def without_codex(client: FakeClient) -> FakeClient:
    client.detected[1] = {**client.detected[1], "path": None, "version": None}
    return client


async def test_agents_lists_what_was_found_and_default_agent_resets_to_auto():
    client = without_codex(FakeClient(demo_data(), now_ms=DEMO_NOW))
    app = app_of(client)
    async with app.run_test(size=(120, 50)) as pilot:
        scr = await open_page(app, pilot, "act:settings:agents")
        await settle(pilot, lambda: "agent.detect" in client.methods_called())
        await pilot.pause(0.1)
        default = scr.query_one("#c-default_agent", Choice)
        # Auto, Blank Terminal, then only what was found (codex is not on the PATH)
        assert [v for _, v in default.options] == ["auto", "blank", "claude"]
        row = next(
            r for r in scr.query(SettingRow) if r.key == "disabled_agents" and r.title == "Codex"
        )
        assert "Not on your PATH" in str(row.query_one(".r-desc").render())
        default.focus()
        await pilot.press("right", "right")  # blank, then claude
        await settle(pilot, lambda: client.settings.default_agent == "claude")
        await pilot.press("left", "left")  # back to Auto: a reset, not a value
        await settle(pilot, lambda: client.settings.default_agent is None)
        assert updates(client)[-1] == {"reset": ["default_agent"]}


async def test_permissions_default_is_full_access_and_a_change_sends_only_that_key():
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = app_of(client)
    async with app.run_test(size=(120, 50)) as pilot:
        scr = await open_page(app, pilot, "act:settings:agents")
        perm = scr.query_one("#c-agent_permission_default", Choice)
        assert perm.value == "full-access"
        perm.focus()
        await pilot.press("up")  # one option up: Approve for me
        await settle(pilot, lambda: client.settings.agent_permission_default == "auto")
        assert updates(client) == [{"agent_permission_default": "auto"}]


async def test_one_agent_with_full_access_when_the_rest_is_off_shows_use_own_settings():
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    client.settings = client.settings.model_copy(
        update={
            "agent_permission_default": "own",
            "agent_permission_overrides": {"claude": "full-access"},
        }
    )
    app = app_of(client)
    async with app.run_test(size=(120, 50)) as pilot:
        scr = await open_page(app, pilot, "act:settings:agents")
        await settle(pilot, lambda: scr.query_one("#notice-claude").display)
        assert not scr.query_one("#notice-codex").display
        assert "Claude Code still has full access" in str(
            scr.query_one("#notice-claude .ag-notice-text").render()
        )
        scr.query_one("#own-claude", FormButton).post_message(
            FormButton.Pressed(scr.query_one("#own-claude", FormButton))
        )
        await settle(pilot, lambda: client.settings.agent_permission_overrides == {"claude": "own"})
        await settle(pilot, lambda: not scr.query_one("#notice-claude").display)


async def test_per_agent_override_command_arguments_and_off_switch():
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = app_of(client)
    async with app.run_test(size=(120, 50)) as pilot:
        scr = await open_page(app, pilot, "act:settings:agents")
        # permission override: cycles Default -> Ask for approval ...
        ov = scr.query_one("#c-agent_permission_overrides-claude", Choice)
        ov.focus()
        await pilot.press("right")
        await settle(pilot, lambda: client.settings.agent_permission_overrides == {"claude": "ask"})
        await pilot.press("left")  # back to Default: the entry goes away
        await settle(pilot, lambda: client.settings.agent_permission_overrides == {})
        # Command and Arguments: Enter saves; empty puts the default back
        cmd = scr.query_one("#t-agent_cmd_overrides-claude", Input)
        cmd.focus()
        cmd.value = "/opt/bin/claude"
        await pilot.press("enter")
        await settle(
            pilot, lambda: client.settings.agent_cmd_overrides == {"claude": "/opt/bin/claude"}
        )
        args = scr.query_one("#t-agent_default_args-claude", Input)
        args.focus()
        args.value = "--verbose --add-dir '/tmp/a b'"
        await pilot.press("enter")
        await settle(
            pilot,
            lambda: (
                client.settings.agent_default_args
                == {"claude": ["--verbose", "--add-dir", "/tmp/a b"]}
            ),
        )
        cmd.focus()
        cmd.value = ""
        await pilot.press("enter")
        await settle(pilot, lambda: client.settings.agent_cmd_overrides == {})
        # On / Off
        off = scr.query_one("#c-enabled-codex", Choice)
        off.focus()
        await pilot.press("right")
        await settle(pilot, lambda: client.settings.disabled_agents == ["codex"])
        # a refusal puts the line back
        client.refuse_settings = "only a person"
        cmd.focus()
        cmd.value = "x"
        await pilot.press("enter")
        row = next(
            r for r in scr.query(TextRow) if r.entry == "claude" and r.key == "agent_cmd_overrides"
        )
        await settle(pilot, lambda: "only a person" in str(row.query_one(".r-error").render()))


async def test_chat_ui_switch_is_the_same_key_as_open_agents_as():
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = app_of(client)
    async with app.run_test(size=(120, 40)) as pilot:
        scr = await open_page(app, pilot, "act:settings:chat-ui")
        assert "Chat UI is off" in str(scr.query_one("#sec-chat-ui .r-title").render())
        scr.query_one("#cu-flip", FormButton).post_message(
            FormButton.Pressed(scr.query_one("#cu-flip", FormButton))
        )
        await settle(pilot, lambda: client.settings.agent_default_surface == "chat")
        await settle(
            pilot, lambda: "Chat UI is on" in str(scr.query_one("#sec-chat-ui .r-title").render())
        )
        assert updates(client) == [{"agent_default_surface": "chat"}]


# ------------------------------------------------------------------ where the page's choices are used


async def new_workspace_picker(client: FakeClient):
    from textual.widgets import Select

    from pepo.tui.screens.new_workspace import NewWorkspaceScreen

    app = app_of(client)
    return app, NewWorkspaceScreen, Select


async def test_new_workspace_offers_what_was_found_and_picks_the_default_agent():
    from textual.widgets import Select

    from pepo.tui.screens.new_workspace import NO_AGENT, NewWorkspaceScreen

    async def picks(default: str | None, expected: str) -> None:
        client = FakeClient(demo_data(), now_ms=DEMO_NOW)
        client.settings = client.settings.model_copy(update={"default_agent": default})
        app = app_of(client)
        async with app.run_test(size=(160, 50)) as pilot:
            await asyncio.wait_for(app.loaded.wait(), 5)
            app.action_new_workspace()
            await settle(pilot, lambda: isinstance(app.screen, NewWorkspaceScreen))
            await settle(pilot, lambda: app.screen.query_one("#nw-agent", Select).value == expected)

    await picks(None, "claude")  # Auto: the first found
    await picks("codex", "codex")
    await picks("blank", NO_AGENT)  # Blank Terminal: a shell only
    # an agent that is turned off, or not on the PATH, is not offered
    client = without_codex(FakeClient(demo_data(), now_ms=DEMO_NOW))
    app = app_of(client)
    async with app.run_test(size=(160, 50)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        app.action_new_workspace()
        await settle(pilot, lambda: isinstance(app.screen, NewWorkspaceScreen))
        await pilot.pause(0.1)
        picker = app.screen.query_one("#nw-agent", Select)
        assert [v for _, v in picker._options if v != Select.NULL][:1] == ["claude"]
        assert "codex" not in [v for _, v in picker._options]


async def test_new_workspace_opens_a_chat_when_open_agents_as_chat_and_the_agent_can():
    from pepo.tui.app import PepoApp  # noqa: F401
    from pepo.tui.screens.new_workspace import NewWorkspace

    for surface, agent, expected in (
        ("chat", "claude", "chat"),
        ("chat", "codex", "chat"),  # v2.12: Codex chats through its app-server
        ("chat", "aider", None),  # Aider has no structured session: a terminal
        ("terminal", "claude", None),
    ):
        client = FakeClient(demo_data(), now_ms=DEMO_NOW)
        client.settings = client.settings.model_copy(update={"agent_default_surface": surface})
        app = app_of(client)
        async with app.run_test(size=(160, 50)):
            await asyncio.wait_for(app.loaded.wait(), 5)
            project = app.state.sorted_projects()[0]
            await app.create_workspace(NewWorkspace(project.id, "w1", agent, None, None, None))
            launch = next(p for m, p in client.calls if m == "agent.launch")
            assert launch.get("mode") == expected, (surface, agent)


async def test_new_bot_lists_the_agents_found_and_starts_on_the_default():
    from pepo.tui.screens.new_bot import NewBotScreen

    client = without_codex(FakeClient(demo_data(), now_ms=DEMO_NOW))
    app = app_of(client)
    async with app.run_test(size=(160, 50)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        app.push_screen(NewBotScreen(client))
        await settle(pilot, lambda: isinstance(app.screen, NewBotScreen))
        await settle(
            pilot,
            lambda: [v for _, v in app.screen.query_one("#nb-agent", Choice).options] == ["claude"],
        )
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    client.settings = client.settings.model_copy(update={"default_agent": "codex"})
    app = app_of(client)
    async with app.run_test(size=(160, 50)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        app.push_screen(NewBotScreen(client))
        await settle(pilot, lambda: isinstance(app.screen, NewBotScreen))
        await settle(pilot, lambda: app.screen.query_one("#nb-agent", Choice).value == "codex")


async def test_orchestration_page_has_the_skill_depth_and_examples():
    from pepo.tui.settings.agent_rows import NumberRow
    from pepo.tui.settings.skill_panel import SkillPanel

    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = app_of(client)
    async with app.run_test(size=(120, 50)) as pilot:
        scr = await open_page(app, pilot, "act:settings:orchestration")
        panel = scr.query_one(SkillPanel)
        assert panel.skill == "pepo-orchestration"
        depth = scr.query_one("#c-nested_worker_max_depth", Choice)
        assert depth.value == "4"
        depth.focus()
        await pilot.press("right")
        await settle(pilot, lambda: client.settings.nested_worker_max_depth == 5)
        assert updates(client)[-1] == {"nested_worker_max_depth": 5}
        assert scr.query_one(NumberRow)
        assert "Use /pepo-orchestration to" in "".join(
            str(w.render()) for w in scr.query("UsageExample")
        )
