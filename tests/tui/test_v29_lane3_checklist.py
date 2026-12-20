"""v2.9 lane 3, docs/08 section 8 and section 11 scene 8: the setup checklist. What counts as done
for each of the seven steps, the sidebar row and its Hide, the Getting started window, the settings
top row, installing skills (and Replace with pepo's), and saving a setup script."""

from __future__ import annotations

import pytest
from textual.widgets import Input, Static

from pepo.contracts.models import Project, Worktree
from pepo.contracts.rpc import Settings
from pepo.skills import library
from pepo.tui.fake_client import DEMO_NOW, FakeClient, demo_data
from pepo.tui.onboarding import checklist
from pepo.tui.onboarding.checklist import STEP_IDS
from pepo.tui.onboarding.getting_started import GettingStartedScreen
from pepo.tui.settings import SettingsContext, all_sections
from pepo.tui.settings.screen import SettingsScreen
from pepo.tui.widgets.palette import collect
from pepo.tui.widgets.sidebar import Sidebar
from tests.tui.v29_lane3 import (
    add_project_window_is_up,
    closed_settings,
    equip,
    make_app,
    ready,
    settle,
)

M = 60_000


def bare_client(settings: Settings | None = None) -> FakeClient:
    """Nothing done: no projects, notifications off, no default agent."""
    data = demo_data()
    for key in ("projects", "worktrees", "agents", "terminals", "needs_you"):
        data[key] = []
    client = FakeClient(data, now_ms=DEMO_NOW)
    # an old user marked completed by the daemon (no page seen): the sidebar row shows
    client.settings = settings or closed_settings(step=-1)
    client.settings.notifications.enabled = False
    client.settings.notifications.agent_task_complete = False
    return client


def project(pid: str, path: str = "/src/x", **kw) -> Project:
    return Project(id=pid, name=pid, path=path, created_at=DEMO_NOW - M, **kw)


def worktree(wid: str, pid: str, main: bool) -> Worktree:
    return Worktree(
        id=wid,
        project_id=pid,
        name=wid,
        path=f"/w/{wid}",
        branch=wid,
        is_main=main,
        created_at=DEMO_NOW,
    )


async def done_of(app, pilot) -> dict[str, bool]:
    await ready(app, pilot)
    return app.shell.checklist.done()


async def test_nothing_done_in_a_bare_home(tmp_path):
    client = bare_client()
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        done = await done_of(app, pilot)
        assert list(done) == list(STEP_IDS) and not any(done.values())
        assert app.shell.checklist.count() == (0, 7)
        assert app.shell.checklist.first_open() == "notifications"


async def test_the_seven_done_rules(tmp_path, monkeypatch, tmp_path_factory):
    # 1 notifications: enabled and agent_task_complete, and the person did it (the defaults are on)
    # 2 default agent: any value, Blank Terminal too
    # 6 two projects; 7 a worktree that is not main
    repo = tmp_path_factory.mktemp("repo")
    (repo / "pepo.yaml").write_text("scripts:\n  setup: |\n    pnpm install\n")

    async def connected() -> str:
        return "connected"

    monkeypatch.setattr(checklist, "gh_status", connected)
    client = bare_client()
    client.projects = [project("a", str(repo)), project("b")]
    client.worktrees = [worktree("wa", "a", True), worktree("w2", "a", False)]
    client.settings.notifications.enabled = True
    client.settings.notifications.agent_task_complete = True
    client.settings.onboarding.checklist.notifications_done = True
    client.settings.default_agent = "blank"
    paths = equip(client, tmp_path)
    library.install(paths, None, ["claude"])  # both skills, for Claude Code (Auto means claude)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        done = await done_of(app, pilot)
        assert all(done.values()), done
        assert app.shell.checklist.count() == (7, 7)
        # all done: no row in the sidebar, no top row in the settings menu
        keys = [s.key for s in app.query_one(Sidebar)._specs]
        assert "setup:guide" not in keys
        assert "setup-guide" not in {s.id for s in all_sections(SettingsContext(app))}


async def test_each_rule_alone(tmp_path, monkeypatch):
    client = bare_client()
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await done_of(app, pilot)
        c = app.shell.checklist
        s = app.shell.settings
        # notifications: both switches, and the person turned them on or sent a test
        s.notifications.enabled = True
        s.notifications.agent_task_complete = True
        assert not c.done()["notifications"]
        s.onboarding.checklist.notifications_done = True
        assert c.done()["notifications"]
        s.notifications.agent_task_complete = False
        assert not c.done()["notifications"]
        s.notifications.agent_task_complete = True
        # one project is not "multiple repos"
        app.state.projects = {"a": project("a")}
        assert not c.done()["add-two-repos"]
        app.state.projects["b"] = project("b")
        assert c.done()["add-two-repos"]
        # a main worktree alone is not "two at once"
        app.state.worktrees = {"wm": worktree("wm", "a", True)}
        assert not c.done()["two-worktrees"]
        app.state.worktrees["w2"] = worktree("w2", "a", False)
        assert c.done()["two-worktrees"]
        # a setup script in the project's own settings counts
        app.state.projects["a"] = project("a", hook_settings={"setup_script": "make"})
        assert c.done()["setup-script"]
        # Linear counts without gh
        c.linear = True
        assert c.done()["task-sources"]


