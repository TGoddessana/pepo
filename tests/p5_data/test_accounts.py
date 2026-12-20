"""AI Provider Accounts (docs/11 section 4). Every folder is under tmp_path: the "person's own"
Claude and Codex folders are PEPO_AGENT_HOME/.claude and .codex, the sign-ins are synthetic
(fixtures.claude_login / codex_auth write what the agents' own login would leave)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from pepo.accounts import homes, profile
from pepo.accounts.service import account_env
from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import RpcError
from pepo.contracts.testing import FakeDaemon
from pepo.settings import update_settings

from . import fixtures as fx


class FakeAgents:
    """service('agents') for the switch tests: remembers stops and launches."""

    def __init__(self, d: FakeDaemon):
        self.d = d
        self.stopped: list[str] = []
        self.launched: list[dict[str, Any]] = []
        self.fail: set[str] = set()

    async def stop(self, sid: str) -> None:
        if sid in self.fail:
            raise RuntimeError("did not exit")
        self.stopped.append(sid)
        self.d.store.conn.execute("UPDATE agent_sessions SET ended_at=1 WHERE id=?", (sid,))

    async def launch(self, **kw: Any) -> Any:
        env = account_env(self.d, kw["agent"], None)
        self.launched.append({**kw, "env": env})
        sid = f"as_new{len(self.launched)}"
        add_session(self.d, sid, kw["agent"], psid=kw.get("resume"))
        return SimpleNamespace(id=sid)


def add_session(
    d: FakeDaemon,
    sid: str,
    agent: str = "claude",
    *,
    state: str | None = "done",
    psid: str | None = "sess-1",
    parent: str | None = None,
    mode: str = "terminal",
    chat: str | None = None,
    at: int | None = None,
) -> None:
    created = at or now_ms()
    d.store.conn.execute(
        "INSERT INTO agent_sessions(id, agent, mode, worktree_id, chat_session_id, parent_session_id, state, list_status,"
        " provider_session_id, created_at) VALUES (?,?,?,NULL,?,?,?,'idle',?,?)",
        (sid, agent, mode, chat, parent, state, psid, created),
    )
    d.publish(
        "agent.status",
        {
            "agent": {
                "id": sid,
                "agent": agent,
                "created_at": created,
                "chat_session_id": chat,
                "state": state,
            }
        },
    )


async def daemon(tmp_path) -> FakeDaemon:
    d = FakeDaemon.open(tmp_path)
    await d.setup_modules("accounts")
    return d


async def add(d: FakeDaemon, provider: str, email: str, **kw: Any) -> str:
    """The whole sign-in: begin, what the agent's login leaves in the folder, finish."""
    sign_in = await d.invoke("accounts.add", {"provider": provider})
    home = Path(sign_in.home)
    if provider == "claude":
        fx.claude_login(home, email, **kw)
    else:
        fx.codex_auth(home, email, **kw)
    await d.invoke("accounts.finish", {"provider": provider, "account_id": sign_in.account_id})
    return sign_in.account_id


def own_claude(d: FakeDaemon) -> Path:
    """The person's own Claude folder, as a long-time user has it."""
    home = d.paths.agent_home / ".claude"
    (home / "projects" / "-work-app").mkdir(parents=True)
    (home / "projects" / "-work-app" / "s1.jsonl").write_text("{}\n")
    (home / "skills" / "mine").mkdir(parents=True)
    (home / "CLAUDE.md").write_text("my memory\n")
    (home / "keybindings.json").write_text("{}\n")
    (home / "settings.json").write_text(json.dumps({"model": "sonnet", "env": {"A": "1"}}))
    (home / "settings.json.bak").write_text("old")
    (home / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "PERSONS-OWN-SECRET"}})
    )
    state = d.paths.agent_home / ".claude.json"
    state.write_text(
        json.dumps(
            {
                "theme": "dark",
                "hasCompletedOnboarding": True,
                "userID": "person",
                "oauthAccount": {"emailAddress": "own@example.test", "organizationName": "Own"},
                "mcpServers": {"docs": {"command": "docs-mcp"}},
                "projects": {
                    "/work/app": {
                        "hasTrustDialogAccepted": True,
                        "lastCost": 3,
                        "allowedTools": ["Bash(ls)"],
                    }
                },
            }
        )
    )
    return home


