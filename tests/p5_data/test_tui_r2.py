"""Round 2 in the TUI, with Textual's Pilot on the real services (docs/11, sections marked 2차)."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

from textual.widgets import OptionList

from pepo.tui.plugins import p5_data
from pepo.tui.screens.p5_dialogs import AskScreen
from pepo.tui.screens.sessions import SessionSearchScreen, SubagentsScreen, TranscriptScreen
from tests.tui.test_people import settle
from tests.tui.v29_lane1_support import isolated_env  # noqa: F401

from . import agent_fixtures as af
from . import fixtures as fx
from .tui_support import bridge, make_app, press, words

NOW = int(time.time() * 1000)


async def _open(app: Any, pilot: Any, query: str = "") -> SessionSearchScreen:
    await asyncio.wait_for(app.loaded.wait(), 5)
    p5_data.open_sessions(app, query)
    await settle(pilot, lambda: isinstance(app.screen, SessionSearchScreen))
    return app.screen


async def test_session_history_lists_other_agents_and_deletes(tmp_path):
    d, client = await bridge(tmp_path)
    home = d.paths.agent_home
    fx.claude_session(
        home / ".claude", "aaaa-1", "/Users/me/acme/web", NOW - 5000, [("claude one", "ok")]
    )
    af.rovo(home)
    af.jcode(home)
    app = make_app(client)
    notes: list[str] = []
    async with app.run_test(size=(130, 40)) as pilot:
        scr = await _open(app, pilot)
        app.notify = lambda message, **kw: notes.append(str(message))  # type: ignore[method-assign]
        lst = scr.query_one(OptionList)
        await settle(pilot, lambda: lst.option_count == 3)
        shown = "\n".join(str(lst.get_option_at_index(i).prompt) for i in range(3))
        assert "Rovo Dev" in shown and "Jcode" in shown and "Claude" in shown
        assert "^D delete" in words(scr.query_one("#ss-keys"))
        # the agent filter steps through the agents that have sessions, in orca's order
        await pilot.press("ctrl+a")
        await settle(pilot, lambda: "agent: Claude" in words(scr.query_one("#ss-keys")))
        await pilot.press("ctrl+a")
        await settle(pilot, lambda: "agent: Rovo Dev" in words(scr.query_one("#ss-keys")))
        await settle(pilot, lambda: lst.option_count == 1)
        # delete asks first; Cancel has the cursor
        await pilot.press("ctrl+d")
        await settle(pilot, lambda: isinstance(app.screen, AskScreen))
        assert "Rovo board sync" in words(app.screen.query(".f-dim").first())
        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, SessionSearchScreen))
        assert (home / ".rovodev" / "sessions").is_dir() and lst.option_count == 1
        await pilot.press("ctrl+d")
        await settle(pilot, lambda: isinstance(app.screen, AskScreen))
        await press(pilot, app.screen.query_one("#ask-yes"))
        await settle(pilot, lambda: any("moved to the Trash" in n for n in notes))
        await settle(pilot, lambda: lst.option_count == 0)
        assert not any((home / ".rovodev" / "sessions").iterdir())
        assert any(Path(os.environ["PEPO_TRASH"]).iterdir())
        # an agent orca cannot delete either: said, nothing asked
        await pilot.press("ctrl+a")
        await settle(pilot, lambda: "agent: Jcode" in words(scr.query_one("#ss-keys")))
        await settle(pilot, lambda: lst.option_count == 1)
        await pilot.press("ctrl+d")
        await settle(pilot, lambda: any("cannot delete Jcode sessions" in n for n in notes))
        assert isinstance(app.screen, SessionSearchScreen)
        await pilot.press("escape")


async def test_subagent_transcripts_open_from_their_parent(tmp_path):
    d, client = await bridge(tmp_path)
    claude = d.paths.agent_home / ".claude"
    cwd = "/Users/me/acme/web"
    parent = fx.claude_session(
        claude, "pppp-1", cwd, NOW - 9000, [("plan the release", "Delegating.")]
    )
    sub = parent.parent / "pppp-1" / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-a1.jsonl").write_text(
        "".join(
            json.dumps(r) + "\n"
            for r in [
                fx.claude_user("a1", cwd, NOW - 8000, "audit the changelog"),
                fx.claude_assistant("a1", cwd, NOW - 7000, "Two entries are missing."),
            ]
        )
    )
    (sub / "agent-a1.meta.json").write_text(
        json.dumps({"description": "Audit changelog", "agentType": "Explore"})
    )
    app = make_app(client)
    async with app.run_test(size=(130, 40)) as pilot:
        scr = await _open(app, pilot)
        lst = scr.query_one(OptionList)
        await settle(pilot, lambda: lst.option_count == 1)
        assert "1 subagents" in str(lst.get_option_at_index(0).prompt)
        await pilot.press("enter")
        await settle(
            pilot,
            lambda: isinstance(app.screen, TranscriptScreen) and app.screen.session is not None,
        )
        assert "^U subagents (1)" in words(app.screen.query_one("#ts-keys"))
        await pilot.press("ctrl+u")
        await settle(
            pilot, lambda: isinstance(app.screen, SubagentsScreen) and len(app.screen.rows) == 1
        )
        row = str(app.screen.query_one(OptionList).get_option_at_index(0).prompt)
        assert "Audit changelog" in row and "Explore" in row and "running" in row
        await pilot.press("enter")
        await settle(
            pilot,
            lambda: (
                isinstance(app.screen, TranscriptScreen)
                and app.screen.subagent is not None
                and app.screen.session is not None
            ),
        )
        ts = app.screen
        assert words(ts.query_one("#ts-title")) == "Audit changelog"
        assert 'Subagent of "plan the release"' in words(ts.query_one("#ts-meta"))
        assert [words(w) for w in ts.query(".ts-msg")] == [
            "user\naudit the changelog",
            "assistant\nTwo entries are missing.",
        ]
        await pilot.press("escape", "escape", "escape", "escape")


async def test_stats_page_polling_switch_and_refresh(tmp_path, monkeypatch):
    """Stats & Usage: orca's "Claude usage polling" switch, Refresh usage against a stand-in
    provider, the asked reading and an account's error on the page; Muse has a tracking row."""
    from textual.widgets import Static

    from pepo.settings import read_settings
    from pepo.tui.settings.fields import ActionRow
    from pepo.usage import credentials as creds

    from .test_usage_r2 import Provider
    from .tui_support import open_section

    stand_in = Provider()
    monkeypatch.setenv("PEPO_CLAUDE_USAGE_URL", stand_in.base + "/api/oauth/usage")
    monkeypatch.setenv("PEPO_CODEX_USAGE_URL", stand_in.base + "/backend-api/wham/usage")
    try:
        d, client = await bridge(tmp_path)
        fake = creds.FakeCredentials()
        d.service("usage").poller.reader = fake
        d.service("usage").poller.stop()
        home = d.paths.agent_home
        fake.claude_logins[str(home / ".claude")] = creds.ClaudeLogin("tok-test", plan="pro")
        fake.codex_logins[str(home / ".codex")] = creds.CodexLogin("tok-test-2")
        stand_in.answers["/api/oauth/usage"] = (200, {"five_hour": {"utilization": 44}}, {})
        stand_in.answers["/backend-api/wham/usage"] = (401, {}, {})
        app = make_app(client)
        async with app.run_test(size=(130, 50)) as pilot:
            body = await open_section(app, pilot, "stats")
            polling = body.query_one("#st-polling", ActionRow)
            await settle(pilot, lambda: "On" in words(polling.query_one(".a-state")))
            assert body.query_one("#st-track-muse", ActionRow) is not None
            await press(pilot, body.query_one("#st-poll", ActionRow).button("refresh"))
            limits = body.query_one("#st-limits", Static)
            await settle(pilot, lambda: "44%" in words(limits))
            shown = words(limits)
            assert "Claude  System default  (pro)" in shown and "asked with your sign-in" in shown
            assert "Codex sign-in expired" in shown and "tok-test" not in shown
            await press(pilot, polling.button("toggle"))
            await settle(pilot, lambda: "Off" in words(polling.query_one(".a-state")))
            assert read_settings(d.paths).claude_oauth_usage_enabled is False
            assert "Turn on" in words(polling.button("toggle"))
    finally:
        stand_in.close()