async def test_the_sidebar_row_shows_progress_and_hide_hides_it(tmp_path):
    client = bare_client()
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await done_of(app, pilot)
        sb = app.query_one(Sidebar)
        row = next(s for s in sb._specs if s.key == "setup:guide")
        assert str(row.lines[0][0]) == "Onboarding checklist" and str(row.lines[0][1]) == "0/7"
        hide = next(s for s in sb._specs if s.key == "setup:hide")
        assert str(hide.lines[0][0]).strip() == "Hide"
        # pick the Hide row: the sidebar asks the section, which writes checklist.sidebar_hidden
        await app.on_sidebar_selected(Sidebar.Selected("setup-hide", "", ""))
        await settle(pilot, lambda: client.settings.onboarding.checklist.sidebar_hidden)
        await settle(pilot, lambda: "setup:guide" not in [s.key for s in sb._specs])
        # hidden from the sidebar, still in the settings menu
        assert "setup-guide" in {s.id for s in all_sections(SettingsContext(app))}


async def test_progress_follows_what_changes(tmp_path):
    client = bare_client()
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await done_of(app, pilot)
        sb = app.query_one(Sidebar)

        def progress() -> str:
            row = next(s for s in sb._specs if s.key == "setup:guide")
            return str(row.lines[0][1])

        assert progress() == "0/7"
        await client.call("settings.update", {"default_agent": "claude"})
        await settle(pilot, lambda: progress() == "1/7")
        n = client.settings.notifications.model_dump() | {
            "enabled": True,
            "agent_task_complete": True,
        }
        ob = client.settings.onboarding.model_dump(mode="json")
        ob["checklist"]["notifications_done"] = True
        await client.call("settings.update", {"notifications": n, "onboarding": ob})
        await settle(pilot, lambda: progress() == "2/7")


async def test_the_row_opens_getting_started_at_the_first_open_step(tmp_path):
    client = bare_client()
    client.settings.notifications.enabled = True  # step 1 is done
    client.settings.notifications.agent_task_complete = True
    client.settings.onboarding.checklist.notifications_done = True
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        await done_of(app, pilot)
        await app.on_sidebar_selected(Sidebar.Selected("setup-guide", "", ""))
        await settle(pilot, lambda: isinstance(app.screen, GettingStartedScreen))
        scr = app.screen
        await settle(pilot, lambda: scr.current == "default-agent")
        names = " ".join(str(w.render()) for w in scr.query(Static))
        assert "Getting started" in names and "Choose your default agent" in names
        assert "Finish the core workflows" in names
        await pilot.press("escape")
        await settle(pilot, lambda: not isinstance(app.screen, GettingStartedScreen))


async def test_scene8_install_skills_installs_both_and_the_step_is_done(tmp_path):
    client = bare_client()
    client.settings.default_agent = "claude"
    paths = equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        await done_of(app, pilot)
        app.shell.open_getting_started("agent-capabilities")
        await settle(pilot, lambda: isinstance(app.screen, GettingStartedScreen))
        scr = app.screen
        await settle(pilot, lambda: scr.query("#gs-skills"))
        body = " ".join(str(w.render()) for w in scr.query(Static))
        assert "Agent Orchestration" in body and "pepo CLI" in body and "Not installed" in body
        assert not app.shell.checklist.done()["agent-capabilities"]
        await pilot.click("#gs-skills")
        await settle(pilot, lambda: app.shell.checklist.done()["agent-capabilities"])
        assert library.is_installed(paths, "pepo-orchestration", "claude")
        assert library.is_installed(paths, "pepo-cli", "claude")
        await settle(pilot, lambda: not scr.query("#gs-skills"))