# ---------------------------------------------------------------- the folder


async def test_sign_in_makes_a_folder_and_lists_the_account_only_when_finished(tmp_path):
    d = await daemon(tmp_path)
    own = own_claude(d)
    before = {
        p: p.read_bytes()
        for p in [
            own / ".credentials.json",
            own / "settings.json",
            d.paths.agent_home / ".claude.json",
        ]
    }
    sign_in = await d.invoke("accounts.add", {"provider": "claude"})
    home = Path(sign_in.home)
    assert home == d.paths.accounts / "claude" / sign_in.account_id / "home"
    assert sign_in.argv == ["claude", "auth", "login", "--claudeai"]
    assert sign_in.env == {"CLAUDE_CONFIG_DIR": str(home)}
    assert home.stat().st_mode & 0o777 == 0o700 and d.paths.accounts.stat().st_mode & 0o777 == 0o700
    # history is one: links to the person's own folders; other folders are links, files copies
    assert os.path.realpath(home / "projects") == os.path.realpath(own / "projects")
    assert (home / "projects" / "-work-app" / "s1.jsonl").exists()
    assert (home / "skills").is_symlink() and (home / "keybindings.json").read_text() == "{}\n"
    assert (home / "CLAUDE.md").read_text() == "@~/.claude/CLAUDE.md\n"
    assert json.loads((home / "settings.json").read_text())["model"] == "sonnet"
    # the person's sign-in, saved copies and per-account state never go into an account folder
    assert not (home / ".credentials.json").exists() and not (home / "settings.json.bak").exists()
    state = json.loads((home / ".claude.json").read_text())
    assert state["theme"] == "dark" and state["hasCompletedOnboarding"] is True
    assert state["mcpServers"] == {"docs": {"command": "docs-mcp"}}
    assert state["projects"]["/work/app"] == {
        "hasTrustDialogAccepted": True,
        "allowedTools": ["Bash(ls)"],
    }
    assert "oauthAccount" not in state and "userID" not in state
    # nothing of the person's own was changed
    assert {p: p.read_bytes() for p in before} == before
    # not listed until its sign-in is done
    assert (await d.invoke("accounts.list", {})).providers[0].accounts == []
    with pytest.raises(RpcError, match="has not finished signing in"):
        await d.invoke("accounts.finish", {"provider": "claude", "account_id": sign_in.account_id})
    fx.claude_login(home, "work@example.test", org="Work Inc")
    state = await d.invoke(
        "accounts.finish", {"provider": "claude", "account_id": sign_in.account_id}
    )
    claude = state.providers[0]
    assert [(a.email, a.organization, a.label, a.needs_sign_in) for a in claude.accounts] == [
        ("work@example.test", "Work Inc", "work@example.test", False)
    ]
    assert claude.active_account_id is None  # adding does not switch
    assert claude.system_default.email == "own@example.test"
    assert d.events_of("accounts.changed") == [{"provider": "claude"}]


async def test_folder_refresh_keeps_what_the_account_saved(tmp_path):
    d = await daemon(tmp_path)
    own = own_claude(d)
    account = await add(d, "claude", "work@example.test")
    home = homes.account_home(d.paths, "claude", account)
    # Claude saved its own model in the account's settings; the person later changed another key
    settings = json.loads((home / "settings.json").read_text())
    settings["model"] = "opus"
    (home / "settings.json").write_text(json.dumps(settings))
    (own / "settings.json").write_text(
        json.dumps({"model": "sonnet", "env": {"A": "2"}, "theme": "x"})
    )
    state = json.loads((home / ".claude.json").read_text())
    state["numStartups"] = 7
    (home / ".claude.json").write_text(json.dumps(state))
    d.service("accounts")._prepare("claude", home)
    merged = json.loads((home / "settings.json").read_text())
    assert merged == {"model": "opus", "env": {"A": "2"}, "theme": "x"}
    after = json.loads((home / ".claude.json").read_text())
    assert (
        after["numStartups"] == 7 and after["oauthAccount"]["emailAddress"] == "work@example.test"
    )
    # a key the person removed goes from the copy too
    (own / "settings.json").write_text(json.dumps({"model": "sonnet"}))
    d.service("accounts")._prepare("claude", home)
    assert json.loads((home / "settings.json").read_text()) == {"model": "opus"}
    # Claude holding its lock on the account's state: the refresh leaves it for the next time
    os.mkdir(str(home / ".claude.json") + ".lock")
    assert (
        profile.prepare_claude_home(
            home, own, d.paths.agent_home / ".claude.json", d.paths.agent_home
        )[".claude.json"]
        == "locked"
    )


