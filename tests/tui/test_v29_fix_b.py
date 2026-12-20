"""v2.9 review fixes, lane B: an old daemon, the focus key, the default agent after onboarding, the
notifications step, the setup script's command source, light colours, section order and words,
search results that are headings or buttons, and keys for palette actions."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from textual import events
from textual.widgets import Static

from pepo.contracts.rpc import dump
from pepo.tui.fake_client import FakeClient
from pepo.tui.keymap import ACTIONS, BY_ID
from pepo.tui.onboarding import OnboardingScreen
from pepo.tui.onboarding.getting_started import GettingStartedScreen
from pepo.tui.settings import SettingsContext, all_sections
from pepo.tui.settings.screen import SettingsScreen, open_settings
from pepo.tui.theme import LIGHT_TOKENS, TOKENS, lighten_style
from pepo.tui.widgets.sidebar import Sidebar
from tests.tui.test_v29_lane3_checklist import bare_client, done_of, project
from tests.tui.v29_lane3 import (
    closed_settings,
    equip,
    fresh_settings,
    loaded,
    make_app,
    new_client,
    ready,
    settle,
)

OLD_NOTICE = (
    "pepo's daemon is older than this app. Restart it: pepo daemon stop, then pepo daemon start."
)


def notices(app) -> list[str]:
    return [n.message for n in app._notifications]


def old_daemon(client: FakeClient, *, hello: bool = True, key: bool = True) -> FakeClient:
    """A daemon of contract 2.8: its hello says so (when `hello`), and its settings.get has no
    "onboarding" key (when `key`)."""
    if hello:
        client.hello = {"contract_version": "2.8.0"}  # type: ignore[attr-defined]
    if key:
        client.handlers["settings.get"] = lambda p: {
            k: v for k, v in dump(client.settings).items() if k != "onboarding"
        }
    return client


# ------------------------------------------------------------------ 1: an old daemon


@pytest.mark.parametrize("hello,key", [(True, True), (True, False), (False, True)])
async def test_an_old_daemon_gets_no_onboarding_and_one_notice(tmp_path, hello, key):
    client = old_daemon(new_client(fresh_settings()), hello=hello, key=key)
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await loaded(app)
        await settle(pilot, lambda: OLD_NOTICE in notices(app))
        await pilot.pause(0.3)
        assert not isinstance(app.screen, OnboardingScreen)
        assert notices(app).count(OLD_NOTICE) == 1
        # no checklist row either, and the palette entries only say the same thing again
        assert "setup:guide" not in [s.key for s in app.query_one(Sidebar)._specs]
        assert not any(m == "settings.update" and "onboarding" in p for m, p in client.calls)
        await app.shell.replay_onboarding()
        app.shell.open_getting_started()
        await pilot.pause(0.1)
        assert not isinstance(app.screen, (OnboardingScreen, GettingStartedScreen))
        assert notices(app).count(OLD_NOTICE) == 1


async def test_a_new_daemon_shows_onboarding_as_before(tmp_path):
    client = new_client(fresh_settings())
    client.hello = {"contract_version": "2.9.0"}  # type: ignore[attr-defined]
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await loaded(app)
        await settle(pilot, lambda: isinstance(app.screen, OnboardingScreen))
        assert OLD_NOTICE not in notices(app)


# ------------------------------------------------------------------ 2: the focus key


async def test_the_focus_key_is_false_at_start_and_cleared_at_quit(tmp_path):
    client = new_client()
    # a former run left it True
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await loaded(app)
        await settle(pilot, lambda: app.state.layout_value.visible.get("focused") is False)
        app.post_message(events.AppFocus())
        await settle(pilot, lambda: app.state.layout_value.visible.get("focused") is True)
        assert client.layouts[app.state.layout_key].value.visible["focused"] is True
    # the app quit while the terminal had focus: the stored layout says False now
    assert client.layouts[app.state.layout_key].value.visible["focused"] is False


async def test_a_value_a_former_run_left_behind_is_reset_at_start(tmp_path):
    client = new_client()
    from pepo.contracts.rpc import LayoutValue

    key = "main"
    client._layout_set({"key": key, "value": LayoutValue(visible={"focused": True}).model_dump()})
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await loaded(app)
        await settle(pilot, lambda: client.layouts[key].value.visible.get("focused") is False)


# ------------------------------------------------------------------ 3: the default agent


def second_worktree(client: FakeClient) -> str:
    return next(w.id for w in client.worktrees if w.id != client.worktrees[0].id)


async def test_after_onboarding_a_chat_agent_opens_as_a_chat_in_the_selected_worktree(tmp_path):
    client = new_client(closed_settings(default_agent="claude", agent_default_surface="chat"))
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await ready(app, pilot)
        want = second_worktree(client)
        await app.open_worktree(want)
        await app.shell.open_default_agent()
        launch = next(p for m, p in client.calls if m == "agent.launch")
        assert launch == {"worktree_id": want, "agent": "claude", "mode": "chat"}


async def test_an_agent_that_cannot_chat_and_the_terminal_surface_open_in_a_terminal(tmp_path):
    client = new_client(closed_settings(default_agent="codex", agent_default_surface="chat"))
    paths = equip(client, tmp_path)
    assert paths
    found = [
        {"id": "codex", "name": "Codex", "command": "codex", "path": "/x/codex", "chat": False},
        {"id": "claude", "name": "Claude", "command": "claude", "path": "/x/c", "chat": True},
    ]
    client.handlers["agent.detect"] = lambda p: {"agents": found}
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await ready(app, pilot)
        await app.shell.open_default_agent()
        launch = next(p for m, p in client.calls if m == "agent.launch")
        assert launch["agent"] == "codex" and "mode" not in launch
        client.calls.clear()
        client.settings.default_agent = "claude"
        client.settings.agent_default_surface = "terminal"
        await client.call("settings.update", {"default_agent": "claude"})
        await settle(pilot, lambda: app.shell.settings.default_agent == "claude")
        app.shell.settings.agent_default_surface = "terminal"
        await app.shell.open_default_agent()
        launch = next(p for m, p in client.calls if m == "agent.launch")
        assert launch["agent"] == "claude" and "mode" not in launch


async def test_PEPO_DEFAULT_AGENT_wins_over_the_setting(tmp_path, monkeypatch):
    monkeypatch.setenv("PEPO_DEFAULT_AGENT", "codex")
    client = new_client(closed_settings(default_agent="claude"))
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await ready(app, pilot)
        await app.shell.open_default_agent()
        launch = next(p for m, p in client.calls if m == "agent.launch")
        assert launch["agent"] == "codex"


# ------------------------------------------------------------------ 4: the notifications step


async def test_notifications_are_not_done_on_a_fresh_install(tmp_path):
    client = bare_client()
    client.settings.notifications.enabled = True  # the defaults
    client.settings.notifications.agent_task_complete = True
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        done = await done_of(app, pilot)
        assert done["notifications"] is False


async def test_sending_a_test_notification_marks_the_step_done(tmp_path):
    client = bare_client()
    client.settings.notifications.enabled = True
    client.settings.notifications.agent_task_complete = True
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await done_of(app, pilot)
        open_settings(app, "notifications")
        await settle(
            pilot, lambda: isinstance(app.screen, SettingsScreen) and app.screen.query("#n-test")
        )
        await pilot.click("#n-test")
        await settle(pilot, lambda: app.shell.checklist.done()["notifications"])
        assert client.settings.onboarding.checklist.notifications_done is True


async def test_turning_the_master_switch_on_marks_the_step_done(tmp_path):
    client = bare_client()  # notifications off
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await done_of(app, pilot)
        open_settings(app, "notifications")
        await settle(
            pilot,
            lambda: (
                isinstance(app.screen, SettingsScreen)
                and app.screen.query("#c-notifications-enabled")
            ),
        )
        ctl = app.screen.query_one("#c-notifications-enabled")
        ctl.focus()
        await pilot.press("left")  # On
        await settle(pilot, lambda: client.settings.notifications.enabled)
        await settle(pilot, lambda: client.settings.onboarding.checklist.notifications_done)
        # the other switch is off: the step needs both
        assert not app.shell.checklist.done()["notifications"]


async def test_onboarding_page_five_marks_the_step_done(tmp_path):
    from tests.tui.test_v29_lane3_onboarding import empty_client, next_page, onboarding

    client = empty_client(fresh_settings())
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        scr = await onboarding(app, pilot)
        for title in (
            "Pick your default agent",
            "Make it feel like home",
            "Set up GitHub tasks",
            "Set up notifications",
        ):
            await next_page(pilot, scr, title)
        await pilot.press("enter")
        await settle(pilot, lambda: client.settings.onboarding.closed_at is not None)
        assert client.settings.onboarding.checklist.notifications_done is True


# ------------------------------------------------------------------ 5: the setup script's source


async def save_script_for(tmp_path, repo: Path) -> dict:
    client = bare_client()
    client.projects = [project("web", str(repo))]
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        await done_of(app, pilot)
        app.state.projects = {p.id: p for p in client.projects}
        app.shell.open_getting_started("setup-script")
        await settle(pilot, lambda: isinstance(app.screen, GettingStartedScreen))
        await settle(pilot, lambda: app.screen.query("#gs-script"))
        await pilot.click("#gs-save-script")
        await settle(pilot, lambda: any(m == "project.update" for m, _ in client.calls))
        return next(p for m, p in client.calls if m == "project.update")["hook_settings"]


async def test_saving_a_script_keeps_the_committed_hooks(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "orca.yaml").write_text("scripts:\n  archive: |\n    docker compose down\n")
    hooks = await save_script_for(tmp_path, repo)
    assert hooks["setup_script"] == "pnpm install" and hooks["command_source"] == "run-both"


async def test_saving_a_script_in_a_checkout_without_hooks_runs_it_alone(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    hooks = await save_script_for(tmp_path, repo)
    assert hooks["command_source"] == "local-only"


# ------------------------------------------------------------------ 6: light colours


def test_no_settings_or_onboarding_code_draws_with_ansi_colour_names():
    root = Path(__file__).resolve().parents[2] / "src" / "pepo" / "tui"
    named = re.compile(
        r"""style=["'](?:[a-z ]*\b)?(?:red|green|yellow|blue|cyan|magenta|white)\b"""
    )
    found = [
        f"{p.relative_to(root)}:{n}"
        for sub in ("settings", "onboarding")
        for p in (root / sub).rglob("*.py")
        for n, line in enumerate(p.read_text().splitlines(), 1)
        if named.search(line)
    ]
    assert found == []


