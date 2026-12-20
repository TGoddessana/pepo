"""v2.9 lane 3, docs/08 section 11 scenes 1, 2, 3 and 4: onboarding (first start, an old user,
Esc -> Skip, Set up later on the theme page), plus its pages (Yolo, GitHub page skipped, resume).
FakeClient only; skills and notifications are real code on temp folders."""

from __future__ import annotations

from textual.widgets import Static

from pepo.contracts.rpc import OnboardingChecklist, OnboardingState, Settings
from pepo.tui.fake_client import DEMO_NOW, FakeClient, demo_data
from pepo.tui.onboarding import OnboardingScreen, SkipConfirm, checklist
from pepo.tui.screens.forms import Choice, FormButton, OptionRows
from pepo.tui.screens.new_project import NewProjectScreen
from pepo.tui.widgets.palette import collect
from tests.tui.v29_lane3 import (
    add_project_window_is_up,
    equip,
    fresh_settings,
    loaded,
    make_app,
    new_client,
    page_title,
    ready,
    settle,
)


def empty_client(settings: Settings | None = None) -> FakeClient:
    data = demo_data()
    for key in ("projects", "worktrees", "agents", "terminals", "needs_you"):
        data[key] = []
    client = FakeClient(data, now_ms=DEMO_NOW)
    if settings is not None:
        client.settings = settings
    return client


async def onboarding(app, pilot) -> OnboardingScreen:
    await loaded(app)
    await settle(pilot, lambda: isinstance(app.screen, OnboardingScreen) and app.screen.page)
    return app.screen


async def next_page(pilot, scr, title: str) -> None:
    await pilot.press("enter")
    await settle(pilot, lambda: page_title(scr) == title)


async def test_scene1_first_start_five_pages_then_add_project(tmp_path):
    """A fresh PEPO_HOME: page 1 shows; after five pages the Add project window opens."""
    client = empty_client(fresh_settings())
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        scr = await onboarding(app, pilot)
        assert page_title(scr) == "How do you want to work with agents?"
        assert str(scr.query_one("#ob-count", Static).render()) == "1 of 5"
        assert not scr.query_one("#ob-back").display
        await next_page(pilot, scr, "Pick your default agent")
        await next_page(pilot, scr, "Make it feel like home")
        await next_page(pilot, scr, "Set up GitHub tasks")  # gh is not installed in tests
        await next_page(pilot, scr, "Set up notifications")
        assert not scr.query_one("#ob-later").display  # "Set up later" is not on the last page
        assert str(scr.query_one("#ob-next", FormButton).render()).startswith(
            "Add your first project"
        )
        await pilot.press("enter")
        await add_project_window_is_up(app, pilot)
        assert isinstance(app.screen, NewProjectScreen)
        s = client.settings
        assert s.onboarding.closed_at is not None and s.onboarding.outcome == "completed"
        assert s.default_agent == "claude" and s.agent_default_surface == "chat"
        n = s.notifications
        assert n.enabled and n.agent_task_complete and n.agent_needs_input and n.terminal_bell
        # Yolo was not touched: the permission default is left as it was
        assert s.agent_permission_default == "full-access"
        assert "agent_permission_default" not in [
            k for m, p in client.calls if m == "settings.update" for k in p
        ]


async def test_scene2_an_old_user_sees_no_onboarding_but_the_checklist_row(tmp_path):
    """The daemon marked them completed (no page seen): no onboarding, the sidebar row stays."""
    client = new_client(
        Settings(
            onboarding=OnboardingState(closed_at=1, outcome="completed", last_completed_step=-1)
        )
    )
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await ready(app, pilot)
        assert not isinstance(app.screen, OnboardingScreen)
        from pepo.tui.widgets.sidebar import Sidebar

        keys = [s.key for s in app.query_one(Sidebar)._specs]
        assert "setup:guide" in keys and "setup:hide" in keys
        # at the bottom, after PROJECTS and everything under it
        assert keys.index("setup:guide") > max(i for i, k in enumerate(keys) if k.startswith("wt:"))
        assert keys[-2:] == ["setup:guide", "setup:hide"]


async def test_after_a_real_onboarding_the_row_is_gone_on_the_next_start(tmp_path):
    from tests.tui.v29_lane3 import closed_settings

    client = new_client(closed_settings())
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await ready(app, pilot)
        from pepo.tui.widgets.sidebar import Sidebar

        assert "setup:guide" not in [s.key for s in app.query_one(Sidebar)._specs]


async def test_scene3_esc_then_skip_never_comes_back_and_the_palette_reopens_it(tmp_path):
    client = empty_client(fresh_settings())
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await onboarding(app, pilot)
        await pilot.press("escape")
        await settle(pilot, lambda: isinstance(app.screen, SkipConfirm))
        text = " ".join(str(w.render()) for w in app.screen.query(Static))
        assert "Skip onboarding?" in text and "It won't take long!" in text
        await pilot.click("#ob-skip-yes")
        await settle(pilot, lambda: not isinstance(app.screen, (OnboardingScreen, SkipConfirm)))
        ob = client.settings.onboarding
        assert ob.outcome == "dismissed" and ob.closed_at is not None
        assert ob.last_completed_step == -1 and ob.checklist.dismissed
        # a new connect does not bring it back
        await app._dispatch("tui.connected", {})
        await pilot.pause(0.2)
        assert not isinstance(app.screen, OnboardingScreen)
        # the palette entry shows it again and resets the record
        app.run_worker(next(i for i in collect(app) if i.key == "act:onboarding").run(app))
        await settle(pilot, lambda: isinstance(app.screen, OnboardingScreen) and app.screen.page)
        ob = client.settings.onboarding
        assert ob.closed_at is None and ob.outcome is None and not ob.checklist.dismissed