async def test_codex_account_folder_and_identity(tmp_path):
    d = await daemon(tmp_path)
    own = d.paths.agent_home / ".codex"
    (own / "sessions" / "2026" / "12" / "01").mkdir(parents=True)
    (own / "prompts").mkdir()
    (own / "config.toml").write_text('model = "gpt-5.1-codex"\n')
    fx.codex_auth(own, "own@example.test", plan="pro")
    own_auth = (own / "auth.json").read_bytes()
    sign_in = await d.invoke("accounts.add", {"provider": "codex"})
    home = Path(sign_in.home)
    assert sign_in.argv == ["codex", "login"] and sign_in.env == {"CODEX_HOME": str(home)}
    assert os.path.realpath(home / "sessions") == os.path.realpath(own / "sessions")
    assert (home / "prompts").is_symlink() and (
        home / "config.toml"
    ).read_text() == 'model = "gpt-5.1-codex"\n'
    assert not (home / "auth.json").exists()  # the person's sign-in is not copied
    fx.codex_auth(home, "team@example.test", plan="team")
    state = await d.invoke(
        "accounts.finish", {"provider": "codex", "account_id": sign_in.account_id}
    )
    codex = state.providers[1]
    assert [(a.email, a.plan) for a in codex.accounts] == [("team@example.test", "team")]
    assert (codex.system_default.email, codex.system_default.plan) == ("own@example.test", "pro")
    assert (own / "auth.json").read_bytes() == own_auth
    # nothing pepo returns or stores carries a token
    dumped = state.model_dump_json() + json.dumps(
        [dict(r) for r in d.store.conn.execute("SELECT * FROM accounts")]
    )
    assert (
        "FAKE-ACCESS-TOKEN" not in dumped
        and "FAKE-REFRESH-TOKEN" not in dumped
        and "eyJ" not in dumped
    )
    # an API key sign-in has no email: the plan word names it
    key_home = tmp_path / "key-home"
    key_home.mkdir()
    (key_home / "auth.json").write_text(json.dumps({"OPENAI_API_KEY": "sk-FAKE"}))
    assert profile.codex_identity(key_home) == profile.Identity(email=None, plan="API key")
    assert profile.codex_identity(tmp_path / "nowhere") is None


async def test_the_same_sign_in_cannot_be_added_twice_and_cancel_cleans_up(tmp_path):
    d = await daemon(tmp_path)
    await add(d, "claude", "work@example.test", org="Work")
    again = await d.invoke("accounts.add", {"provider": "claude"})
    fx.claude_login(Path(again.home), "WORK@example.test", org="Work")
    with pytest.raises(RpcError, match="This Claude account is already added."):
        await d.invoke("accounts.finish", {"provider": "claude", "account_id": again.account_id})
    assert not Path(again.home).parent.exists()
    # the same email in another organization is another account
    other = await add(d, "claude", "work@example.test", org="Other")
    assert len((await d.invoke("accounts.list", {})).providers[0].accounts) == 2
    # a cancelled sign-in leaves no folder; cancelling a saved account's re-sign-in keeps it
    pending = await d.invoke("accounts.add", {"provider": "claude"})
    await d.invoke("accounts.cancel", {"provider": "claude", "account_id": pending.account_id})
    assert not Path(pending.home).parent.exists()
    redo = await d.invoke("accounts.add", {"provider": "claude", "account_id": other})
    await d.invoke("accounts.cancel", {"provider": "claude", "account_id": other})
    assert Path(redo.home).is_dir()
    with pytest.raises(RpcError, match="no longer exists"):
        await d.invoke("accounts.add", {"provider": "claude", "account_id": "nope"})