def luminance(hex_: str) -> float:
    rgb = [int(hex_[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a: str, b: str) -> float:
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_status_tokens_in_a_row_and_the_bot_hues_read_on_the_light_background():
    from rich.style import Style

    from pepo.tui.widgets.bot_face import BOT_HUES

    for color in (
        TOKENS["status-needs"],
        TOKENS["status-working"],
        TOKENS["status-failed"],
        *BOT_HUES,
    ):
        mapped = lighten_style(Style(color=color))
        hex_ = mapped.color.get_truecolor().hex  # type: ignore[union-attr]
        for bg in ("pane-main", "pane-sidebar", "pane-row-focus"):
            assert contrast(hex_, LIGHT_TOKENS[bg]) >= 4.5, (color, hex_, bg)


# ------------------------------------------------------------------ 7, 8: order and words


async def test_workspace_cleanup_comes_before_integrations_and_subtitles_are_orcas(tmp_path):
    client = new_client(closed_settings())
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await ready(app, pilot)
        specs = all_sections(SettingsContext(app))
        setup = [s.id for s in specs if s.group == "setup"]
        assert (
            setup.index("general") < setup.index("workspace-cleanup") < setup.index("integrations")
        )
        words = {s.id: s.description for s in specs}
        assert words["general"] == "Workspace defaults, app setup, and maintenance."
        assert words["terminal"] == "Shells, renderer, sessions, and terminal behavior."
        assert words["shortcuts"] == "Keyboard shortcuts for common actions."
        assert words["chat-ui"] == "Choose how chats look and behave."
        assert (
            words["integrations"] == "Connect GitHub, GitLab, Linear, and source-hosting services."
        )
        assert words["advanced"] == "Low-level compatibility settings for troubleshooting."
        assert words["automations"] == (
            "Schedule agent work and choose whether Automations appears in the sidebar."
        )
        assert words["agents"] == "Manage AI agents, set a default, and customize commands."
        assert words["setup-guide"] == "Finish the onboarding checklist for core pepo workflows."


# ------------------------------------------------------------------ 9: search lands on headings and buttons


@pytest.mark.parametrize(
    "section,title",
    [
        ("orchestration", "How to use it"),
        ("automations", "How Automations work"),
        ("terminal", "Manage sessions"),
        ("notifications", "Send test notification"),
    ],
)
async def test_a_result_that_is_a_heading_or_a_button_is_found(tmp_path, section, title):
    client = new_client(closed_settings())
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 30)) as pilot:
        await ready(app, pilot)
        open_settings(app, section)
        await settle(
            pilot, lambda: isinstance(app.screen, SettingsScreen) and app.screen.ctx.loaded
        )
        await settle(pilot, lambda: app.screen._body(section) is not None)
        body = app.screen._body(section)
        assert body.focus_entry(title) is True


