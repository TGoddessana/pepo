"""v2.9 lane 3, docs/08 section 4: Settings > Notifications (switches, sound, test) and the skill
panel of Settings > Orchestration (state per agent, Install / Update / Replace with pepo's)."""

from __future__ import annotations

import pytest
from textual.widgets import OptionList, Static

from pepo.tui.screens.forms import Choice, FormButton
from pepo.tui.settings import SectionSpec, SettingsContext
from pepo.tui.settings.screen import SettingsScreen
from pepo.tui.settings.skill_panel import SkillPanel, skill_badge
from pepo.tui.widgets.palette import collect
from tests.tui.v29_lane3 import equip, loaded, make_app, new_client, settle


async def open_section(app, pilot, section):
    await loaded(app)
    next(i for i in collect(app) if i.key == f"act:settings:{section}").run(app)
    await settle(pilot, lambda: isinstance(app.screen, SettingsScreen) and app.screen.ctx.loaded)
    await settle(pilot, lambda: app.screen.query(f"#sec-{section}"))
    return app.screen


def text(widget) -> str:
    return " ".join(str(w.render()) for w in widget.query(Static))


# ------------------------------------------------------------------ Notifications


async def test_notifications_page_words_and_switches(tmp_path, monkeypatch):
    monkeypatch.delenv("PEPO_NO_NOTIFY", raising=False)
    client = new_client()
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        scr = await open_section(app, pilot, "notifications")
        body = text(scr)
        for word in (
            "Enable notifications",
            "Native system notifications for background events.",
            "Agent task complete",
            "A coding agent finishes and becomes idle.",
            "Agent needs input",
            "A coding agent asks for permission or has a question.",
            "Terminal bell",
            "A background terminal emits a bell character.",
            "Suppress while focused",
            "Skip notifications when the triggering worktree is already visible.",
            "Notification sound",
        ):
            assert word in body, word
        # orca's defaults: everything on but the bell
        values = {
            sub: scr.query_one(f"#c-notifications-{sub}", Choice).value
            for sub in (
                "enabled",
                "agent_task_complete",
                "agent_needs_input",
                "terminal_bell",
                "suppress_when_focused",
            )
        }
        assert values == {
            "enabled": "on",
            "agent_task_complete": "on",
            "agent_needs_input": "on",
            "terminal_bell": "off",
            "suppress_when_focused": "on",
        }
        bell = scr.query_one("#c-notifications-terminal_bell", Choice)
        bell.focus()
        await pilot.press("left")  # On
        await settle(pilot, lambda: client.settings.notifications.terminal_bell)
        sent = [p for m, p in client.calls if m == "settings.update"][-1]
        assert sent["notifications"]["terminal_bell"] is True
        assert sent["notifications"]["enabled"] is True  # the whole object goes, with the change


async def test_turning_the_master_switch_off_disables_the_others(tmp_path):
    client = new_client()
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        scr = await open_section(app, pilot, "notifications")
        master = scr.query_one("#c-notifications-enabled", Choice)
        master.focus()
        await pilot.press("right")  # Off
        await settle(pilot, lambda: not client.settings.notifications.enabled)
        await settle(
            pilot, lambda: scr.query_one("#c-notifications-agent_task_complete", Choice).disabled
        )
        assert scr.query_one("#n-test", FormButton).disabled


async def test_the_sound_list_and_a_refusal(tmp_path):
    client = new_client()
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        scr = await open_section(app, pilot, "notifications")
        lst = scr.query_one("#n-sounds", OptionList)
        ids = [lst.get_option_at_index(i).id for i in range(lst.option_count)]
        assert ids[:2] == ["none", "system"]
        assert lst.get_option_at_index(lst.highlighted).id == "system"
        lst.focus()
        lst.highlighted = 0
        await pilot.press("enter")  # None
        await settle(pilot, lambda: client.settings.notifications.sound is None)
        client.refuse_settings = "only a person in pepo's app can change settings"
        lst.highlighted = 1
        await pilot.press("enter")
        row = lst.parent
        await settle(pilot, lambda: "only a person" in str(row.query_one(".r-error").render()))
        assert lst.get_option_at_index(lst.highlighted).id == "none"  # the old value is back


