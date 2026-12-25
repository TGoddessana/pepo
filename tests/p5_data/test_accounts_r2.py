"""Round 2 of AI Provider Accounts: OpenCode and Devin accounts, the sign-ins pepo only reads,
sign-in variables taken out of a managed launch, automatic switching, Codex terminals and
orchestration workers across a switch. Sign-ins are synthetic files under PEPO_AGENT_HOME."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from pepo.accounts import auto_switch, homes, providers
from pepo.accounts.service import account_env
from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import RpcError
from pepo.contracts.testing import FakeDaemon
from pepo.settings import read_settings, update_settings
from tests.waiting import patience

from . import fixtures as fx
from .test_accounts import FakeAgents, add_session, switch_fixture

NOW = int(time.time() * 1000)


async def daemon(tmp_path) -> FakeDaemon:
    d = FakeDaemon.open(tmp_path)
    await d.setup_modules("accounts", "usage")
    return d


async def add_account(d: FakeDaemon, provider: str, login) -> str:
    sign_in = await d.invoke("accounts.add", {"provider": provider})
    login(Path(sign_in.home))
    await d.invoke("accounts.finish", {"provider": provider, "account_id": sign_in.account_id})
    return sign_in.account_id


def opencode_login(home: Path, *integrations: str) -> None:
    """What `opencode auth login` leaves in its data home (made-up keys)."""
    folder = home / "data" / "opencode"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "auth.json").write_text(
        json.dumps({name: {"type": "api", "key": "oc-test-NEVER-SHOWN"} for name in integrations})
    )


# ---------------------------------------------------------------- OpenCode and Devin


async def test_opencode_and_devin_accounts_are_private_data_folders(tmp_path):
    d = await daemon(tmp_path)
    state = await d.invoke("accounts.list", {})
    assert [p.provider for p in state.providers] == ["claude", "codex", "opencode", "devin"]
    sign_in = await d.invoke("accounts.add", {"provider": "opencode"})
    home = Path(sign_in.home)
    assert sign_in.argv == ["opencode", "auth", "login"]
    assert sign_in.env == {
        "XDG_DATA_HOME": str(home / "data"),
        "XDG_STATE_HOME": str(home / "state"),
        "OPENCODE_DB": "opencode.db",
        "OPENCODE_AUTH_CONTENT": "",
    }
    assert (home / "data").is_dir() and oct(home.stat().st_mode & 0o777) == "0o700"
    with pytest.raises(RpcError, match="has not finished signing in"):
        await d.invoke(
            "accounts.finish", {"provider": "opencode", "account_id": sign_in.account_id}
        )
    opencode_login(home, "github-copilot", "anthropic")
    state = await d.invoke(
        "accounts.finish", {"provider": "opencode", "account_id": sign_in.account_id}
    )
    account = state.providers[2].accounts[0]
    # OpenCode has no email: the integrations name the account; no key leaves the folder
    assert account.label == "anthropic, github-copilot" and not account.needs_sign_in
    assert "NEVER-SHOWN" not in state.model_dump_json()
    assert account_env(d, "opencode", None) is None  # System default: nothing is given
    await d.invoke("accounts.select", {"provider": "opencode", "account_id": account.id})
    env = account_env(d, "opencode", None)
    assert env["XDG_DATA_HOME"] == str(home / "data") and env["OPENCODE_AUTH_CONTENT"] == ""
    assert env["PEPO_ACCOUNT"] == f"opencode:{account.id}"
    assert account_env(d, "claude", None) is None  # one provider's choice is not another's
    # Devin: `devin auth login --force-manual-token-flow`, signed in when its file is there
    sign_in = await d.invoke("accounts.add", {"provider": "devin"})
    assert sign_in.argv == ["devin", "auth", "login", "--force-manual-token-flow"]
    creds = Path(sign_in.home) / "data" / "devin" / "credentials.toml"
    creds.parent.mkdir(parents=True)
    creds.write_text('token = "dv-test-NEVER-SHOWN"\n')
    state = await d.invoke(
        "accounts.finish", {"provider": "devin", "account_id": sign_in.account_id}
    )
    devin = state.providers[3].accounts[0]
    assert devin.label.startswith("Devin ") and "NEVER-SHOWN" not in state.model_dump_json()
    await d.invoke("accounts.rename", {"provider": "devin", "account_id": devin.id, "name": "Team"})
    # removing deletes only pepo's folder
    await d.invoke("accounts.remove", {"provider": "opencode", "account_id": account.id})
    assert not home.parent.exists() and account_env(d, "opencode", None) is None


async def test_an_opencode_accounts_sessions_and_usage_are_found(tmp_path):
    from pepo.sessions import sources

    from . import agent_fixtures as af

    d = await daemon(tmp_path)
    account = await add_account(d, "opencode", lambda home: opencode_login(home, "anthropic"))
    home = homes.account_home(d.paths, "opencode", account)
    # the fixture writes below <home>/.local/share: move it to where the account keeps its data
    scratch = tmp_path / "scratch"
    want = af.opencode2(scratch)
    target = home / "data" / "opencode"
    for item in (scratch / ".local" / "share" / "opencode").iterdir():
        item.rename(target / item.name)
    found = sources.discover(sources.Ctx.of(d.paths), ["opencode2"])["opencode2"]
    assert [c.path.rsplit("#", 1)[1] for c in found] == [want["session_id"]]
    assert str(target / "opencode.db") in d.service("usage").files("opencode")


# ---------------------------------------------------------------- sign-ins pepo only reads


async def test_local_sign_ins_say_who_and_never_a_token(tmp_path):
    d = await daemon(tmp_path)
    home = d.paths.agent_home
    by = {s.provider: s for s in (await d.invoke("accounts.list", {})).local_sign_ins}
    assert set(by) == {"antigravity", "gemini", "grok", "cursor", "copilot"}
    assert not any(s.signed_in for s in by.values())
    (home / ".grok").mkdir(parents=True)
    (home / ".grok" / "auth.json").write_text(
        json.dumps(
            {
                "https://auth.x.ai": {
                    "key": "xai-test-NEVER-SHOWN",
                    "email": "g@example.test",
                    "expires_at": "2099-01-01T00:00:00Z",
                }
            }
        )
    )
    (home / ".copilot").mkdir(parents=True)
    (home / ".copilot" / "config.json").write_text(
        json.dumps(
            {
                "loggedInUsers": [{"host": "https://github.com", "login": "octo-test"}],
                "token": "gho-test-NEVER-SHOWN",
            }
        )
    )
    (home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").write_text(
        "agy-test-NEVER-SHOWN"
    )
    (home / ".gemini" / "google_accounts.json").write_text(
        json.dumps({"active": "gem@example.test"})
    )
    (home / ".gemini" / "oauth_creds.json").write_text(
        json.dumps({"access_token": "ya29-test-NEVER-SHOWN"})
    )
    cursor = home / (".cursor" if __import__("sys").platform == "darwin" else ".config/cursor")
    cursor.mkdir(parents=True)
    (cursor / "cli-config.json").write_text(json.dumps({"authInfo": {"email": "cur@example.test"}}))
    state = await d.invoke("accounts.list", {})
    by = {s.provider: s for s in state.local_sign_ins}
    assert (by["grok"].signed_in, by["grok"].who, by["grok"].usage) == (
        True,
        "g@example.test",
        True,
    )
    assert (by["copilot"].signed_in, by["copilot"].who) == (True, "octo-test")
    assert (by["gemini"].signed_in, by["gemini"].who) == (True, "gem@example.test")
    assert (by["cursor"].signed_in, by["cursor"].who) == (True, "cur@example.test")
    assert by["antigravity"].signed_in and by["antigravity"].who is None  # pepo reads no keyring
    assert "NEVER-SHOWN" not in state.model_dump_json()


# ---------------------------------------------------------------- sign-in variables


async def test_sign_in_variables_are_taken_out_of_a_managed_launch(tmp_path, monkeypatch):
    from pepo.accounts.service import account_env
    from pepo.chat.adapter import _launch_env as adapter_env
    from pepo.chat.provider import full_env
    from pepo.contracts import launchenv
    from pepo.pty.service import child_env

    d = await daemon(tmp_path)
    work = await add_account(d, "claude", lambda home: fx.claude_login(home, "work@example.test"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-NEVER-SHOWN")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oat-test-NEVER-SHOWN")
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Api-Key: abc")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.example.test")
    svc = d.service("accounts")
    # System default: pepo gives nothing and takes nothing (the variable is what the agent uses)
    assert svc.launch_env("claude") == {} and svc.env_remove("claude") == []
    state = await d.invoke("accounts.list", {})
    assert state.providers[0].env_overrides == [
        "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_CUSTOM_HEADERS",
    ]  # fmt: skip
    await d.invoke("accounts.select", {"provider": "claude", "account_id": work})
    env = svc.launch_env("claude")
    stripped = ["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_CUSTOM_HEADERS"]
    # they travel as the launch environment's remove list, never as values
    assert launchenv.removed_names(env) == tuple(stripped) and "ANTHROPIC_BASE_URL" not in env
    assert not any(k in env for k in stripped)
    assert svc.env_remove("claude") == stripped and svc.env_remove("codex") == []
    # a Codex or ACP chat process, and a terminal, start without them
    child = full_env(env)
    assert not any(k in child for k in stripped) and launchenv.ENV_REMOVE not in child
    in_terminal = child_env(env)
    assert not any(k in in_terminal for k in stripped)
    assert in_terminal["CLAUDE_CONFIG_DIR"] == child["CLAUDE_CONFIG_DIR"]
    # the Claude Agent SDK can only add to what it inherits: there they are blank
    assert [adapter_env(env)[k] for k in stripped] == ["", "", ""]
    # and the one call every launch makes keeps a caller's own remove list next to the account's
    merged = account_env(d, "claude", launchenv.with_removed({"A": "1"}, ["TERM_PROGRAM"]))
    assert set(launchenv.removed_names(merged)) == {"TERM_PROGRAM", *stripped}
    assert merged["A"] == "1"
    # a team's lead is Claude Code: the same account, the same variables left out
    assert launchenv.removed_names(svc.launch_env("claude-agent-teams")) == tuple(stripped)
    assert child["ANTHROPIC_BASE_URL"] == "https://gateway.example.test"
    assert child["CLAUDE_CONFIG_DIR"] == str(homes.account_home(d.paths, "claude", work))
    # headers that are not a sign-in stay
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Team: blue")
    assert "ANTHROPIC_CUSTOM_HEADERS" not in svc.launch_env("claude")
    state = await d.invoke("accounts.list", {})
    assert state.providers[0].stripped_env == ["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"]
    assert "NEVER-SHOWN" not in state.model_dump_json()


# ---------------------------------------------------------------- automatic switching


def reading(
    d: FakeDaemon, provider: str, account: str | None, used: float, resets_in_s: int = 3600
) -> None:
    d.service("usage")._save_limits(
        provider,
        account,
        [{"name": "session", "used_percent": used, "window_minutes": 300,
          "resets_at": now_ms() + resets_in_s * 1000}],
        None,
        now_ms(),
    )  # fmt: skip


def test_spent_until_follows_orca():
    now = 1_000_000
    spent = auto_switch.spent_until
    assert spent([{"used_percent": 99.9, "resets_at": now + 5}], now) is None
    assert (
        spent(
            [
                {"used_percent": 100, "resets_at": now + 5},
                {"used_percent": 100, "resets_at": now + 9},
            ],
            now,
        )
        == now + 9
    )
    assert spent([{"used_percent": 100, "resets_at": now - 1}], now) is None  # already reset
    assert (
        spent([{"used_percent": 100, "resets_at": None}], now) == now + auto_switch.UNKNOWN_RESET_MS
    )


async def test_automatic_switching_moves_to_the_next_account_with_room(tmp_path):
    import asyncio

    d = await daemon(tmp_path)
    agents = FakeAgents(d)
    d.register_service("agents", agents)
    a = await add_account(d, "claude", lambda h: fx.claude_login(h, "a@example.test"))
    b = await add_account(d, "claude", lambda h: fx.claude_login(h, "b@example.test"))
    c_ = await add_account(d, "claude", lambda h: fx.claude_login(h, "c@example.test"))
    await d.invoke("accounts.select", {"provider": "claude", "account_id": a})
    add_session(d, "as_idle", state="done", psid="conv-1")
    svc = d.service("accounts")
    # off by default (orca): a spent reading changes nothing
    assert read_settings(d.paths).automatic_account_switching is False
    reading(d, "claude", a, 100)
    await asyncio.sleep(0.05)
    assert svc.selection("claude")[0] == a
    with pytest.raises(RpcError, match="only the owner"):
        await d.invoke("accounts.set-automatic", {"enabled": True}, caller="terminal:t1")
    state = await d.invoke("accounts.set-automatic", {"enabled": True})
    assert state.automatic_switching and read_settings(d.paths).automatic_account_switching
    # b is paused, so the next in order with room is c
    await d.invoke(
        "accounts.set-automatic", {"provider": "claude", "paused": [b, "not-an-account"]}
    )
    assert read_settings(d.paths).paused_accounts == {"claude": [b]}
    reading(d, "claude", a, 100, resets_in_s=7200)
    for _ in patience():
        await asyncio.sleep(0.02)
        if svc.selection("claude")[0] == c_:
            break
    assert svc.selection("claude")[0] == c_
    event = d.events_of("accounts.auto-switched")[-1]
    assert (event["from_label"], event["to_label"], event["reason"]) == (
        "a@example.test",
        "c@example.test",
        None,
    )
    # the idle agent went on, on the new account (the person's "when switching" setting)
    assert agents.stopped == ["as_idle"] and agents.launched[-1]["resume"] == "conv-1"
    assert agents.launched[-1]["env"]["CLAUDE_CONFIG_DIR"] == str(
        homes.account_home(d.paths, "claude", c_)
    )
    # a cools down until its limit resets; the state file holds ids and times only
    state = await d.invoke("accounts.list", {})
    assert (
        list(state.providers[0].cooling_down) == [a]
        and state.last_automatic_switch.to_label == "c@example.test"
    )
    saved = json.loads((d.paths.accounts / "automatic-switch.json").read_text())
    assert list(saved["claude"]) == [a]
    # c is spent too: a is cooling down and b is paused, so there is nowhere to go
    reading(d, "claude", c_, 100)
    await asyncio.sleep(0.1)
    assert svc.selection("claude")[0] == c_
    assert d.events_of("accounts.auto-switched")[-1]["reason"] == "cooling-down"
    # a reading of an account that is not the selected one never switches
    await d.invoke("accounts.set-automatic", {"provider": "claude", "paused": []})
    reading(d, "claude", b, 100)
    await asyncio.sleep(0.05)
    assert svc.selection("claude")[0] == c_


async def test_automatic_switching_follows_the_persons_order_and_skips_spent_accounts(tmp_path):
    d = await daemon(tmp_path)
    a = await add_account(d, "codex", lambda h: fx.codex_auth(h, "a@example.test"))
    b = await add_account(d, "codex", lambda h: fx.codex_auth(h, "b@example.test"))
    c_ = await add_account(d, "codex", lambda h: fx.codex_auth(h, "c@example.test"))
    auto = d.service("accounts").auto
    now = now_ms()
    # from System default every account is a candidate, in the person's order
    assert auto.next_account("codex", now) == (a, None)
    state = await d.invoke("accounts.set-automatic", {"provider": "codex", "order": [c_, a]})
    assert [x.id for x in state.providers[1].accounts] == [c_, a, b]
    assert auto.next_account("codex", now) == (c_, None)
    await d.invoke("accounts.select", {"provider": "codex", "account_id": a})
    assert auto.next_account("codex", now) == (b, None)  # after a comes b, then it wraps to c
    reading(d, "codex", b, 100)  # a fresh reading shows b spent
    assert auto.next_account("codex", now) == (c_, None)
    reading(d, "codex", c_, 100)
    assert auto.next_account("codex", now) == (None, "cooling-down")
    assert d.service("accounts").auto.next_account("claude", now) == (None, "no-other-account")


# ---------------------------------------------------------------- Codex terminals and workers


async def test_a_codex_terminal_moves_once_its_conversation_is_known(tmp_path):
    d, agents, _work = await switch_fixture(tmp_path)
    wt = tmp_path / "ws" / "one"
    wt.mkdir(parents=True)
    conn = d.store.conn
    conn.execute(
        "INSERT INTO projects(id,name,path,created_at) VALUES('p1','acme',?,1)",
        (str(tmp_path / "repo"),),
    )
    conn.execute(
        "INSERT INTO worktrees(id,project_id,name,path,branch,created_at) VALUES('w1','p1','one',?,'one',1)",
        (str(wt),),
    )
    started = now_ms() - 60_000
    add_session(d, "as_codex", agent="codex", state="done", psid=None, at=started)
    conn.execute("UPDATE agent_sessions SET worktree_id='w1' WHERE id='as_codex'")
    account = await add_account(d, "codex", lambda h: fx.codex_auth(h, "team@example.test"))
    # no hook has reported the conversation and Codex has no record of it yet: it stays
    held = (await d.invoke("accounts.select", {"provider": "codex", "account_id": account})).held
    assert [(s.agent_session_id, s.reason) for s in held] == [("as_codex", "no-session")]
    # Codex's own record of a session that began in this folder after the agent started
    conversation = "0199eeee-0000-7000-8000-00000000000e"
    fx.codex_session(
        d.paths.agent_home / ".codex", conversation, str(wt), started + 2000, [("q", "a")]
    )
    fx.codex_session(
        d.paths.agent_home / ".codex",
        "0199eeee-0000-7000-8000-00000000000f",
        "/other",
        started + 2000,
        [("q", "a")],
    )
    sessions = (await d.invoke("accounts.sessions", {"provider": "codex"})).sessions
    assert [(s.agent_session_id, s.reason, s.can_restart) for s in sessions] == [
        ("as_codex", None, True)
    ]
    result = await d.invoke("accounts.restart-sessions", {"provider": "codex"})
    assert agents.stopped == ["as_codex"] and result.held == []
    assert agents.launched[-1]["agent"] == "codex" and agents.launched[-1]["resume"] == conversation
    assert agents.launched[-1]["env"]["CODEX_HOME"] == str(
        homes.account_home(d.paths, "codex", account)
    )
    # two sessions that began in the same folder: no guess
    add_session(d, "as_codex2", agent="codex", state="done", psid=None, at=started)
    conn.execute("UPDATE agent_sessions SET worktree_id='w1' WHERE id='as_codex2'")
    fx.codex_session(
        d.paths.agent_home / ".codex",
        "0199eeee-0000-7000-8000-000000000010",
        str(wt),
        started + 3000,
        [("q", "a")],
    )
    sessions = (await d.invoke("accounts.sessions", {"provider": "codex"})).sessions
    assert ("as_codex2", "no-session") in [(s.agent_session_id, s.reason) for s in sessions]


class FakeOrchestration:
    """What pepo.orchestration.account_move uses of the orchestration service."""

    def __init__(self, d: FakeDaemon, agents: FakeAgents):
        self.conn = d.store.conn
        self.d, self.agents = d, agents
        self.bound: list[tuple[str, str, str | None]] = []
        self.calls: list[str] = []
        outer = self

        class Backend:
            def _agent_row(self, ref: Any) -> Any:
                return outer.conn.execute(
                    "SELECT * FROM agent_sessions WHERE id=?", (ref.agent_session_id,)
                ).fetchone()

            def _conversation(self, row: Any) -> str | None:
                return row["provider_session_id"] if row is not None else None

            async def reopen(self, ref: Any, prompt: str | None, **launch: Any) -> Any:
                outer.calls.append("reopen")
                row = self._agent_row(ref)
                return await outer.agents.launch(
                    worktree_id="w1",
                    agent=ref.agent,
                    prompt=prompt,
                    resume=row["provider_session_id"],
                    **launch,
                )

        self.backends = SimpleNamespace(of=lambda ref: Backend())
        self.rows: dict[str, dict[str, Any]] = {}

    def add_worker(self, did: str, sid: str, **kw: Any) -> None:
        self.rows[did] = {
            "id": did,
            "supervised": 1,
            "owns_terminal": 1,
            "assignee_handle": f"terminal:t-{sid}",
            "agent_session_id": sid,
            "active": True,
            **kw,
        }
        # the real table, without the dispatch_contexts row the fake keeps in memory
        self.conn.execute("PRAGMA foreign_keys=OFF")
        self.conn.execute(
            "INSERT INTO worker_dispatches(dispatch_id, agent_session_id, created_at, updated_at)"
            " VALUES (?,?,1,1)",
            (did, sid),
        )

    def _dispatch_row(self, did: str) -> Any:
        return self.rows.get(did)

    def _is_active(self, d: Any) -> bool:
        return bool(d["active"])

    def ref_for_dispatch(self, did: str) -> Any:
        d = self.rows[did]
        return SimpleNamespace(
            agent="claude",
            terminal_id="t",
            worktree_id="w1",
            agent_session_id=d["agent_session_id"],
        )

    def _launch_options(self, d: Any) -> dict[str, Any]:
        return {"parent_session_id": "as_coord", "extra_env": {"PEPO_DISPATCH_ID": d["id"]}}

    def _bind(self, did: str, sid: str, *, moved_from: str | None = None) -> None:
        self.calls.append("bind")
        self.bound.append((did, sid, moved_from))
        self.rows[did]["agent_session_id"] = sid

    def _svc(self, name: str) -> Any:
        outer = self

        class Agents:
            async def stop(self, sid: str) -> None:
                outer.calls.append("stop")
                await outer.agents.stop(sid)

        return Agents()


async def test_an_orchestration_worker_moves_with_its_dispatch(tmp_path):
    d, agents, work = await switch_fixture(tmp_path)
    orch = FakeOrchestration(d, agents)
    d.register_service("orchestration", orch)
    add_session(d, "as_coord", state="working", psid="conv-c")
    add_session(d, "as_worker", state="done", psid="conv-w", parent="as_coord")
    add_session(d, "as_loose", state="done", psid="conv-l", parent="as_coord")
    orch.add_worker("d1", "as_worker")
    orch.add_worker("d2", "as_loose", supervised=0)  # not pepo's to reopen
    result = await d.invoke("accounts.select", {"provider": "claude", "account_id": work})
    held = {s.agent_session_id: s.reason for s in result.held}
    assert held == {
        "as_coord": None,
        "as_loose": "worker",
    }  # the busy coordinator waits for Restart
    # the new agent is started and bound before the old one stops: the worker is never seen
    # stopping, and its Dispatch and mail follow it
    assert orch.calls == ["reopen", "bind", "stop"]
    assert orch.bound == [("d1", "as_new1", "terminal:t-as_worker")]
    assert agents.stopped == ["as_worker"]
    launched = agents.launched[-1]
    assert launched["resume"] == "conv-w" and launched["parent_session_id"] == "as_coord"
    assert launched["env"]["CLAUDE_CONFIG_DIR"] == str(homes.account_home(d.paths, "claude", work))


def test_provider_table_matches_the_agents_it_serves():
    assert providers.PROVIDER_OF_AGENT == {
        "claude": "claude",
        "claude-agent-teams": "claude",  # a team's lead is Claude Code (pepo.agents.teams)
        "codex": "codex",
        "opencode": "opencode",
        "devin": "devin",
    }
    assert (
        providers.stripped_auth_env("codex", {"OPENAI_API_KEY": "x"}) == []
    )  # orca strips Claude's only
    update_settings  # noqa: B018  (imported for the fixtures above)
