"""P4 gaps in Settings (docs/09): the generator's agent, model, effort, extra arguments and
custom command, branch auto-rename and local base refresh, cleanup rules with Run rules now,
board sync, and a project's own cleanup rules."""

from types import SimpleNamespace as NS

from textual.widgets import OptionList

from pepo.contracts.rpc import Settings
from pepo.tui.screens.forms import Choice, FormButton
from pepo.tui.settings.fields import CommitInput, InfoLine
from pepo.tui.settings.sections.workspace import PickRow, policy_change, policy_view
from tests.tui.test_people import settle
from tests.tui.test_v29_lane1_bots_projects import hooks_calls, project_client
from tests.tui.test_v29_lane1_sections import type_in
from tests.tui.v29_lane1_support import make_app, make_client, open_section

AGENTS = [
    dict(id="claude", label="Claude", disabled=False, naming_only=False),
    dict(id="codex", label="Codex", disabled=False, naming_only=False),
    dict(id="amp", label="Amp", disabled=True, naming_only=True),
    dict(id="custom", label="Custom command", disabled=False, naming_only=False),
]


def assisted(client):
    asked = []

    def assist(p):
        asked.append(p)
        if p["action"] == "agents":
            return {"agents": AGENTS}
        return {
            "agent": p["agent"],
            "discovered": True,
            "models": [
                dict(id="gpt-a", label="GPT A", thinking=["low", "high"], default=True),
                dict(id="gpt-b", label="GPT B", thinking=[], default=False),
            ],
        }

    client.handlers["workspace.assist"] = assist

    def board(p):
        if p["action"] == "preview":
            return {
                "rows": [
                    dict(name="old one", outcome="removed"),
                    dict(name="idle one", outcome="archived"),
                    dict(name="busy", outcome="kept"),
                ]
            }
        return {
            "trigger": "run-now",
            "counts": dict(removed=2, archived=1, kept=4, failed=0),
            "rows": [],
        }

    client.handlers["workspace.board"] = board
    return asked


async def pick(app, pilot, body, key, index):
    """Open a PickRow's list and take the option at `index`."""
    body.query_one(f"#p-{key}", FormButton).focus()
    await pilot.press("enter")
    await settle(pilot, lambda: app.screen.query(OptionList) and len(app.screen_stack) > 2)
    options = app.screen.query_one(OptionList)
    labels = [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)]
    options.highlighted = index
    await pilot.press("enter")
    await pilot.pause(0.2)
    return labels


async def test_git_page_picks_generator_model_and_options():
    client = make_client()
    asked = assisted(client)
    app = make_app(client)
    async with app.run_test(size=(120, 120)) as pilot:
        scr, body = await open_section(app, pilot, "git")
        assert len(body.query(PickRow)) == 9  # agent, model, effort and one pair per action
        # orca's two switches, with its defaults
        assert client.settings.auto_rename_branch and not client.settings.refresh_local_base
        body.query_one("#c-auto_rename_branch", Choice).focus()
        await pilot.press("right")
        body.query_one("#c-refresh_local_base", Choice).focus()
        await pilot.press("left")
        await settle(pilot, lambda: client.settings.refresh_local_base)
        assert client.settings.auto_rename_branch is False
        # the agent list comes from the daemon, with what each one can do
        labels = await pick(app, pilot, body, "source_agent", 2)
        assert labels[0] == "Auto" and "Amp  (amp)  (disabled)  (branch names only)" in labels
        await settle(pilot, lambda: client.settings.source_agent == "codex")
        # the model list is asked of that agent, and shows its effort levels
        labels = await pick(app, pilot, body, "source_model", 1)
        assert dict(action="models", agent="codex") in asked
        assert labels == ["Default", "GPT A  (gpt-a)  low high", "GPT B  (gpt-b)"]
        await settle(pilot, lambda: client.settings.source_model == "gpt-a")
        await pick(app, pilot, body, "source_thinking", 3)
        await settle(pilot, lambda: client.settings.source_thinking == "high")
        # "Default" puts a choice back
        await pick(app, pilot, body, "source_model", 0)
        await settle(pilot, lambda: client.settings.source_model is None)
        # one action can use another agent than the rest
        await pick(app, pilot, body, "pr_agent", 1)
        await settle(pilot, lambda: client.settings.pr_agent == "claude")
        await pick(app, pilot, body, "pr_model", 2)
        assert asked[-1] == dict(action="models", agent="claude")
        await settle(pilot, lambda: client.settings.pr_model == "gpt-b")
        await type_in(pilot, body.query_one("#i-source_args", CommitInput), "--verbose")
        assert client.settings.source_args == "--verbose"
        await type_in(
            pilot, body.query_one("#i-source_custom_command", CommitInput), "llm -m x {prompt}"
        )
        assert client.settings.source_custom_command == "llm -m x {prompt}"
        await type_in(pilot, body.query_one("#i-branch_prompt", CommitInput), "Use a ticket id")
        assert client.settings.branch_prompt == "Use a ticket id"
        body.query_one("#c-pr_draft_default", Choice).focus()
        await pilot.press("left")
        await settle(pilot, lambda: client.settings.pr_draft_default)