async def test_only_the_owner_changes_accounts(tmp_path):
    d = await daemon(tmp_path)
    account = await add(d, "claude", "work@example.test")
    for method, params in [
        ("accounts.add", {"provider": "claude"}),
        ("accounts.select", {"provider": "claude", "account_id": account}),
        ("accounts.remove", {"provider": "claude", "account_id": account}),
        ("accounts.rename", {"provider": "claude", "account_id": account, "name": "x"}),
        ("accounts.restart-sessions", {"provider": "claude"}),
    ]:
        with pytest.raises(RpcError, match="only the owner"):
            await d.invoke(method, params, caller="terminal:t1")
    assert (await d.invoke("accounts.list", {}, caller="terminal:t1")).providers[0].accounts[
        0
    ].id == account


# ---------------------------------------------------------------- selection and launches


async def test_selection_decides_what_a_launch_gets(tmp_path, monkeypatch):
    d = await daemon(tmp_path)
    own_claude(d)
    assert account_env(d, "claude", None) is None  # System default: pepo adds nothing
    assert account_env(d, "claude", {"X": "1"}) == {"X": "1"}
    work = await add(d, "claude", "work@example.test")
    home = homes.account_home(d.paths, "claude", work)
    assert account_env(d, "claude", {"X": "1"}) == {"X": "1"}  # added, not selected
    result = await d.invoke("accounts.select", {"provider": "claude", "account_id": work})
    assert (
        result.account_label == "work@example.test"
        and result.state.providers[0].active_account_id == work
    )
    assert account_env(d, "claude", {"X": "1"}) == {
        "X": "1",
        "CLAUDE_CONFIG_DIR": str(home),
        "PEPO_ACCOUNT": f"claude:{work}",
    }
    assert account_env(d, "codex", None) is None and account_env(d, "fake", None) is None
    # a folder the caller chose itself is kept
    assert account_env(d, "claude", {"CLAUDE_CONFIG_DIR": "/mine"}) == {
        "CLAUDE_CONFIG_DIR": "/mine"
    }
    # a daemon without the service changes nothing
    assert account_env(FakeDaemon.open(tmp_path / "bare"), "claude", {"X": "1"}) == {"X": "1"}
    # renamed: the name the person gave shows, the email stays
    state = await d.invoke(
        "accounts.rename", {"provider": "claude", "account_id": work, "name": "  Work   laptop "}
    )
    assert state.providers[0].accounts[0].label == "Work laptop"
    state = await d.invoke(
        "accounts.rename", {"provider": "claude", "account_id": work, "name": ""}
    )
    assert state.providers[0].accounts[0].label == "work@example.test"
    # a sign-in variable in pepo's own environment is named as a warning
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-FAKE")
    state = await d.invoke("accounts.list", {})
    assert (
        # round 2: on a managed account the variable is taken out of the launch (orca's
        # stripAuthEnv), so it is listed as stripped, not as an override
        state.providers[0].stripped_env == ["ANTHROPIC_API_KEY"]
        and state.providers[0].env_overrides == []
        and "sk-FAKE" not in state.model_dump_json()
    )
    assert d.service("accounts").launch_env("claude")["PEPO_ENV_REMOVE"] == "ANTHROPIC_API_KEY"
    # back to System default
    await d.invoke("accounts.select", {"provider": "claude", "account_id": None})
    assert account_env(d, "claude", None) is None