async def test_send_test_notification(tmp_path):
    client = new_client()
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        scr = await open_section(app, pilot, "notifications")
        await pilot.click("#n-test")
        await settle(pilot, lambda: client.notified == 1)
        await settle(pilot, lambda: "Test notification sent." in text(scr))


async def test_pepo_no_notify_is_said_on_the_master_switch(tmp_path, monkeypatch):
    monkeypatch.setenv("PEPO_NO_NOTIFY", "1")
    client = new_client()
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        scr = await open_section(app, pilot, "notifications")
        assert "PEPO_NO_NOTIFY is set, so no notification is shown." in text(scr)


# ------------------------------------------------------------------ the skill panel


def panel_state(panel, agent):
    return str(panel.query_one(f"#sk-pepo-orchestration-{agent} .sk-state").render())


async def mount_panel(app, pilot):
    """The panel in a settings section of its own, as lane 2 puts it into Orchestration."""
    from textual.app import ComposeResult

    from pepo.tui.settings import register_section
    from pepo.tui.settings.rows import SectionBody

    class Body(SectionBody):
        def compose_rows(self) -> ComposeResult:
            yield SkillPanel(self.ctx, "pepo-orchestration", "Orchestration skill", "Hand off.")

    register_section(SectionSpec("skill-test", "ai", "Skill test", factory=lambda c: Body(c, "S")))
    await loaded(app)
    next(i for i in collect(app) if i.key == "act:settings:skill-test").run(app)
    await settle(
        pilot, lambda: isinstance(app.screen, SettingsScreen) and app.screen.query(SkillPanel)
    )
    return app.screen.query_one(SkillPanel)


@pytest.fixture(autouse=True)
def _drop_the_test_section():
    yield
    from pepo.tui.settings import REGISTRY

    REGISTRY.sections.pop("skill-test", None)


async def test_the_panel_installs_for_each_agent_and_shows_the_folder(tmp_path):
    from pepo.skills import library

    client = new_client()
    paths = equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        panel = await mount_panel(app, pilot)
        await settle(pilot, lambda: panel_state(panel, "claude") == "Not installed")
        assert panel_state(panel, "codex") == "Not installed"
        assert "Writes to" in text(panel) and "skills/pepo-orchestration" in text(panel)
        await pilot.click("#sk-pepo-orchestration-claude .sk-do")
        await settle(pilot, lambda: panel_state(panel, "claude") == "Installed")
        assert library.is_installed(paths, "pepo-orchestration", "claude")
        assert panel_state(panel, "codex") == "Not installed"  # the other agent is untouched
        call = next(p for m, p in client.calls if m == "skills.install")
        assert call == {"names": ["pepo-orchestration"], "agents": ["claude"], "replace": False}


async def test_the_panel_offers_update_and_replace_with_pepos(tmp_path):
    from pepo.skills import library

    client = new_client()
    paths = equip(client, tmp_path)
    library.install(paths, ["pepo-orchestration"], ["claude"])
    stub = paths.skills_home / "pepo-orchestration" / "SKILL.md"
    stub.write_text(stub.read_text() + "\nold wording\n")  # another version's stub
    foreign = paths.agent_home / ".agents" / "skills" / "pepo-orchestration"
    # codex reads the canonical folder (outdated too): make the canonical other instead
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        panel = await mount_panel(app, pilot)
        await settle(pilot, lambda: panel_state(panel, "claude") == "Update available")
        button = panel.query_one("#sk-pepo-orchestration-claude .sk-do", FormButton)
        assert str(button.render()).strip() == "Update"
        await pilot.click("#sk-pepo-orchestration-claude .sk-do")
        await settle(pilot, lambda: panel_state(panel, "claude") == "Installed")
    assert not foreign.exists()