async def test_scene8_a_different_folder_with_the_same_name_gets_replace(tmp_path):
    client = bare_client()
    client.settings.default_agent = "claude"
    paths = equip(client, tmp_path)
    other = paths.agent_home / ".claude" / "skills" / "pepo-cli"
    other.mkdir(parents=True)
    (other / "SKILL.md").write_text("---\nname: mine\n---\nkeep me\n")
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        await done_of(app, pilot)
        app.shell.open_getting_started("agent-capabilities")
        await settle(pilot, lambda: isinstance(app.screen, GettingStartedScreen))
        scr = app.screen
        await settle(pilot, lambda: scr.query("#gs-skills-replace"))
        await pilot.click("#gs-skills")  # Install the one that is missing; the other waits
        await settle(pilot, lambda: library.is_installed(paths, "pepo-orchestration", "claude"))
        assert not library.is_installed(paths, "pepo-cli", "claude")
        assert (other / "SKILL.md").read_text().endswith("keep me\n")  # nothing replaced yet
        await settle(pilot, lambda: scr.query("#gs-skills-replace"))
        await pilot.click("#gs-skills-replace")
        await settle(pilot, lambda: app.shell.checklist.done()["agent-capabilities"])
    kept = list((paths.skills_home.parent / ".pepo-skill-backups").iterdir())
    assert len(kept) == 1 and "keep me" in (kept[0] / "SKILL.md").read_text()


async def test_the_setup_script_is_saved_into_the_project(tmp_path):
    client = bare_client()
    client.projects = [project("web", "/src/none")]
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        await done_of(app, pilot)
        app.state.projects = {p.id: p for p in client.projects}
        app.shell.open_getting_started("setup-script")
        await settle(pilot, lambda: isinstance(app.screen, GettingStartedScreen))
        scr = app.screen
        await settle(pilot, lambda: scr.query("#gs-script"))
        field = scr.query_one("#gs-script", Input)
        assert field.value == "pnpm install"  # prefilled
        await pilot.click("#gs-save-script")
        await settle(pilot, lambda: any(m == "project.update" for m, _ in client.calls))
        call = next(p for m, p in client.calls if m == "project.update")
        assert call["project_id"] == "web"
        assert call["hook_settings"]["setup_script"] == "pnpm install"
        assert (
            call["hook_settings"]["command_source"] == "local-only"
        )  # nothing committed to mix with
        await settle(pilot, lambda: app.shell.checklist.done()["setup-script"])


async def test_without_a_project_the_setup_script_step_says_to_add_one(tmp_path):
    client = bare_client()
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        await done_of(app, pilot)
        app.shell.open_getting_started("setup-script")
        await settle(pilot, lambda: isinstance(app.screen, GettingStartedScreen))
        await settle(pilot, lambda: app.screen.query("#gs-add-project"))
        assert "Add a project first" in " ".join(str(w.render()) for w in app.screen.query(Static))


async def test_notifications_step_turns_them_on(tmp_path):
    client = bare_client()
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        await done_of(app, pilot)
        app.shell.open_getting_started("notifications")
        await settle(pilot, lambda: isinstance(app.screen, GettingStartedScreen))
        await settle(pilot, lambda: app.screen.query("#gs-notify"))
        await pilot.click("#gs-notify")
        await settle(pilot, lambda: app.shell.checklist.done()["notifications"])
        assert client.settings.notifications.terminal_bell is True  # orca's four on


async def test_add_project_and_try_it_out_open_their_windows(tmp_path):
    from pepo.tui.screens.new_project import NewProjectScreen

    client = bare_client()
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        await done_of(app, pilot)
        app.shell.open_getting_started("add-two-repos")
        await settle(pilot, lambda: isinstance(app.screen, GettingStartedScreen))
        await settle(pilot, lambda: app.screen.query("#gs-add-project"))
        await pilot.click("#gs-add-project")
        await add_project_window_is_up(app, pilot)
        assert isinstance(app.screen, NewProjectScreen)


async def test_the_settings_top_row_shows_progress_while_unfinished(tmp_path):
    client = bare_client()
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        await done_of(app, pilot)
        next(i for i in collect(app) if i.key == "act:settings").run(app)
        await settle(
            pilot, lambda: isinstance(app.screen, SettingsScreen) and app.screen.ctx.loaded
        )
        scr = app.screen
        spec = scr.specs["setup-guide"]
        assert spec.title == "Onboarding checklist" and spec.group == "top"
        assert spec.badge(scr.ctx) == "0/7"
        await scr.open_section("setup-guide")
        await settle(pilot, lambda: scr.query("#sg-steps"))
        from textual.widgets import OptionList

        steps = scr.query_one("#sg-steps", OptionList)
        labels = [str(steps.get_option_at_index(i).prompt) for i in range(steps.option_count)]
        assert any("Turn on notifications" in x for x in labels)
        assert any("Work on two tasks at once" in x for x in labels)
        assert sum("Give agents pepo skills" in x for x in labels) == 1
        steps.focus()
        steps.highlighted = 1
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, GettingStartedScreen))


def test_keep_pytest_import():
    assert pytest