async def test_esc_then_keep_going_stays(tmp_path):
    client = empty_client(fresh_settings())
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        scr = await onboarding(app, pilot)
        await pilot.press("escape")
        await settle(pilot, lambda: isinstance(app.screen, SkipConfirm))
        await pilot.click("#ob-skip-no")
        await settle(pilot, lambda: app.screen is scr)
        assert client.settings.onboarding is None or client.settings.onboarding.closed_at is None


async def test_scene4_light_on_page_3_then_set_up_later_keeps_it(tmp_path):
    client = empty_client(fresh_settings())
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        scr = await onboarding(app, pilot)
        await next_page(pilot, scr, "Pick your default agent")
        await next_page(pilot, scr, "Make it feel like home")
        theme = scr.query_one("#ob-theme", Choice)
        theme.focus()
        theme.pick(2)  # System / Dark / Light
        await settle(pilot, lambda: client.settings.theme == "light")
        assert app.theme == "pepo-light"  # the page shows it at once
        await pilot.click("#ob-later")
        await settle(pilot, lambda: not isinstance(app.screen, OnboardingScreen))
        await add_project_window_is_up(app, pilot)  # no project yet: the Add project window
        s = client.settings
        assert s.theme == "light"
        assert s.onboarding.outcome == "completed" and s.onboarding.closed_at is not None
        assert s.onboarding.last_completed_step == 4


async def test_yolo_starts_on_and_is_written_only_when_touched(tmp_path):
    client = empty_client(fresh_settings())
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        scr = await onboarding(app, pilot)
        await next_page(pilot, scr, "Pick your default agent")
        await settle(pilot, lambda: scr.page.detected)
        yolo = scr.query_one("#ob-yolo", Choice)
        assert yolo.value == "on"
        agents = scr.query_one("#ob-agents", OptionRows)
        assert [o[0] for o in agents.options] == ["claude", "codex", "blank"]
        assert agents.value == "claude"  # the first one found is marked
        yolo.focus()
        yolo.pick(1)  # off
        await pilot.press("enter")  # focus is on the switch: Enter goes to the screen
        await settle(pilot, lambda: page_title(scr) == "Make it feel like home")
        assert client.settings.agent_permission_default == "own"
        assert client.settings.default_agent == "claude"


async def test_yolo_off_names_agents_that_still_have_full_access(tmp_path):
    client = empty_client(
        fresh_settings(
            agent_permission_default="own", agent_permission_overrides={"claude": "full-access"}
        )
    )
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        scr = await onboarding(app, pilot)
        await next_page(pilot, scr, "Pick your default agent")
        await settle(pilot, lambda: scr.page.detected)
        texts = lambda: " ".join(str(w.render()) for w in scr.page.query(Static))  # noqa: E731
        await settle(pilot, lambda: "Claude Code still has full access" in texts())
        await pilot.click(".ob-row FormButton")
        await settle(
            pilot, lambda: client.settings.agent_permission_overrides.get("claude") == "own"
        )
        await settle(pilot, lambda: "still has full access" not in texts())


async def test_page_4_is_skipped_when_gh_is_signed_in(tmp_path, monkeypatch):
    async def connected() -> str:
        return "connected"

    monkeypatch.setattr(checklist, "gh_status", connected)
    client = empty_client(fresh_settings())
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        scr = await onboarding(app, pilot)
        await next_page(pilot, scr, "Pick your default agent")
        await next_page(pilot, scr, "Make it feel like home")
        await next_page(pilot, scr, "Set up notifications")  # not "Set up GitHub tasks"
        assert client.settings.onboarding.last_completed_step == 3


async def test_it_resumes_after_the_last_completed_page(tmp_path):
    client = empty_client(
        fresh_settings(
            onboarding=OnboardingState(last_completed_step=1, checklist=OnboardingChecklist())
        )
    )
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        scr = await onboarding(app, pilot)
        assert page_title(scr) == "Make it feel like home"
        assert str(scr.query_one("#ob-count", Static).render()) == "3 of 5"
        await pilot.click("#ob-back")
        await settle(pilot, lambda: page_title(scr) == "Pick your default agent")


async def test_with_a_project_the_default_agent_opens_in_a_terminal(tmp_path):
    client = new_client(fresh_settings(default_agent="claude"))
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
        assert str(scr.query_one("#ob-next", FormButton).render()).startswith("Continue")
        await pilot.press("enter")
        await settle(pilot, lambda: any(m == "agent.launch" for m, _ in client.calls))
        launch = next(p for m, p in client.calls if m == "agent.launch")
        assert launch["agent"] == "claude" and launch["worktree_id"].startswith("wt-")