async def test_cleanup_and_board_pages():
    client = make_client()
    assisted(client)
    app = make_app(client)
    async with app.run_test(size=(120, 80)) as pilot:
        scr, body = await open_section(app, pilot, "workspace-cleanup")
        assert client.settings.cleanup_inactive_action == "archive"
        body.query_one("#c-cleanup_inactive_action", Choice).focus()
        await pilot.press("right")
        await settle(pilot, lambda: client.settings.cleanup_inactive_action == "delete")
        await type_in(pilot, body.query_one("#i-cleanup_inactive_days", CommitInput), "45")
        assert client.settings.cleanup_inactive_days == 45
        # Preview matches: a dry run, named as one
        body.query_one("#b-preview", FormButton).focus()
        await pilot.press("enter")
        await settle(pilot, lambda: ("workspace.board", {"action": "preview"}) in client.calls)
        await pilot.pause(0.1)
        line = str(body.query_one("#cleanup-last", InfoLine).render())
        assert "Would delete 1 · archive 1 · keep 1. Nothing was changed." in line
        assert "old one, idle one" in line
        body.query_one("#b-run", FormButton).focus()
        await pilot.press("enter")
        await settle(pilot, lambda: ("workspace.board", {"action": "run"}) in client.calls)
        await pilot.pause(0.1)
        line = str(body.query_one("#cleanup-last", InfoLine).render())
        assert line == "Removed 2 · Archived 1 · Kept 4 · Failed 0"
        scr, body = await open_section(app, pilot, "workspace-board")
        assert client.settings.board_sync_task_status
        body.query_one("#c-board_sync_task_status", Choice).focus()
        await pilot.press("right")
        await settle(pilot, lambda: client.settings.board_sync_task_status is False)


async def test_project_page_owns_its_cleanup_rules():
    client = project_client()
    pid = client.projects[0].id
    app = make_app(client)
    async with app.run_test(size=(120, 120)) as pilot:
        scr, body = await open_section(app, pilot, f"project-{pid}")
        mode = body.query_one("#c-cleanup_mode", Choice)
        assert mode.value == "inherit"
        mode.focus()
        await pilot.press("right")
        await settle(pilot, lambda: client.projects_by_id[pid].cleanup_policy)
        assert hooks_calls(client)[-1] == {"project_id": pid, "cleanup_policy": {"mode": "off"}}
        # touching a rule makes the rules this project's own, seeded from the global ones
        body.query_one("#c-cleanup_merged", Choice).focus()
        await pilot.press("left")
        await settle(pilot, lambda: client.projects_by_id[pid].cleanup_policy["mode"] == "custom")
        rules = client.projects_by_id[pid].cleanup_policy["rules"]
        assert rules["merged"] is True and rules["bots"] is True and rules["inactive_days"] == 30
        await settle(pilot, lambda: mode.value == "custom")
        await type_in(pilot, body.query_one("#i-cleanup_days", CommitInput), "7")
        assert client.projects_by_id[pid].cleanup_policy["rules"]["unchanged_days"] == 7
        assert client.projects_by_id[pid].cleanup_policy["rules"]["merged"] is True
        mode.focus()
        await pilot.press("left", "left")
        await settle(
            pilot, lambda: hooks_calls(client)[-1]["cleanup_policy"] == {"mode": "inherit"}
        )


def test_project_policy_as_flat_rows():
    inherited = Settings(cleanup_merged=True, cleanup_days=3)
    view = policy_view(None, inherited)
    assert (
        view["cleanup_mode"] == "inherit" and view["cleanup_merged"] and view["cleanup_days"] == 3
    )
    custom = {"mode": "custom", "rules": {"merged": False, "unchanged_days": 9}}
    view = policy_view(custom, inherited)
    assert (view["cleanup_mode"], view["cleanup_merged"], view["cleanup_days"]) == (
        "custom",
        False,
        9,
    )
    assert view["cleanup_bots"] is True  # a rule the custom set does not name falls back
    assert policy_change(None, inherited, {"cleanup_mode": "off"}) == {"mode": "off"}
    assert policy_change(custom, inherited, {"cleanup_mode": "inherit"}) == {"mode": "inherit"}
    changed = policy_change(None, inherited, {"cleanup_days": "12"})
    assert changed["mode"] == "custom" and changed["rules"]["unchanged_days"] == 12
    assert changed["rules"]["merged"] is True and NS  # seeded from what was inherited