async def test_other_means_replace_and_the_old_folder_is_kept(tmp_path):
    client = new_client()
    paths = equip(client, tmp_path)
    mine = paths.agent_home / ".claude" / "skills" / "pepo-orchestration"
    mine.mkdir(parents=True)
    (mine / "SKILL.md").write_text("---\nname: someone-elses\n---\nmy own skill\n")
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        panel = await mount_panel(app, pilot)
        await settle(
            pilot,
            lambda: "A different skill already uses this name" in panel_state(panel, "claude"),
        )
        button = panel.query_one("#sk-pepo-orchestration-claude .sk-do", FormButton)
        assert str(button.render()).strip() == "Replace with pepo's"
        assert ".pepo-skill-backups" in text(panel)  # it says where the old folder goes
        await pilot.click("#sk-pepo-orchestration-claude .sk-do")
        await settle(pilot, lambda: panel_state(panel, "claude") == "Installed")
    backups = list((paths.skills_home.parent / ".pepo-skill-backups").iterdir())
    assert len(backups) == 1 and "my own skill" in (backups[0] / "SKILL.md").read_text()


async def test_a_refused_install_shows_why(tmp_path):
    client = new_client()
    equip(client, tmp_path)
    client.refuse_install = "only a person in pepo's app can install skills"
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        panel = await mount_panel(app, pilot)
        await settle(pilot, lambda: panel_state(panel, "claude") == "Not installed")
        await pilot.click("#sk-pepo-orchestration-claude .sk-do")
        await settle(pilot, lambda: "only a person" in str(panel.query_one(".sk-error").render()))
        assert panel_state(panel, "claude") == "Not installed"


async def test_the_menu_badge_is_update_available_or_review_skill_never_not_installed(tmp_path):
    from pepo.skills import library

    client = new_client()
    paths = equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(130, 50)):
        await loaded(app)
        ctx = SettingsContext(app)
        await app.shell.refresh_skills()
        assert skill_badge(ctx, "pepo-orchestration") is None  # not installed: no badge (orca)
        library.install(paths, ["pepo-orchestration"], ["claude"])
        stub = paths.skills_home / "pepo-orchestration" / "SKILL.md"
        stub.write_text(stub.read_text() + "\nold\n")
        await app.shell.refresh_skills()
        assert skill_badge(ctx, "pepo-orchestration") == "Update available"
        library.install(paths, ["pepo-orchestration"], ["claude"])
        other = paths.agent_home / ".claude" / "skills" / "pepo-cli"
        other.mkdir(parents=True)
        (other / "SKILL.md").write_text("---\nname: x\n---\n")
        await app.shell.refresh_skills()
        assert skill_badge(ctx, "pepo-cli") == "Review skill"
        assert skill_badge(ctx, "pepo-orchestration") is None


async def test_the_orchestration_menu_row_gets_the_skill_pill(tmp_path):
    from pepo.skills import library

    client = new_client()
    paths = equip(client, tmp_path)
    library.install(paths, ["pepo-orchestration"], ["claude"])
    stub = paths.skills_home / "pepo-orchestration" / "SKILL.md"
    stub.write_text(stub.read_text() + "\nold\n")
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        await loaded(app)
        await settle(pilot, lambda: app.shell.skills)
        next(i for i in collect(app) if i.key == "act:settings").run(app)
        await settle(
            pilot, lambda: isinstance(app.screen, SettingsScreen) and app.screen.ctx.loaded
        )
        scr = app.screen
        assert scr.specs["orchestration"].badge is not None
        lst = scr.query_one("#st-list", OptionList)
        labels = [str(lst.get_option_at_index(i).prompt) for i in range(lst.option_count)]
        assert any("Orchestration" in x and "Update available" in x for x in labels), labels