async def test_search_enter_puts_the_cursor_on_the_test_button(tmp_path):
    client = new_client(closed_settings())
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 30)) as pilot:
        await ready(app, pilot)
        open_settings(app, "notifications", "Send test notification")
        await settle(pilot, lambda: getattr(app.focused, "id", None) == "n-test")


# ------------------------------------------------------------------ 10: keys for palette actions


NEW_ACTIONS = {
    "onboarding.open": "act:onboarding",
    "getting_started.open": "act:getting-started",
    "bot.new": "act:new-bot",
    "bots_home.open": "act:bots-home",
    "group.new": "group:new",
    "automation.new": "automations:new",
}


def test_the_new_palette_actions_have_no_default_key():
    for aid, item in NEW_ACTIONS.items():
        a = BY_ID[aid]
        assert a.keys == () and a.run == f"palette:{item}" and a.editable
    assert len({a.id for a in ACTIONS}) == len(ACTIONS)


async def test_a_key_set_in_keybindings_json_runs_the_getting_started_action(tmp_path):
    client = new_client(closed_settings())
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        await ready(app, pilot)
        app.keys_path.parent.mkdir(parents=True, exist_ok=True)
        app.keys_path.write_text(json.dumps({"keybindings": {"getting_started.open": "ctrl+g"}}))
        app.reload_keymap()
        await pilot.press("ctrl+g")
        await settle(pilot, lambda: isinstance(app.screen, GettingStartedScreen))
        assert any("Getting started" in str(w.render()) for w in app.screen.query(Static))