async def test_a_missing_or_signed_out_account_never_falls_back(tmp_path):
    d = await daemon(tmp_path)
    work = await add(d, "claude", "work@example.test")
    home = homes.account_home(d.paths, "claude", work)
    await d.invoke("accounts.select", {"provider": "claude", "account_id": work})
    # signed out (Claude cleared the login): it shows, and cannot be selected again
    state = json.loads((home / ".claude.json").read_text())
    del state["oauthAccount"]
    (home / ".claude.json").write_text(json.dumps(state))
    listed = (await d.invoke("accounts.list", {})).providers[0].accounts[0]
    assert listed.needs_sign_in is True and listed.email == "work@example.test"
    with pytest.raises(RpcError, match="Sign in to this Claude account again"):
        await d.invoke("accounts.select", {"provider": "claude", "account_id": work})
    # the folder gone while selected: the launch is refused, never moved to another account
    profile.remove_account_folder(home)
    with pytest.raises(RpcError, match="folder is missing"):
        account_env(d, "claude", None)


async def test_remove_deletes_only_pepos_folder(tmp_path):
    d = await daemon(tmp_path)
    own = own_claude(d)
    work = await add(d, "claude", "work@example.test")
    home = homes.account_home(d.paths, "claude", work)
    await d.invoke("accounts.select", {"provider": "claude", "account_id": work})
    state = await d.invoke("accounts.remove", {"provider": "claude", "account_id": work})
    assert state.providers[0].accounts == [] and state.providers[0].active_account_id is None
    assert not home.parent.exists()
    # the shared history was unlinked, not emptied
    assert (own / "projects" / "-work-app" / "s1.jsonl").exists() and (
        own / "skills" / "mine"
    ).is_dir()
    assert account_env(d, "claude", None) is None
    # a row pointing anywhere else is refused, whatever it says
    d.store.conn.execute(
        "INSERT INTO accounts(id, provider, home, created_at, updated_at) VALUES ('evil','claude',?,1,1)",
        (str(own),),
    )
    with pytest.raises(RpcError, match="not one of pepo's account folders"):
        await d.invoke("accounts.remove", {"provider": "claude", "account_id": "evil"})
    assert own.is_dir()


def test_keychain_cleanup_names_only_the_account_folder(tmp_path):
    calls: list[list[str]] = []

    def run(argv: list[str]) -> int:
        calls.append(argv)
        return 0 if len([c for c in calls if c[-1] == argv[-1]]) == 1 else 44

    home = tmp_path / "accounts" / "claude" / "a1" / "home"
    home.mkdir(parents=True)
    assert profile.delete_claude_keychain_items(home, tmp_path, run) >= 2
    services = {c[-1] for c in calls}
    assert all(c[:3] == ["/usr/bin/security", "delete-generic-password", "-s"] for c in calls)
    assert all(
        s.startswith("Claude Code-credentials-") and len(s) == len("Claude Code-credentials-") + 8
        for s in services
    )
    assert "Claude Code-credentials" not in services  # the person's own item is never named
    assert profile.claude_keychain_service(str(home)) in services
    # under the test switch (PEPO_TOKEN_STORE=file) the real keychain is never called
    assert profile.keychain_in_use() is False
    assert profile.delete_claude_keychain_items(home, tmp_path) == 0


async def test_unfinished_sign_ins_are_cleaned_at_start(tmp_path):
    d = await daemon(tmp_path)
    kept = await add(d, "claude", "work@example.test")
    fresh = await d.invoke("accounts.add", {"provider": "claude"})
    stale = await d.invoke("accounts.add", {"provider": "claude"})
    old = 1_000_000
    os.utime(stale.home, (old, old))
    os.utime(homes.account_home(d.paths, "claude", kept), (old, old))
    d.service("accounts").cleanup_pending()
    assert not Path(stale.home).parent.exists()
    assert Path(fresh.home).is_dir() and homes.account_home(d.paths, "claude", kept).is_dir()


# ---------------------------------------------------------------- running agents


async def switch_fixture(tmp_path):
    d = await daemon(tmp_path)
    agents = FakeAgents(d)
    d.register_service("agents", agents)
    work = await add(d, "claude", "work@example.test")
    return d, agents, work


