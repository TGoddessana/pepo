"""The P5 data pages in the TUI (docs/11 section 7), with Textual's Pilot on the real services."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from textual.widgets import Input, OptionList, Static, TextArea

from pepo.settings import read_settings, update_settings
from pepo.tui import ext
from pepo.tui.plugins import p5_data
from pepo.tui.screens.forms import Choice
from pepo.tui.screens.p5_dialogs import (
    AgentPicks,
    AskScreen,
    McpServerScreen,
    SignInScreen,
    TextScreen,
)
from pepo.tui.screens.sessions import SessionSearchScreen, TranscriptScreen
from pepo.tui.settings.fields import ActionRow
from pepo.tui.settings.screen import SettingsScreen
from pepo.tui.widgets.palette import collect
from tests.tui.test_people import settle
from tests.tui.v29_lane1_support import isolated_env, list_ids  # noqa: F401

from . import fixtures as fx
from .tui_support import bridge, make_app, open_section, press, quiet, words

NOW = int(time.time() * 1000)
HOUR = 3_600_000
CODEX_ID = "0199dddd-0000-7000-8000-00000000000c"


def agent_dict(sid: str, **kw: Any) -> dict[str, Any]:
    from pepo.contracts.models import AgentSession

    return AgentSession(id=sid, agent="claude", mode="terminal", created_at=NOW, **kw).model_dump(
        mode="json"
    )


def text_of(body: Any, selector: str) -> str:
    return words(body.query_one(selector, Static))


# ---------------------------------------------------------------- the settings page


async def test_the_four_sections_are_real_pages(tmp_path):
    _d, client = await bridge(tmp_path)
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        await open_section(app, pilot, "stats")
        scr = app.screen
        assert isinstance(scr, SettingsScreen)
        ids = list_ids(scr)
        for section in ("mcp-servers", "accounts", "session-history", "stats"):
            assert section in ids
        lst = scr.query_one("#st-list", OptionList)
        names = [str(lst.get_option_at_index(i).prompt) for i in range(lst.option_count)]
        assert not any("P5" in n for n in names)
        keys = {i.key for i in collect(app)}
        assert {
            "act:settings:stats",
            "act:settings:accounts",
            "act:settings:mcp-servers",
            "act:settings:session-history",
            "p5:sessions",
        } <= keys


async def test_stats_section_counters_tracking_and_tables(tmp_path):
    d, client = await bridge(tmp_path)
    home = d.paths.agent_home
    fx.claude_session(
        home / ".claude", "s1", client.worktrees[0].path, NOW - HOUR, [("a", "b"), ("c", "d")]
    )
    fx.codex_session(
        home / ".codex",
        CODEX_ID,
        "/other/api",
        NOW - HOUR,
        [("a", "b")],
        limits={
            "primary": {"used_percent": 61, "window_minutes": 300, "resets_in_seconds": 86_400},
            "plan_type": "plus",
        },
    )
    app = make_app(client)
    async with app.run_test(size=(130, 60)) as pilot:
        body = await open_section(app, pilot, "stats")
        assert "Start your first agent to begin tracking" in text_of(body, "#st-counters")
        assert "Start tracking tokens" in text_of(body, "#st-summary")
        assert "Codex  System default  (plus)" in text_of(body, "#st-limits") and "61%" in text_of(
            body, "#st-limits"
        )
        row = body.query_one("#st-track-claude", ActionRow)
        assert "Off" in words(row.query_one(".a-state")) and "Enable" in words(row.button("toggle"))
        await press(pilot, row.button("toggle"))
        await settle(pilot, lambda: "Total tokens" in text_of(body, "#st-summary"))
        assert read_settings(d.paths).usage_enabled == {"claude": True}
        assert "Updated" in words(row.query_one(".a-state")) and "Turn off" in words(
            row.button("toggle")
        )
        assert "Sessions / Turns          1 / 2" in text_of(body, "#st-summary")
        assert "By model" in text_of(body, "#st-breakdown") and "claude-sonnet-4-5" in text_of(
            body, "#st-breakdown"
        )
        assert "Recent sessions" in text_of(body, "#st-sessions")
        # by project, in pepo's projects only: the worktree's project is named
        body.query_one("#st-breakdown-pick", Choice).focus()
        await pilot.press("right")
        await settle(pilot, lambda: "By project" in text_of(body, "#st-breakdown"))
        project = client.projects[0].name
        assert project in text_of(body, "#st-breakdown")
        await press(pilot, body.query_one("#st-track-codex", ActionRow).button("toggle"))
        await settle(pilot, lambda: "1 / 2" not in text_of(body, "#st-summary"))
        assert "2 / 3" in text_of(body, "#st-summary")
        body.query_one("#st-scope", Choice).focus()
        await pilot.press("right")
        await settle(
            pilot, lambda: "1 / 2" in text_of(body, "#st-summary")
        )  # the codex session ran elsewhere
        body.query_one("#st-provider", Choice).focus()
        await pilot.press("right", "right")
        await settle(
            pilot, lambda: "0 / 0" in text_of(body, "#st-summary")
        )  # Codex, pepo projects only
        # work an agent does shows up in the counters without a reload
        d.publish("agent.status", {"agent": agent_dict("as_1", state="working")})
        await settle(pilot, lambda: "Agents spawned  1" in text_of(body, "#st-counters"))
        assert "Tracking since" in text_of(body, "#st-counters")


async def test_session_history_section(tmp_path):
    d, client = await bridge(tmp_path)
    fx.claude_session(
        d.paths.agent_home / ".claude",
        "aaaa-1",
        client.worktrees[0].path,
        NOW - HOUR,
        [("fix the login timeout", "Raised it.")],
    )
    app = make_app(client)
    async with app.run_test(size=(130, 50)) as pilot:
        body = await open_section(app, pilot, "session-history")
        status = body.query_one("#sh-status", ActionRow)
        await press(pilot, status.button("rebuild"))
        await settle(pilot, lambda: "1 sessions listed" in words(status.query_one(".a-state")))
        assert body.query_one("#sh-enabled", Choice).value == "off"
        body.query_one("#sh-enabled", Choice).focus()
        await pilot.press("left")
        await settle(pilot, lambda: read_settings(d.paths).session_search_enabled)
        await settle(
            pilot, lambda: "1 of 1 sessions, 2 messages" in words(status.query_one(".a-state"))
        )
        clear = body.query_one("#sh-clear", ActionRow)
        assert "Turns off search and removes the searchable copy" in words(
            clear.query_one(".r-desc")
        )
        history = body.query_one("#c-session_search_history_days", Choice)
        history.focus()
        await pilot.press("right")
        await settle(pilot, lambda: read_settings(d.paths).session_search_history_days == 7)
        await pilot.press("left")
        await settle(pilot, lambda: read_settings(d.paths).session_search_history_days is None)
        # Clear asks first; No keeps everything
        await press(pilot, clear.button("clear"))
        await settle(pilot, lambda: isinstance(app.screen, AskScreen))
        assert "Clear search data on this computer?" in words(app.screen.query_one(".f-title"))
        await pilot.press("enter")  # the cursor is on Cancel
        await settle(pilot, lambda: isinstance(app.screen, SettingsScreen))
        assert read_settings(d.paths).session_search_enabled is True
        await press(pilot, clear.button("clear"))
        await settle(pilot, lambda: isinstance(app.screen, AskScreen))
        await press(pilot, app.screen.query_one("#ask-yes"))
        await settle(pilot, lambda: read_settings(d.paths).session_search_enabled is False)
        await settle(pilot, lambda: "1 sessions listed" in words(status.query_one(".a-state")))
        assert body.query_one("#sh-enabled", Choice).value == "off"
        # Open goes to the history page
        await press(pilot, body.query_one("#sh-open", ActionRow).button("open"))
        await settle(pilot, lambda: isinstance(app.screen, SessionSearchScreen))


async def test_accounts_section_add_use_rename_remove(tmp_path):
    d, client = await bridge(tmp_path)
    fx.claude_login(
        d.paths.agent_home, "own@example.test", state_file=d.paths.agent_home / ".claude.json"
    )
    app = make_app(client)
    async with app.run_test(size=(130, 60)) as pilot:
        body = await open_section(app, pilot, "accounts")
        default = body.query_one("#ac-claude-default", ActionRow)
        assert "own@example.test" in words(default.query_one(".r-desc")) and "Active" in words(
            default.query_one(".a-state")
        )
        # Add account: a terminal tab in the selected workspace runs the agent's own login in the
        # account's folder; the settings page closes so the person can use that terminal
        notes: list[str] = []
        app.notify = lambda message, **kw: notes.append(str(message))  # type: ignore[method-assign]
        await press(pilot, body.query_one("#ac-add-claude", ActionRow).button("add"))
        await settle(pilot, lambda: bool(p5_data.SIGN_INS.pending))
        await settle(pilot, lambda: not isinstance(app.screen, SettingsScreen))
        created = [p for m, p in client.calls if m == "terminal.create"][-1]
        assert created["argv"] == ["claude", "auth", "login", "--claudeai"]
        assert created["worktree_id"] in {w.id for w in client.worktrees}
        home = Path(created["env"]["CLAUDE_CONFIG_DIR"])
        assert home.is_dir() and home.parent.parent == d.paths.accounts / "claude"
        terminal_id, (_provider, _name, account) = next(iter(p5_data.SIGN_INS.pending.items()))
        assert any("Finish the Claude sign-in in this terminal" in n for n in notes)
        term = next(x for x in client.terminals if x.id == terminal_id)
        # the login ends without a sign-in (the person closed it): nothing is added, no folder stays
        await client.emit(
            "terminal.changed",
            {"terminal": {**term.model_dump(mode="json"), "status": "exited", "exit_code": 1}},
        )
        await settle(
            pilot, lambda: any("did not finish, so no account was added" in n for n in notes)
        )
        assert not home.parent.exists() and p5_data.SIGN_INS.pending == {}
        # again, and this time the login writes its sign-in before it ends
        body = await open_section(app, pilot, "accounts")
        await press(pilot, body.query_one("#ac-add-claude", ActionRow).button("add"))
        await settle(pilot, lambda: bool(p5_data.SIGN_INS.pending))
        terminal_id, (_provider, _name, account) = next(iter(p5_data.SIGN_INS.pending.items()))
        created = [p for m, p in client.calls if m == "terminal.create"][-1]
        home = Path(created["env"]["CLAUDE_CONFIG_DIR"])
        fx.claude_login(home, "work@example.test", org="Work Inc")
        term = next(x for x in client.terminals if x.id == terminal_id)
        await client.emit(
            "terminal.changed",
            {"terminal": {**term.model_dump(mode="json"), "status": "exited", "exit_code": 0}},
        )
        await settle(pilot, lambda: any("Added work@example.test" in n for n in notes))
        body = await open_section(app, pilot, "accounts")
        row_id = f"#ac-claude-{account[:8]}"
        await settle(pilot, lambda: bool(body.query(row_id)))
        row = body.query_one(row_id, ActionRow)
        assert "work@example.test" in words(row.query_one(".r-title")) and "Work Inc" in words(
            row.query_one(".r-desc")
        )
        # Use: new agents get it; the row says Active
        await quiet(pilot, body)
        await press(pilot, body.query_one(row_id, ActionRow).button("use"))
        await settle(
            pilot,
            lambda: "New Claude agents use work@example.test" in text_of(body, "#ac-note-claude"),
        )
        assert d.service("accounts").selection("claude")[0] == account
        await quiet(pilot, body)
        row = body.query_one(row_id, ActionRow)
        assert "Active" in words(row.query_one(".a-state")) and not row.query("#b-use")
        # the switch policy is a plain setting
        policy = body.query_one("#c-account_switch_running_sessions", Choice)
        policy.focus()
        await pilot.press("right")
        await settle(
            pilot, lambda: read_settings(d.paths).account_switch_running_sessions == "restart"
        )
        # Rename
        await quiet(pilot, body)
        await press(pilot, body.query_one(row_id, ActionRow).button("rename"))
        await settle(pilot, lambda: isinstance(app.screen, TextScreen))
        app.screen.query_one(Input).value = "Work laptop"
        await pilot.press("enter")
        await settle(
            pilot,
            lambda: (
                bool(body.query(row_id))
                and "Work laptop" in words(body.query_one(row_id, ActionRow).query_one(".r-title"))
            ),
        )
        # Remove asks first
        await quiet(pilot, body)
        await press(pilot, body.query_one(row_id, ActionRow).button("remove"))
        await settle(pilot, lambda: isinstance(app.screen, AskScreen))
        await press(pilot, app.screen.query_one("#ask-yes"))
        await settle(pilot, lambda: not body.query(row_id))
        assert d.service("accounts").selection("claude")[0] is None
        assert not home.parent.exists()
        await settle(
            pilot,
            lambda: (
                "Active"
                in words(body.query_one("#ac-claude-default", ActionRow).query_one(".a-state"))
            ),
        )


@pytest.mark.parametrize(
    "section,method", [("accounts", "accounts.list"), ("mcp-servers", "mcp.list")]
)
async def test_a_page_that_closes_under_a_running_change_does_not_end_the_app(
    tmp_path, section, method
):
    """Closing Settings removes the page's parts one by one while the daemon may still be
    answering. The answer then had nothing to write on, and the error in the worker ended pepo."""
    _d, client = await bridge(tmp_path)
    app = make_app(client)
    async with app.run_test(size=(130, 60)) as pilot:
        body = await open_section(app, pilot, section)
        await quiet(pilot, body)
        state = await body.ctx.call(method)
        await body.remove_children()
        assert body.is_attached  # what the page's own check still says at that moment
        if section == "accounts":
            body.show_held("claude", {"held": []})
            work = body._call_and_draw("claude", "accounts.rename", {"provider": "claude"})
        else:
            body.note("words")
            work = body.draw(state)
        await body.run_worker(work).wait()
        await body.run_worker(body.draw(state)).wait()
        assert app.is_running and app._exception is None


async def test_accounts_cancelled_sign_in_and_held_sessions(tmp_path):
    d, client = await bridge(tmp_path)
    app = make_app(client)
    stopped: list[str] = []

    class Agents:
        async def stop(self, sid: str) -> None:
            stopped.append(sid)
            d.store.conn.execute("UPDATE agent_sessions SET ended_at=1 WHERE id=?", (sid,))

        async def launch(self, **kw: Any) -> Any:
            return SimpleNamespace(id="as_new")

    d.register_service("agents", Agents())
    async with app.run_test(size=(130, 60)) as pilot:
        body = await open_section(app, pilot, "accounts")
        # with no workspace to host a terminal, the command is shown for a shell instead
        app.state.worktrees.clear()
        await press(pilot, body.query_one("#ac-add-codex", ActionRow).button("add"))
        await settle(pilot, lambda: isinstance(app.screen, SignInScreen))
        sign = app.screen
        home = Path(sign.sign_in["home"])
        assert home.is_dir() and not any(m == "terminal.create" for m, _p in client.calls)
        assert "no workspace to open a terminal in" in words(sign.query_one("#si-body"))
        assert f"CODEX_HOME={home} codex login" in words(sign.query_one("#si-command"))
        await pilot.press("ctrl+s")  # too early: the login is not done
        await settle(
            pilot, lambda: "has not finished signing in" in words(sign.query_one("#si-status"))
        )
        await pilot.press("escape")
        await settle(pilot, lambda: isinstance(app.screen, SettingsScreen))
        assert not home.parent.exists()  # an abandoned sign-in leaves nothing
        await press(pilot, body.query_one("#ac-add-codex", ActionRow).button("add"))
        await settle(pilot, lambda: isinstance(app.screen, SignInScreen))
        fx.codex_auth(Path(app.screen.sign_in["home"]), "team@example.test", plan="team")
        await pilot.press("ctrl+s")
        await settle(pilot, lambda: isinstance(app.screen, SettingsScreen))
        await settle(
            pilot,
            lambda: any(
                "team@example.test" in words(r.query_one(".r-title"))
                for r in body.query_one("#ac-list-codex").query(ActionRow)
            ),
        )
        # an account, and a busy agent on System default
        sign_in = await d.invoke("accounts.add", {"provider": "claude"})
        fx.claude_login(Path(sign_in.home), "work@example.test")
        await d.invoke("accounts.finish", {"provider": "claude", "account_id": sign_in.account_id})
        d.store.conn.execute(
            "INSERT INTO agent_sessions(id, agent, mode, state, list_status, provider_session_id, prompt, created_at) VALUES ('as_busy','claude','terminal','working','working','conv','refactor the importer',?)",
            (NOW,),
        )
        d.publish("agent.status", {"agent": agent_dict("as_busy", state="working")})
        row_id = f"#ac-claude-{sign_in.account_id[:8]}"
        await settle(pilot, lambda: bool(body.query(row_id)))
        held = body.query_one("#ac-held-claude", ActionRow)
        assert held.display is False
        await quiet(pilot, body)
        await press(pilot, body.query_one(row_id, ActionRow).button("use"))
        await settle(
            pilot,
            lambda: (
                "1 Claude session is still on System default." in text_of(body, "#ac-note-claude")
            ),
        )
        assert "Busy  refactor the importer" in text_of(body, "#ac-note-claude") and stopped == []
        assert held.display is True
        await press(pilot, held.button("restart"))
        await settle(pilot, lambda: stopped == ["as_busy"])
        await settle(
            pilot,
            lambda: (
                "Restarting 1 Claude session on work@example.test"
                in text_of(body, "#ac-note-claude")
            ),
        )
        assert held.display is False


async def test_mcp_section_add_edit_off_import_remove(tmp_path):
    d, client = await bridge(tmp_path)
    home = d.paths.agent_home
    (home / ".claude").mkdir(parents=True)
    (home / ".codex").mkdir()
    (home / ".codex" / "config.toml").write_text('[mcp_servers.mine]\ncommand = "my-server"\n')
    app = make_app(client)
    async with app.run_test(size=(130, 60)) as pilot:
        body = await open_section(app, pilot, "mcp-servers")
        await settle(pilot, lambda: bool(body.query("#mc-none")))
        found = body.query_one("#mc-found").query(ActionRow)
        assert [r.title for r in found] == ["mine"] and "Codex" in words(
            found[0].query_one(".r-desc")
        )
        # Add server: a form
        await press(pilot, body.query_one("#mc-add", ActionRow).button("add"))
        await settle(pilot, lambda: isinstance(app.screen, McpServerScreen))
        form = app.screen
        form.query_one("#mf-name", Input).value = "docs"
        form.query_one("#mf-command", Input).value = 'npx -y "docs mcp"'
        form.query_one("#mf-pairs", TextArea).text = "DOCS_TOKEN=secret-value\nnot a pair"
        await pilot.press("ctrl+s")
        await settle(pilot, lambda: "Each line is KEY=VALUE" in words(form.query_one("#mf-status")))
        form.query_one("#mf-pairs", TextArea).text = "DOCS_TOKEN=secret-value"
        picks = form.query_one("#mf-agents", AgentPicks)
        picks.focus()
        await pilot.press("right", "space")  # Codex off
        assert picks.off == {"codex"}
        await pilot.press("ctrl+s")
        await settle(pilot, lambda: isinstance(app.screen, SettingsScreen))
        await settle(pilot, lambda: bool(body.query_one("#mc-servers").query(ActionRow)))
        row = body.query_one("#mc-servers").query(ActionRow)[0]
        detail = words(row.query_one(".r-desc"))
        assert row.title == "docs" and "npx -y docs mcp" in detail and "On: Claude" in detail
        assert (
            "Off: Codex" in detail and "Keys: DOCS_TOKEN" in detail and "secret-value" not in detail
        )
        assert json.loads((home / ".claude.json").read_text())["mcpServers"]["docs"] == {
            "command": "npx",
            "args": ["-y", "docs mcp"],
            "env": {"DOCS_TOKEN": "secret-value"},
        }
        assert "docs" not in (home / ".codex" / "config.toml").read_text()
        # Edit: the stored value is not shown, and stays when nothing is typed
        await quiet(pilot, body)
        await press(pilot, body.query_one("#mc-servers").query(ActionRow)[0].button("edit"))
        await settle(pilot, lambda: isinstance(app.screen, McpServerScreen))
        form = app.screen
        assert form.query_one(
            "#mf-pairs", TextArea
        ).text == "" and "Leave empty to keep: DOCS_TOKEN" in words(form.query_one("#mf-keep"))
        form.query_one("#mf-name", Input).value = "docs2"
        picks = form.query_one("#mf-agents", AgentPicks)
        picks.focus()
        await pilot.press("right", "space")  # Codex on again
        await pilot.press("ctrl+s")
        await settle(pilot, lambda: isinstance(app.screen, SettingsScreen))
        await settle(
            pilot,
            lambda: (
                bool(body.query_one("#mc-servers").query(ActionRow))
                and body.query_one("#mc-servers").query(ActionRow)[0].title == "docs2"
            ),
        )
        assert json.loads((home / ".claude.json").read_text())["mcpServers"]["docs2"]["env"] == {
            "DOCS_TOKEN": "secret-value"
        }
        assert "[mcp_servers.docs2]" in (home / ".codex" / "config.toml").read_text()
        # Turn off: out of the agents' files, still in the list
        row = body.query_one("#mc-servers").query(ActionRow)[0]
        await quiet(pilot, body)
        await press(pilot, body.query_one("#mc-servers").query(ActionRow)[0].button("off"))
        await settle(pilot, lambda: "docs2" not in (home / ".codex" / "config.toml").read_text())

        def off_row() -> bool:  # the rows are drawn again a moment after the change
            rows = body.query_one("#mc-servers").query(ActionRow)
            return (
                bool(rows)
                and bool(rows[0].query("#b-on"))
                and "Off" in words(rows[0].query_one(".a-state"))
            )

        await settle(pilot, off_row)
        row = body.query_one("#mc-servers").query(ActionRow)[0]
        assert "Turn on" in words(row.button("on"))
        # Move the server Codex already had into pepo's list
        await quiet(pilot, body)
        await press(pilot, body.query_one("#mc-found").query(ActionRow)[0].button("move"))
        await settle(
            pilot,
            lambda: (
                [r.title for r in body.query_one("#mc-servers").query(ActionRow)]
                == ["docs2", "mine"]
            ),
        )
        assert bool(body.query("#mc-found-none"))
        assert (
            json.loads((home / ".claude.json").read_text())["mcpServers"]["mine"]["command"]
            == "my-server"
        )
        # Remove asks first
        await quiet(pilot, body)
        await press(pilot, body.query_one("#mc-servers").query(ActionRow)[1].button("remove"))
        await settle(pilot, lambda: isinstance(app.screen, AskScreen))
        await press(pilot, app.screen.query_one("#ask-yes"))
        await settle(
            pilot,
            lambda: [r.title for r in body.query_one("#mc-servers").query(ActionRow)] == ["docs2"],
        )
        assert "mine" not in (home / ".codex" / "config.toml").read_text()
        # a refusal from the daemon shows in the form
        await press(pilot, body.query_one("#mc-add", ActionRow).button("add"))
        await settle(pilot, lambda: isinstance(app.screen, McpServerScreen))
        app.screen.query_one("#mf-name", Input).value = "bad name"
        app.screen.query_one("#mf-command", Input).value = "x"
        await pilot.press("ctrl+s")
        await settle(pilot, lambda: "server name" in words(app.screen.query_one("#mf-status")))
        await pilot.press("escape")


# ---------------------------------------------------------------- session history page


async def test_session_history_page_search_transcript_resume(tmp_path):
    d, client = await bridge(tmp_path)
    wt = client.worktrees[0]
    home = d.paths.agent_home
    fx.claude_session(
        home / ".claude",
        "aaaa-1",
        wt.path,
        NOW - 2 * HOUR,
        [("fix the login timeout", "Raised the loginTimeout to 30 seconds.")],
    )
    fx.codex_session(
        home / ".codex",
        CODEX_ID,
        "/other/place",
        NOW - HOUR,
        [("why does the importer crash", "It divides by zero.")],
    )
    launched: list[dict[str, Any]] = []

    class Agents:
        async def launch(self, **kw: Any) -> Any:
            launched.append(kw)
            return SimpleNamespace(id="as_resumed", terminal_id="term_r")

    d.register_service("agents", Agents())
    d.register_service("pty", object())
    app = make_app(client)
    notes: list[str] = []
    async with app.run_test(size=(120, 40)) as pilot:
        import asyncio

        await asyncio.wait_for(app.loaded.wait(), 5)
        app.notify = lambda message, **kw: notes.append(str(message))  # type: ignore[method-assign]
        next(i for i in collect(app) if i.key == "p5:sessions").run(app)
        await settle(pilot, lambda: isinstance(app.screen, SessionSearchScreen))
        scr = app.screen
        lst = scr.query_one(OptionList)
        await settle(pilot, lambda: lst.option_count == 2)
        first = str(lst.get_option_at_index(0).prompt)
        assert "why does the importer crash" in first and "Codex" in first and "2 msgs" in first
        assert "2 of 2 sessions" in words(scr.query_one("#ss-count"))
        # search is off: typing narrows by title, and says so
        scr.query_one(Input).value = "timeout"
        await settle(pilot, lambda: lst.option_count == 1)
        assert "Search inside sessions is off" in words(scr.query_one("#ss-note"))
        scr.query_one(Input).value = "seconds"
        await settle(pilot, lambda: lst.option_count == 0)
        assert "No sessions match." in words(scr.query_one("#ss-count"))
        # with the index on, the same word is found inside the conversation
        update_settings(d.paths, {"session_search_enabled": True})
        await d.invoke("sessions.reindex", {})
        scr.query_one(Input).value = "seconds raised"
        await settle(pilot, lambda: lst.option_count == 1)
        hit = str(lst.get_option_at_index(0).prompt)
        assert "fix the login timeout" in hit and "«" in hit
        assert words(scr.query_one("#ss-note")) == "" and "1 of 1 sessions match" in words(
            scr.query_one("#ss-count")
        )
        # filters: agent, scope
        scr.query_one(Input).value = ""
        await settle(pilot, lambda: lst.option_count == 2)
        await pilot.press("ctrl+a")
        await settle(
            pilot,
            lambda: lst.option_count == 1 and "agent: Claude" in words(scr.query_one("#ss-keys")),
        )
        await pilot.press("ctrl+a", "ctrl+a")
        await settle(pilot, lambda: lst.option_count == 2)
        # Enter opens the transcript
        await pilot.press("down", "enter")
        await settle(
            pilot,
            lambda: isinstance(app.screen, TranscriptScreen) and app.screen.session is not None,
        )
        ts = app.screen
        assert "fix the login timeout" in words(
            ts.query_one("#ts-title")
        ) and "claude --resume aaaa-1" in words(ts.query_one("#ts-meta"))
        msgs = [words(w) for w in ts.query(".ts-msg")]
        assert msgs == [
            "user\nfix the login timeout",
            "assistant\nRaised the loginTimeout to 30 seconds.",
        ]
        await pilot.press("ctrl+t")
        await settle(pilot, lambda: "tools: shown" in words(ts.query_one("#ts-keys")))
        # resume from the transcript: a pepo agent in that worktree, both pages close
        await pilot.press("ctrl+r")
        await settle(
            pilot, lambda: not isinstance(app.screen, (TranscriptScreen, SessionSearchScreen))
        )
        assert launched == [
            {"worktree_id": wt.id, "agent": "claude", "prompt": None, "resume": "aaaa-1"}
        ]
        assert any(f"Resumed in workspace {wt.id}" in n for n in notes)
        # a session from a folder pepo does not know: the reason and the command, the page stays
        p5_data.open_sessions(app, "importer")
        await settle(
            pilot,
            lambda: (
                isinstance(app.screen, SessionSearchScreen)
                and app.screen.query_one(OptionList).option_count == 1
            ),
        )
        await pilot.press("ctrl+r")
        await settle(
            pilot,
            lambda: any(
                "not a pepo workspace" in n and f"codex resume {CODEX_ID}" in n for n in notes
            ),
        )
        assert isinstance(app.screen, SessionSearchScreen)
        await pilot.press("escape")


# ---------------------------------------------------------------- palette and Home


async def test_palette_switches_accounts_and_home_shows_plan_usage(tmp_path):
    d, client = await bridge(tmp_path)
    sign_in = await d.invoke("accounts.add", {"provider": "claude"})
    fx.claude_login(Path(sign_in.home), "work@example.test")
    await d.invoke("accounts.finish", {"provider": "claude", "account_id": sign_in.account_id})
    app = make_app(client)
    notes: list[str] = []
    async with app.run_test(size=(130, 40)) as pilot:
        import asyncio

        await asyncio.wait_for(app.loaded.wait(), 5)
        app.notify = lambda message, **kw: notes.append(str(message))  # type: ignore[method-assign]
        collect(app)  # the first look loads the accounts
        await settle(
            pilot, lambda: p5_data.SWITCHER.state is not None and not p5_data.SWITCHER.loading
        )
        titles = {i.title: i for i in collect(app)}
        assert "Switch Claude account: work@example.test" in titles
        assert "Switch Claude account: System default" not in titles  # it is the selected one
        assert not any(t.startswith("Switch Codex account") for t in titles)  # nothing to switch to
        titles["Switch Claude account: work@example.test"].run(app)
        await settle(
            pilot, lambda: d.service("accounts").selection("claude")[0] == sign_in.account_id
        )
        await settle(
            pilot, lambda: any("New Claude agents use work@example.test" in n for n in notes)
        )
        assert "Switch Claude account: System default" in {i.title for i in collect(app)}
    # the Home block: a hint until an agent reports, then meters for the selected accounts
    section = p5_data.PlanUsageSection()
    await section.load(client)
    assert section.count() == 0 and section.hidden and section.rows(NOW, 60) == []
    payload = {
        "rate_limits": {"five_hour": {"used_percentage": 92}, "seven_day": {"used_percentage": 40}}
    }
    await d.invoke("usage.report-limits", {"payload": payload, "config_dir": sign_in.home})
    event = d.events_of("usage.updated")[-1]
    assert section.apply_event("usage.updated", event) is True and section.count() == 1
    assert section.hidden is False
    line = str(section.rows(NOW, 60)[0].prompt)
    assert (
        line.startswith("Claude ")
        and "5h [######] 92%" in line
        and "7d [##....] 40%" in line
        and "work@example.test" in line
    )
    assert section.apply_event("usage.updated", {"kind": "scan"}) is False
    # switching away: that reading is another account's now
    await d.invoke("accounts.select", {"provider": "claude", "account_id": None})
    assert (
        section.apply_event("usage.updated", d.events_of("usage.updated")[-1]) is True
        and section.count() == 0
    )
    assert any(
        isinstance(s, type) and s is p5_data.PlanUsageSection
        for s in ext.load_plugins().home_sections
    )


# ---------------------------------------------------------------- the demo (`pepo tui demo`)


async def test_demo_data_fills_every_page(tmp_path):
    """The demo client answers the same calls, so no page says "Could not load" there."""
    from pepo.tui import fake_p5_data
    from pepo.tui.fake_client import DEMO_NOW, FakeClient, demo_data

    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    fake_p5_data.install(client, now_ms=DEMO_NOW)
    app = make_app(client)
    async with app.run_test(size=(130, 60)) as pilot:
        body = await open_section(app, pilot, "stats")
        await settle(pilot, lambda: "Total tokens" in text_of(body, "#st-summary"))
        assert "Agents spawned  42" in text_of(body, "#st-counters")
        assert "Claude  work@example.test" in text_of(body, "#st-limits")
        await press(pilot, body.query_one("#st-track-codex", ActionRow).button("toggle"))
        await settle(pilot, lambda: "18 / 412" in text_of(body, "#st-summary"))
        body = await open_section(app, pilot, "accounts")
        await settle(pilot, lambda: bool(body.query("#ac-claude-acc-work")))
        await quiet(pilot, body)
        await press(pilot, body.query_one("#ac-claude-default", ActionRow).button("use"))
        await settle(
            pilot,
            lambda: "New Claude agents use System default" in text_of(body, "#ac-note-claude"),
        )
        body = await open_section(app, pilot, "mcp-servers")
        await settle(pilot, lambda: len(body.query_one("#mc-servers").query(ActionRow)) == 2)
        await press(pilot, body.query_one("#mc-add", ActionRow).button("add"))
        await settle(pilot, lambda: isinstance(app.screen, McpServerScreen))
        app.screen.query_one("#mf-name", Input).value = "x"
        app.screen.query_one("#mf-command", Input).value = "y"
        await pilot.press("ctrl+s")
        await settle(pilot, lambda: "This is the demo" in words(app.screen.query_one("#mf-status")))
        await pilot.press("escape")
        body = await open_section(app, pilot, "session-history")
        await settle(
            pilot,
            lambda: (
                "2 of 2 sessions"
                in words(body.query_one("#sh-status", ActionRow).query_one(".a-state"))
            ),
        )
        await press(pilot, body.query_one("#sh-open", ActionRow).button("open"))
        await settle(
            pilot,
            lambda: (
                isinstance(app.screen, SessionSearchScreen)
                and app.screen.query_one(OptionList).option_count == 2
            ),
        )
        app.screen.query_one(Input).value = "rounding"
        await settle(pilot, lambda: app.screen.query_one(OptionList).option_count == 1)
        await pilot.press("enter")
        await settle(
            pilot,
            lambda: (
                isinstance(app.screen, TranscriptScreen) and len(app.screen.query(".ts-msg")) == 2
            ),
        )
    for method in fake_p5_data.c.P5_DATA_METHODS:
        assert method in client.handlers or method in (
            "usage.report-limits",
            "accounts.finish",
            "accounts.cancel",
        ), method
