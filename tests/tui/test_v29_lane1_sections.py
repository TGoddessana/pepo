"""v2.9 lane 1: the sections of Set Up, Workflows and Advanced. Each row sends only its own key,
and what it saves is what the daemon reads (tests/workspace/test_v29_lane1_workspace.py)."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Any

from textual.widgets import Static

from pepo.tui.screens.connect import ConnectScreen
from pepo.tui.screens.forms import Choice
from pepo.tui.settings import editor
from pepo.tui.settings.fields import ActionRow, CommitInput
from pepo.tui.settings.screen import SettingsScreen
from pepo.tui.settings.sections import advanced, terminal
from pepo.tui.settings.skill_panel import SkillPanel
from pepo.tui.widgets.panel import Panel
from tests.tui.test_people import settle
from tests.tui.v29_lane1_support import (  # noqa: F401
    fake_gh,
    isolated_env,
    make_app,
    make_client,
    open_section,
    updates,
)


def words(widget: Any) -> str:
    return str(widget.render())


def state_of(row: ActionRow) -> str:
    return words(row.query_one(".a-state"))


async def type_in(pilot: Any, field: CommitInput, text: str) -> None:
    field.focus()
    field.value = text
    await pilot.press("enter")
    await pilot.pause(0.1)


# ---------------------------------------------------------------------------------- General


async def test_general_workspace_rows_send_only_their_key(tmp_path):
    client = make_client()
    client.settings.from_env = {"workspace_dir": "PEPO_WORKSPACES"}
    app = make_app(client)
    async with app.run_test(size=(120, 50)) as pilot:
        scr, body = await open_section(app, pilot, "general")
        row = next(r for r in body.query("SettingRow") if r.key == "workspace_dir")
        assert "PEPO_WORKSPACES is set, so it wins" in words(row.query_one(".r-env"))
        field = body.query_one("#i-workspace_dir", CommitInput)
        await type_in(pilot, field, str(tmp_path / "ws"))
        assert updates(client) == [{"workspace_dir": str(tmp_path / "ws")}]
        await type_in(pilot, field, "")  # empty: the default comes back
        assert updates(client)[-1] == {"reset": ["workspace_dir"]}
        assert client.settings.workspace_dir is None
        body.query_one("#c-nest_workspaces", Choice).focus()
        await pilot.press("right")
        await settle(pilot, lambda: client.settings.nest_workspaces is False)
        assert updates(client)[-1] == {"nest_workspaces": False}


async def test_general_shows_only_the_confirmations_pepo_has_and_on_means_ask():
    client = make_client()
    app = make_app(client)
    async with app.run_test(size=(120, 50)) as pilot:
        scr, body = await open_section(app, pilot, "general")
        titles = [r.title for r in body.query("SettingRow")]
        assert "Deleting an automation" in titles
        # no action in the TUI to ask before: no switch that does nothing
        for gone in (
            "Deleting a workspace",
            "Deleting a chat",
            "Closing a running chat or terminal",
        ):
            assert gone not in titles
        ask = body.query_one("#c-skip_delete_automation_confirm", Choice)
        assert ask.value == "on"
        ask.focus()
        await pilot.press("right")
        await settle(pilot, lambda: client.settings.skip_delete_automation_confirm)
        assert updates(client) == [{"skip_delete_automation_confirm": True}]


async def test_general_cli_link_registers_in_a_folder_it_can_write_and_removes_only_its_own(
    tmp_path,
):
    client = make_client()
    app = make_app(client)
    blocked = tmp_path / "blocked"
    blocked.write_text("a file, so nothing can be made under it")
    first, second = blocked / "bin", tmp_path / "local-bin"
    async with app.run_test(size=(120, 50)) as pilot:
        scr, body = await open_section(app, pilot, "general")
        body.cli_dirs = [first, second]
        body.refresh_cli()
        row = body.query_one("#g-cli", ActionRow)
        assert state_of(row) == "Not registered" and row.button("register").display
        assert not row.button("remove").display
        row.button("register").action_press()
        await settle(pilot, lambda: (second / "pepo").is_symlink())
        launcher = Path(os.environ["PEPO_HOME"]) / "bin" / "pepo"
        assert os.readlink(second / "pepo") == str(launcher) and launcher.is_file()
        await settle(pilot, lambda: state_of(row) == "Registered")
        assert row.button("remove").display and not row.button("register").display
        row.button("remove").action_press()
        await settle(pilot, lambda: not (second / "pepo").exists())
        assert state_of(row) == "Not registered"
        # something that is not pepo's: left alone, and Register is not offered
        (second / "pepo").write_text("#!/bin/sh\n")
        body.refresh_cli()
        assert state_of(row) == "In the way" and not row.button("register").display
        assert "not pepo's link" in words(body.query_one("#g-cli-detail"))
        assert (second / "pepo").read_text() == "#!/bin/sh\n"


async def test_general_pepo_skill_installs_from_the_page():
    client = make_client()
    installed = {"claude": False}
    client.handlers["skills.list"] = lambda p: {
        "skills": [
            {
                "name": "pepo-cli",
                "installed": installed,
                "state": {"claude": "installed" if installed["claude"] else "missing"},
            }
        ]
    }

    def install(p: dict[str, Any]) -> dict[str, Any]:
        installed["claude"] = True
        return {"installed": []}

    client.handlers["skills.install"] = install
    app = make_app(client)
    async with app.run_test(size=(120, 50)) as pilot:
        scr, body = await open_section(app, pilot, "general")
        panel = next(p for p in body.query(SkillPanel) if p.skill == "pepo-cli")
        await settle(pilot, lambda: (panel.states or {}).get("claude") == "missing")
        panel.query_one("#sk-pepo-cli-claude .sk-do").action_press()
        await settle(pilot, lambda: (panel.states or {}).get("claude") == "installed")
        want = {"names": ["pepo-cli"], "agents": ["claude"], "replace": False}
        assert ("skills.install", want) in client.calls


async def test_deleting_an_automation_needs_one_press_when_the_confirmation_is_off():
    from pepo.tui.confirm import needs_confirm

    client = make_client()
    assert await needs_confirm(client, "skip_delete_automation_confirm") is True
    client.settings.skip_delete_automation_confirm = True
    assert await needs_confirm(client, "skip_delete_automation_confirm") is False
    client.handlers["settings.get"] = lambda p: (_ for _ in ()).throw(RuntimeError("down"))
    assert await needs_confirm(client, "skip_delete_automation_confirm") is True  # cannot tell: ask


# ---------------------------------------------------------------------------------- Integrations


async def test_github_card_says_missing_signed_out_or_signed_in(tmp_path, monkeypatch):
    client = make_client()
    app = make_app(client)
    async with app.run_test(size=(120, 50)) as pilot:
        scr, body = await open_section(app, pilot, "integrations")
        row = body.query_one("#i-github", ActionRow)
        await settle(pilot, lambda: "octo" in state_of(row))
        assert state_of(row) == "Signed in as octo"
        monkeypatch.setenv("PEPO_GH_BIN", str(fake_gh(tmp_path, "signed-out")))
        row.button("recheck").action_press()
        await settle(pilot, lambda: state_of(row) == "Not signed in")
        assert "gh auth login" in words(row.query_one(".r-error"))
        monkeypatch.setenv("PEPO_GH_BIN", str(tmp_path / "no-such-gh"))
        row.button("recheck").action_press()
        await settle(pilot, lambda: state_of(row) == "gh is not installed")
        assert "cli.github.com" in words(row.query_one(".r-error"))
        assert not [m for m, _ in client.calls if m.startswith("github")]


async def test_linear_card_shows_the_connector_and_opens_the_connect_window():
    client = make_client()
    client.handlers["connectors.list"] = lambda p: {
        "connectors": [
            {"id": "c1", "bot_id": "bot-scout", "kind": "linear", "label": "", "created_at": 1}
        ],
        "statuses": [{"connector_id": "c1", "state": "needs_token"}],
    }
    app = make_app(client)
    async with app.run_test(size=(120, 50)) as pilot:
        scr, body = await open_section(app, pilot, "integrations")
        row = body.query_one("#i-linear", ActionRow)
        await settle(pilot, lambda: state_of(row) == "needs a token")
        row.button("add").action_press()
        await settle(pilot, lambda: isinstance(app.screen, ConnectScreen))
        assert app.screen.fixed_kind == "linear"
        dim = [r.title for r in body.query(ActionRow) if r.id and r.id.startswith(("i-r-", "i-t-"))]
        assert dim == ["GitLab", "Bitbucket", "Azure DevOps", "Gitea", "GitLab", "Jira"]


async def test_linear_needs_a_bot_first():
    client = make_client(bots=False)
    client.handlers["bot.list"] = lambda p: {"bots": []}
    client.handlers["connectors.list"] = lambda p: {"connectors": [], "statuses": []}
    app = make_app(client)
    async with app.run_test(size=(120, 50)) as pilot:
        scr, body = await open_section(app, pilot, "integrations")
        row = body.query_one("#i-linear", ActionRow)
        await settle(pilot, lambda: state_of(row) == "Not connected")
        row.button("add").action_press()
        await settle(pilot, lambda: "Create a bot first" in words(row.query_one(".r-error")))


# ---------------------------------------------------------------------------------- Automations


async def test_automations_open_leaves_settings_and_shows_the_home_tab():
    client = make_client()
    app = make_app(client)
    async with app.run_test(size=(160, 40)) as pilot:
        await app.loaded.wait()
        app.query_one(Panel).select("connectors")
        scr, body = await open_section(app, pilot, "automations")
        text = " ".join(words(w) for w in body.query(Static))
        assert "Describe the work" in text and "pepo starts each run" in text
        assert "Review the results" in text
        body.query_one("#au-open", ActionRow).button("open").action_press()
        await settle(pilot, lambda: not isinstance(app.screen, SettingsScreen))
        assert app.query_one(Panel).active == "home"


# ---------------------------------------------------------------------------------- Terminal


async def test_terminal_rows_send_their_key(tmp_path):
    client = make_client()
    app = make_app(client)
    async with app.run_test(size=(120, 60)) as pilot:
        scr, body = await open_section(app, pilot, "terminal")
        await type_in(pilot, body.query_one("#i-terminal_default_shell", CommitInput), "/bin/sh")
        assert updates(client) == [{"terminal_default_shell": "/bin/sh"}]
        # a shell that is not there is refused (orca: "Shell not found")
        await type_in(pilot, body.query_one("#i-terminal_default_shell", CommitInput), "nosuchsh")
        row = next(r for r in body.query("SettingRow") if r.key == "terminal_default_shell")
        assert "Shell not found: nosuchsh" in words(row.query_one(".r-error"))
        assert len(updates(client)) == 1
        await type_in(pilot, body.query_one("#i-terminal_default_shell_args", CommitInput), "-i -l")
        assert updates(client)[-1] == {"terminal_default_shell_args": ["-i", "-l"]}
        await type_in(pilot, body.query_one("#i-terminal_default_shell_args", CommitInput), "")
        assert updates(client)[-1] == {"reset": ["terminal_default_shell_args"]}
        scroll = body.query_one("#c-terminal_scrollback_rows", Choice)
        assert scroll.value == "5000"  # pepo's own number until chosen
        scroll.focus()
        await pilot.press("right")
        await settle(pilot, lambda: client.settings.terminal_scrollback_rows == 10_000)
        assert updates(client)[-1] == {"terminal_scrollback_rows": 10_000}
        body.query_one("#c-terminal_scroll_on_input", Choice).focus()
        await pilot.press("right")
        await settle(pilot, lambda: client.settings.terminal_scroll_on_input is False)
        assert updates(client)[-1] == {"terminal_scroll_on_input": False}


async def test_terminal_sessions_list_stop_one_and_restart_the_host(monkeypatch):
    client = make_client()
    app = make_app(client)
    stopped: list[bool] = []
    monkeypatch.setattr(terminal.Hooks, "stop_pty_host", staticmethod(lambda: stopped.append(True)))
    async with app.run_test(size=(120, 60)) as pilot:
        scr, body = await open_section(app, pilot, "terminal")
        await settle(pilot, lambda: len(body.terminals) >= 2)
        running = [t.id for t in client.terminals if t.status == "running"]
        assert len(body.terminals) == len(running)
        first = running[0]
        row = body.query_one(f"#tm-{first}", ActionRow)
        row.button(f"stop-{first}").action_press()
        await settle(pilot, lambda: ("terminal.close", {"terminal_id": first}) in client.calls)
        # the host: Restart once only asks; twice ends every terminal and restarts it
        host = body.query_one("#tm-host", ActionRow)
        host.button("restart").action_press()
        await settle(pilot, lambda: "again" in state_of(host))
        assert stopped == []
        closed_before = [c for c in client.calls if c[0] == "terminal.close"]
        host.button("restart").action_press()
        await settle(pilot, lambda: stopped == [True])
        closed = [c for c in client.calls if c[0] == "terminal.close"]
        assert {p["terminal_id"] for _, p in closed} >= set(running)
        assert len(closed) > len(closed_before)


# ---------------------------------------------------------------------------------- Advanced


async def test_advanced_shows_the_daemon_restarts_it_after_asking_and_runs_doctor(monkeypatch):
    client = make_client()
    client.handlers["system.status"] = lambda p: {
        "pid": 4321,
        "uptime_ms": 3 * 3_600_000 + 5 * 60_000,
        "projects": 2,
        "terminals_running": 1,
        "agents_working": 0,
        "needs_you": 0,
    }
    restarted: list[int] = []
    monkeypatch.setattr(
        advanced.Hooks, "restart_daemon", staticmethod(lambda: restarted.append(1) or 777)
    )
    monkeypatch.setattr(advanced.Hooks, "run_doctor", staticmethod(lambda: "ok   tmux  fine"))
    app = make_app(client)
    async with app.run_test(size=(120, 60)) as pilot:
        scr, body = await open_section(app, pilot, "advanced")
        info = words(body.query_one("#ad-info"))
        await settle(pilot, lambda: "4321" in words(body.query_one("#ad-info")))
        info = words(body.query_one("#ad-info"))
        assert "fake" in info and "1.2.0" in info and "3h 05m" in info
        assert f"PEPO_HOME  {os.environ['PEPO_HOME']}" in info and "pepo.sock" in info
        restart = body.query_one("#ad-restart", ActionRow)
        restart.button("restart").action_press()
        await settle(pilot, lambda: "again" in state_of(restart))
        assert restarted == []
        restart.button("restart").action_press()
        await settle(pilot, lambda: restarted == [1])
        await settle(pilot, lambda: "777" in state_of(restart))
        body.query_one("#ad-doctor", ActionRow).button("doctor").action_press()
        await settle(pilot, lambda: "fine" in words(body.query_one("#ad-doctor-out")))


async def test_advanced_opens_settings_json_in_the_editor(monkeypatch):
    client = make_client()
    ran: list[list[str]] = []
    monkeypatch.setenv("EDITOR", "myedit -w")
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.setattr(editor, "RUN", lambda argv: ran.append(argv) or 0)
    app = make_app(client)
    monkeypatch.setattr(app, "suspend", lambda: contextlib.nullcontext())
    async with app.run_test(size=(120, 60)) as pilot:
        scr, body = await open_section(app, pilot, "advanced")
        body.query_one("#ad-open", ActionRow).button("open").action_press()
        await settle(pilot, lambda: bool(ran))
    assert ran == [["myedit", "-w", str(Path(os.environ["PEPO_HOME"]) / "settings.json")]]