async def test_switch_restarts_idle_agents_and_holds_busy_ones(tmp_path):
    d, agents, work = await switch_fixture(tmp_path)
    add_session(d, "as_idle", state="done", psid="conv-idle")
    add_session(d, "as_busy", state="working", psid="conv-busy")
    add_session(d, "as_worker", state="done", psid="conv-w", parent="as_idle")
    add_session(d, "as_fresh", state="done", psid=None)
    add_session(d, "as_codex", agent="codex", state="done", psid=None)
    assert (
        await d.invoke("accounts.sessions", {"provider": "claude"})
    ).sessions == []  # all on System default
    result = await d.invoke(
        "accounts.select", {"provider": "claude", "account_id": work}
    )  # setting: "ask" = idle ones
    assert agents.stopped == ["as_idle"]
    home = str(homes.account_home(d.paths, "claude", work))
    assert (
        agents.launched[0]["resume"] == "conv-idle"
        and agents.launched[0]["env"]["CLAUDE_CONFIG_DIR"] == home
    )
    assert result.restarted == ["as_new1"]
    held = {s.agent_session_id: (s.busy, s.can_restart, s.reason) for s in result.held}
    assert held == {
        "as_busy": (True, True, None),
        "as_worker": (False, False, "worker"),
        "as_fresh": (False, False, "no-session"),
    }
    assert all(s.account_label == "System default" for s in result.held)
    # the busy one, when the person says so
    result = await d.invoke(
        "accounts.restart-sessions", {"provider": "claude", "agent_session_ids": ["as_busy"]}
    )
    assert agents.stopped == ["as_idle", "as_busy"] and len(result.restarted) == 1
    assert {s.agent_session_id for s in result.held} == {"as_worker", "as_fresh"}
    # the restarted ones are on the new account now
    assert {
        s.agent_session_id
        for s in (await d.invoke("accounts.sessions", {"provider": "claude"})).sessions
    } == {"as_worker", "as_fresh"}


async def test_switch_policy_setting_and_explicit_choice(tmp_path):
    d, agents, work = await switch_fixture(tmp_path)
    add_session(d, "as_idle", state="done")
    add_session(d, "as_busy", state="working")
    update_settings(d.paths, {"account_switch_running_sessions": "keep"})
    result = await d.invoke("accounts.select", {"provider": "claude", "account_id": work})
    assert agents.stopped == [] and len(result.held) == 2 and result.state.switch_policy == "keep"
    await d.invoke("accounts.select", {"provider": "claude", "account_id": None})
    update_settings(d.paths, {"account_switch_running_sessions": "restart"})
    add_session(d, "as_two", state="working", psid="conv-2")
    agents.fail.add("as_two")  # one that will not stop is held as failed, the rest still move
    result = await d.invoke("accounts.select", {"provider": "claude", "account_id": work})
    assert sorted(agents.stopped) == ["as_busy", "as_idle"]
    assert [(s.agent_session_id, s.reason) for s in result.held] == [("as_two", "failed")]
    # an explicit choice wins over the setting
    await d.invoke("accounts.select", {"provider": "claude", "account_id": None, "running": "keep"})
    assert len(agents.stopped) == 2