async def test_accounts_page_round_two(tmp_path, monkeypatch):
    """AI Provider Accounts: the OpenCode and Devin groups, "Switch accounts automatically",
    Pause and Try first on an account, a stripped sign-in variable and the sign-ins pepo only
    reads."""
    from textual.widgets import Static

    from pepo.settings import read_settings
    from pepo.tui.settings.fields import ActionRow

    from .tui_support import open_section, quiet

    d, client = await bridge(tmp_path)
    home = d.paths.agent_home
    (home / ".grok").mkdir(parents=True)
    (home / ".grok" / "auth.json").write_text(
        json.dumps(
            {"https://auth.x.ai": {"key": "xai-test-NEVER-SHOWN", "email": "g@example.test"}}
        )
    )
    ids = []
    for email in ("a@example.test", "b@example.test"):
        sign_in = await d.invoke("accounts.add", {"provider": "claude"})
        fx.claude_login(Path(sign_in.home), email)
        await d.invoke("accounts.finish", {"provider": "claude", "account_id": sign_in.account_id})
        ids.append(sign_in.account_id)
    await d.invoke(
        "accounts.select", {"provider": "claude", "account_id": ids[0], "running": "keep"}
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-NEVER-SHOWN")
    app = make_app(client)
    async with app.run_test(size=(140, 60)) as pilot:
        body = await open_section(app, pilot, "accounts")
        await quiet(pilot, body)
        assert body.query_one("#ac-add-opencode", ActionRow) and body.query_one(
            "#ac-add-devin", ActionRow
        )
        local = words(body.query_one("#ac-local", Static))
        assert "Grok  g@example.test" in local and "GitHub Copilot  No sign-in found" in local
        assert "NEVER-SHOWN" not in local
        warn = words(body.query_one("#ac-warn-claude", Static))
        assert "ANTHROPIC_API_KEY is set" in warn and "leaves it out of Claude launches" in warn
        auto = body.query_one("#ac-auto", ActionRow)
        assert "Off" in words(auto.query_one(".a-state"))
        await press(pilot, auto.button("toggle"))
        await settle(pilot, lambda: read_settings(d.paths).automatic_account_switching is True)
        await quiet(pilot, body)
        assert "On" in words(body.query_one("#ac-auto", ActionRow).query_one(".a-state"))
        # Pause the second account, then put it first
        row = body.query_one(f"#ac-claude-{ids[1][:8]}", ActionRow)
        await press(pilot, row.button("pause"))
        await settle(pilot, lambda: read_settings(d.paths).paused_accounts == {"claude": [ids[1]]})
        await quiet(pilot, body)
        row = body.query_one(f"#ac-claude-{ids[1][:8]}", ActionRow)
        assert "Paused" in row.description and "Unpause" in words(row.button("pause"))
        await press(pilot, row.button("first"))
        await settle(
            pilot,
            lambda: read_settings(d.paths).provider_account_order == {"claude": [ids[1], ids[0]]},
        )
        # the account that hit its limit: pepo could not switch (the other one is paused)
        d.service("usage")._save_limits(
            "claude", ids[0],
            [{"name": "session", "used_percent": 100, "window_minutes": 300, "resets_at": NOW + 3_600_000}],
            None, NOW,
        )  # fmt: skip
        note = body.query_one("#ac-auto-note", Static)
        await settle(pilot, lambda: "did not switch" in words(note))
        assert "a@example.test hit its limit" in words(note) and "paused" in words(note)


async def test_mcp_page_catalog_sign_in_and_workspaces(tmp_path):
    """MCP servers: add from the catalog, pepo's sign-in against a stand-in server, the row's
    state, Workspaces, and the delivery choice of the form."""
    import urllib.parse

    from textual.widgets import Input, OptionList, Static

    from pepo.tui.screens.forms import Choice
    from pepo.tui.screens.mcp_r2 import CatalogScreen, SignInLinkScreen, WorkspacesScreen
    from pepo.tui.screens.p5_dialogs import McpServerScreen
    from pepo.tui.settings.fields import ActionRow

    from .test_mcp_r2 import StandIn
    from .tui_support import open_section, quiet

    stand_in = StandIn()
    try:
        d, client = await bridge(tmp_path)
        (d.paths.agent_home / ".claude").mkdir(parents=True, exist_ok=True)
        (d.paths.agent_home / ".claude.json").write_text("{}\n")
        app = make_app(client)
        async with app.run_test(size=(140, 60)) as pilot:
            body = await open_section(app, pilot, "mcp-servers")
            await quiet(pilot, body)
            # the catalog: orca's servers; one with a browser sign-in is added and signs in
            await press(pilot, body.query_one("#mc-catalog", ActionRow).button("catalog"))
            await settle(pilot, lambda: isinstance(app.screen, CatalogScreen))
            cat = app.screen
            lines = [str(cat.query_one(OptionList).get_option_at_index(i).prompt) for i in range(4)]
            assert "GitHub" in lines[0] and "Needs a token" in lines[0] and "Vercel" in lines[1]
            cat.dismiss(None)
            await settle(pilot, lambda: not isinstance(app.screen, CatalogScreen))
            # a custom HTTP server, then pepo's sign-in to it
            await press(pilot, body.query_one("#mc-add", ActionRow).button("add"))
            await settle(pilot, lambda: isinstance(app.screen, McpServerScreen))
            form = app.screen
            form.query_one("#mf-name", Input).value = "tracker"
            form.query_one("#mf-kind", Choice).pick(1)
            await pilot.pause(0.1)
            form.query_one("#mf-url", Input).value = stand_in.base + "/mcp"
            assert form.query_one("#mf-delivery", Choice).value == "file"
            await form.action_save()
            await settle(pilot, lambda: bool(body.query("ActionRow")) and d.service("mcp")._load())
            await quiet(pilot, body)
            sid = d.service("mcp")._load()[0]["id"]
            row = body.query_one(f"#mc-s-{sid}", ActionRow)
            await press(pilot, row.button("signin"))
            await settle(pilot, lambda: isinstance(app.screen, SignInLinkScreen))
            link = app.screen
            assert link.url.startswith(stand_in.base + "/authorize?")
            assert "resource=" in link.url and "code_challenge=" in link.url
            link.dismiss(False)
            await settle(pilot, lambda: not isinstance(app.screen, SignInLinkScreen))
            await quiet(pilot, body)
            assert (
                "Waiting for the browser" in body.query_one(f"#mc-s-{sid}", ActionRow).description
            )
            await asyncio.to_thread(stand_in.approve, link.url)  # the browser's redirect
            await settle(
                pilot,
                lambda: "Signed in" in body.query_one(f"#mc-s-{sid}", ActionRow).description,
                tries=100,
            )
            row = body.query_one(f"#mc-s-{sid}", ActionRow)
            assert "Through pepo" in row.description and "Sign out" in words(row.button("signout"))
            assert "NEVER-SHOWN" not in row.description
            # Workspaces: off in the first project
            await press(pilot, row.button("workspaces"))
            await settle(pilot, lambda: isinstance(app.screen, WorkspacesScreen))
            ws = app.screen
            first = client.projects[0].id
            ws.on.discard(first)
            ws.action_save()
            await settle(
                pilot,
                lambda: d.service("mcp")._load()[0].get("workspaces", {}).get("off") == [first],
            )
            await quiet(pilot, body)
            assert "all but" in body.query_one(f"#mc-s-{sid}", ActionRow).description
            assert (
                urllib.parse.urlsplit(link.url).netloc
                == urllib.parse.urlsplit(stand_in.base).netloc
            )
            assert words(body.query_one("#mc-note", Static)) == ""
    finally:
        stand_in.close()