async def test_chats_move_at_their_next_message(tmp_path):
    d, agents, work = await switch_fixture(tmp_path)
    released: list[str] = []

    class Chat:
        async def release(self, chat_id: str) -> None:
            released.append(chat_id)

    d.register_service("chat", Chat())
    conn = d.store.conn
    for cid, env in (
        ("chat_a", {"PEPO_CALLER_TOKEN": "t"}),
        ("chat_own", {"CLAUDE_CONFIG_DIR": "/mine"}),
    ):
        conn.execute(
            "INSERT INTO chat_sessions(id, agent, cwd, created_at, updated_at, env) VALUES (?,?,?,?,?,?)",
            (cid, "claude", "/w", 1, 1, json.dumps(env)),
        )
    conn.execute(
        "INSERT INTO chat_sessions(id, agent, cwd, created_at, updated_at, env) VALUES ('chat_codex','codex','/w',1,1,'{}')"
    )
    add_session(d, "as_chat", mode="chat", chat="chat_a")
    result = await d.invoke("accounts.select", {"provider": "claude", "account_id": work})
    import asyncio

    await asyncio.sleep(0)
    home = str(homes.account_home(d.paths, "claude", work))
    env = json.loads(conn.execute("SELECT env FROM chat_sessions WHERE id='chat_a'").fetchone()[0])
    assert env == {
        "PEPO_CALLER_TOKEN": "t",
        "CLAUDE_CONFIG_DIR": home,
        "PEPO_ACCOUNT": f"claude:{work}",
    }
    assert result.moved_chats == 1 and released == ["chat_a"] and agents.stopped == []
    # a folder the person set for a chat themselves, and other providers' chats, stay
    assert json.loads(
        conn.execute("SELECT env FROM chat_sessions WHERE id='chat_own'").fetchone()[0]
    ) == {"CLAUDE_CONFIG_DIR": "/mine"}
    assert conn.execute("SELECT env FROM chat_sessions WHERE id='chat_codex'").fetchone()[0] == "{}"
    # back to System default: pepo's keys go, the rest stays
    await d.invoke("accounts.select", {"provider": "claude", "account_id": None})
    assert json.loads(
        conn.execute("SELECT env FROM chat_sessions WHERE id='chat_a'").fetchone()[0]
    ) == {"PEPO_CALLER_TOKEN": "t"}


async def test_a_session_is_bound_to_the_account_selected_when_it_started(tmp_path):
    d, agents, work = await switch_fixture(tmp_path)
    t0 = now_ms()
    add_session(d, "as_before", at=t0 - 10_000)
    await d.invoke("accounts.select", {"provider": "claude", "account_id": work, "running": "keep"})
    add_session(d, "as_after", at=now_ms() + 1)
    bound = dict(
        d.store.conn.execute("SELECT agent_session_id, account_id FROM account_sessions").fetchall()
    )
    assert bound == {"as_before": None, "as_after": work}
    # a session pepo has no record of (older than the feature) is listed, and not moved
    d.store.conn.execute(
        "INSERT INTO agent_sessions(id, agent, mode, list_status, state, provider_session_id, created_at) VALUES ('as_old','claude','terminal','idle','done','c',1)"
    )
    sessions = {
        s.agent_session_id: s.reason
        for s in (await d.invoke("accounts.sessions", {"provider": "claude"})).sessions
    }
    assert sessions == {"as_before": None, "as_old": "unknown-account"}


def test_agent_homes_follow_pepo_agent_home_in_tests(tmp_path, monkeypatch):
    """With PEPO_AGENT_HOME set (every test) a variable from the developer's shell is ignored."""
    d = FakeDaemon.open(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/real/claude")
    monkeypatch.setenv("CODEX_HOME", "/real/codex")
    assert homes.claude_home(d.paths) == d.paths.agent_home / ".claude"
    assert homes.codex_home(d.paths) == d.paths.agent_home / ".codex"
    assert homes.claude_state_file(d.paths) == d.paths.agent_home / ".claude.json"
    # a real install (no PEPO_AGENT_HOME) follows the person's own variables, not pepo's injected ones
    monkeypatch.delenv("PEPO_AGENT_HOME")
    assert homes.claude_home(d.paths) == Path("/real/claude") and homes.codex_home(d.paths) == Path(
        "/real/codex"
    )
    assert homes.claude_state_file(d.paths) == Path("/real/claude/.claude.json")
    monkeypatch.setenv("PEPO_ACCOUNT", "claude:a1")
    assert homes.claude_home(d.paths) == d.paths.agent_home / ".claude"
    with pytest.raises(ValueError):
        homes.account_home(d.paths, "claude", "../x")


async def test_an_id_that_is_not_pepos_never_names_a_path(tmp_path):
    d = await daemon(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    for method in ("accounts.finish", "accounts.cancel"):
        for bad in ("../../outside", "a/b", ""):
            with pytest.raises(RpcError):
                await d.invoke(method, {"provider": "claude", "account_id": bad})
    assert outside.is_dir()
