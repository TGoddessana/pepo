"""Where the P4, P5 agent runtime and P5 data lanes meet (contracts v2.13).

- The selected AI provider account (docs/11 section 4) reaches every way an agent starts: chats
  that do not come through agent.launch, Codex and ACP chats, and the generators that write commit
  messages, PR text and branch names (docs/09).
- Sessions and account switching use the catalog's resume table (docs/10 section 3), so Codex is
  resumed as a pepo agent too.
- `pepo --help`, the settings page and the palette show each thing once.

Every folder is under tmp_path; the sign-ins are synthetic (tests/p5_data/fixtures.py).
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from pepo.accounts import homes
from pepo.contracts.rpc import RpcError
from pepo.contracts.testing import FakeDaemon
from pepo.workspace import assist, generators
from tests.waiting import patience

from .p5_data import fixtures as fx
from .p5_data.test_accounts import FakeAgents, add, add_session

NOW = 1_797_000_000_000
CODEX_ID = "0199dddd-0000-7000-8000-00000000000c"


class Attention:
    def add_source(self, name: str, fn: Any) -> None:
        pass

    def changed(self) -> None:
        pass

    def record(self, **kw: Any) -> None:
        pass


async def daemon(tmp_path, *modules: str) -> FakeDaemon:
    d = FakeDaemon.open(tmp_path)
    d.register_service("attention", Attention())
    await d.setup_modules("accounts", *modules)
    return d


def chat_env(d: FakeDaemon, chat_id: str) -> dict[str, str]:
    row = d.store.conn.execute("SELECT env FROM chat_sessions WHERE id=?", (chat_id,)).fetchone()
    return json.loads(row["env"])


# ---------------------------------------------------------------- the account reaches every start


async def test_a_chat_started_without_agent_launch_runs_on_the_selected_account(tmp_path):
    """A bot's chat and `chat.start` call the chat service directly. Codex (app-server) and Claude
    (Agent SDK) chats both read their folder from the chat's env at spawn."""
    d = await daemon(tmp_path, "chat")
    cwd = tmp_path / "work"
    cwd.mkdir()
    chat = d.service("chat")
    try:
        # System default: pepo adds nothing
        plain = await chat.start(cwd=str(cwd), agent="codex")
        assert "CODEX_HOME" not in chat_env(d, plain.id)

        team = await add(d, "codex", "team@example.test")
        await d.invoke("accounts.select", {"provider": "codex", "account_id": team})
        home = str(homes.account_home(d.paths, "codex", team))

        codex = await chat.start(cwd=str(cwd), agent="codex", owner="bot")
        env = chat_env(d, codex.id)
        assert env["CODEX_HOME"] == home and env[homes.ENV_ACCOUNT] == f"codex:{team}"
        # what the process is spawned with later is the same folder
        assert chat._load_env(codex.id)["CODEX_HOME"] == home

        # the other provider stays on its own selection
        claude = await d.invoke("chat.start", {"cwd": str(cwd), "agent": "claude"})
        assert "CLAUDE_CONFIG_DIR" not in chat_env(d, claude.id)
        # an agent without accounts (every ACP agent) gets nothing added
        acp = await chat.start(cwd=str(cwd), agent="fake-acp")
        assert not {"CODEX_HOME", "CLAUDE_CONFIG_DIR", homes.ENV_ACCOUNT} & set(chat_env(d, acp.id))

        # a folder the caller chose itself is kept (agent.launch has applied the account already)
        own = await chat.start(cwd=str(cwd), agent="codex", env={"CODEX_HOME": "/elsewhere"})
        assert chat_env(d, own.id)["CODEX_HOME"] == "/elsewhere"
    finally:
        await chat.shutdown()


async def test_a_missing_account_folder_refuses_the_chat_instead_of_using_another(tmp_path):
    import shutil

    d = await daemon(tmp_path, "chat")
    cwd = tmp_path / "work"
    cwd.mkdir()
    team = await add(d, "codex", "team@example.test")
    await d.invoke("accounts.select", {"provider": "codex", "account_id": team})
    shutil.rmtree(homes.account_home(d.paths, "codex", team))
    try:
        with pytest.raises(RpcError):
            await d.service("chat").start(cwd=str(cwd), agent="codex")
        assert d.store.conn.execute("SELECT count(*) FROM chat_sessions").fetchone()[0] == 0
    finally:
        await d.service("chat").shutdown()


def script(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(0o700)
    return str(path)


async def test_a_generated_commit_message_is_written_on_the_selected_account(tmp_path):
    d = await daemon(tmp_path)
    team = await add(d, "codex", "team@example.test")
    await d.invoke("accounts.select", {"provider": "codex", "account_id": team})
    home = str(homes.account_home(d.paths, "codex", team))
    # a stand-in codex: answers with the folder it was started in (codex writes to the path after
    # --output-last-message, argv[6] of the generator's command)
    stand_in = script(
        tmp_path / "codex-bin",
        "import os, sys\n"
        "sys.stdin.read()\n"
        "open(sys.argv[6], 'w').write('on ' + os.environ.get('CODEX_HOME', 'system default'))\n",
    )
    from pepo.settings import update_settings

    update_settings(d.paths, {"source_agent": "codex", "agent_cmd_overrides": {"codex": stand_in}})
    cc = SimpleNamespace(daemon=d)
    wt = SimpleNamespace(path=str(tmp_path))
    assert await assist.generate(cc, wt, "write it") == f"on {home}"
    # System default again: the generator runs with pepo's own environment
    await d.invoke("accounts.select", {"provider": "codex", "account_id": None})
    assert await assist.generate(cc, wt, "write it") == "on system default"
    # an agent without accounts is not given a folder
    assert assist.account_env_of(d, "opencode") is None


async def test_model_listing_keeps_one_cache_entry_per_account(tmp_path, monkeypatch):
    calls: list[dict[str, str] | None] = []

    async def fake_discover(command: list[str], env: dict[str, str] | None = None):
        calls.append(env)
        return [generators.Model(id=f"m{len(calls)}", label=f"M{len(calls)}")]

    monkeypatch.setattr(generators, "discover_codex", fake_discover)
    monkeypatch.setattr(generators, "_cache", {})
    settings = SimpleNamespace(agent_cmd_overrides={})
    first = await generators.discover("codex", settings)
    again = await generators.discover("codex", settings)
    other = await generators.discover("codex", settings, env={"CODEX_HOME": "/accounts/b"})
    assert first["models"] == again["models"] != other["models"]
    assert calls == [None, {"CODEX_HOME": "/accounts/b"}]


# ---------------------------------------------------------------- resume by the catalog's table


async def test_account_switch_restarts_a_codex_terminal_whose_conversation_is_known(tmp_path):
    """A Codex terminal reports its conversation id through its per-run status hooks (docs/10
    section 4), and the catalog knows `codex resume <id>`: it moves like a Claude terminal."""
    d = await daemon(tmp_path)
    agents = FakeAgents(d)
    d.register_service("agents", agents)
    team = await add(d, "codex", "team@example.test")
    add_session(d, "as_known", agent="codex", state="done", psid="thread-1")
    add_session(d, "as_new", agent="codex", state="done", psid=None)  # no hook has reported yet
    result = await d.invoke("accounts.select", {"provider": "codex", "account_id": team})
    assert agents.stopped == ["as_known"]
    assert agents.launched[0]["resume"] == "thread-1"
    assert agents.launched[0]["env"]["CODEX_HOME"] == str(
        homes.account_home(d.paths, "codex", team)
    )
    held = {s.agent_session_id: (s.can_restart, s.reason) for s in result.held}
    assert held == {"as_new": (False, "no-session")}


async def test_a_codex_session_resumes_as_a_pepo_agent_in_its_worktree(tmp_path):
    d = FakeDaemon.open(tmp_path)
    conn = d.store.conn
    root = tmp_path / "ws" / "fix"
    (root / "src").mkdir(parents=True)
    conn.execute(
        "INSERT INTO projects(id,name,path,created_at) VALUES('p1','acme/web',?,1)",
        (str(tmp_path / "web"),),
    )
    conn.execute(
        "INSERT INTO worktrees(id,project_id,name,path,branch,created_at)"
        " VALUES('w1','p1','fix',?,'fix',1)",
        (str(root),),
    )
    await d.setup_modules("accounts", "sessions")
    fx.codex_session(
        d.paths.agent_home / ".codex",
        CODEX_ID,
        str(root),
        NOW,
        [("why does it crash", "Zero rows.")],
    )
    await d.invoke("sessions.reindex", {})
    launched: list[dict[str, Any]] = []
    terminals: list[dict[str, Any]] = []

    class Agents:
        async def launch(self, **kw: Any) -> Any:
            launched.append(kw)
            return SimpleNamespace(id="as_1", terminal_id="term_1")

    class Pty:
        async def create(self, **kw: Any) -> Any:
            terminals.append(kw)
            return SimpleNamespace(id="term_2")

    d.register_service("agents", Agents())
    d.register_service("pty", Pty())
    res = await d.invoke("sessions.resume", {"id": f"codex:{CODEX_ID}"})
    # agent.launch gives it status hooks and the selected account; no bare terminal
    assert launched == [{"worktree_id": "w1", "agent": "codex", "prompt": None, "resume": CODEX_ID}]
    assert terminals == [] and res.agent_session_id == "as_1"
    assert res.command == f"codex resume {CODEX_ID}"
    d.service("sessions").shutdown()


# ---------------------------------------------------------------- everything once


def test_pepo_help_lists_every_command_once():
    import argparse

    from pepo.cli.main import build_parser

    parser = build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    shown = [a.dest for a in sub._choices_actions]
    assert len(shown) == len(set(shown))
    helps = [a.help for a in sub._choices_actions]
    assert len(helps) == len(set(helps)), "two commands with one description: make one an alias"
    # every lane's commands are there, and the second name of one still works
    for name in ("workspace", "agent", "usage", "sessions", "search", "account", "mcp", "doctor"):
        assert name in shown, name
    assert "accounts" not in shown and sub.choices["accounts"] is sub.choices["account"]
    assert (
        parser.parse_args(["accounts", "list"]).func is parser.parse_args(["account", "list"]).func
    )


def test_settings_page_has_every_section_once_in_orca_s_order_and_no_phase_rows():
    from pepo.tui.settings import GROUP_ORDER, REGISTRY, load_sections

    load_sections()
    specs = sorted(
        REGISTRY.sections.values(), key=lambda s: (GROUP_ORDER[s.group], s.order, s.title)
    )
    assert all(s.phase is None and s.factory is not None for s in specs)
    titles = [s.title for s in specs]
    assert len(titles) == len(set(titles))
    # orca: settings-navigation-capability-sections.ts, -workflow-sections.ts and
    # -interface-sections.ts, without the sections on ROADMAP's excluded list. Workspace Board
    # is pepo's own page, next to Workspace Cleanup.
    assert [s.id for s in specs if s.group != "top"] == [
        "agents",
        "mcp-servers",
        "accounts",
        "orchestration",
        "general",
        "workspace-cleanup",
        "workspace-board",
        "integrations",
        "bots",
        "automations",
        "session-history",
        "git",
        "terminal",
        "appearance",
        "chat-ui",
        "notifications",
        "shortcuts",
        "stats",
        "advanced",
    ]


async def test_palette_has_each_action_once():
    from pepo.tui import fake_bots, fake_p5_data
    from pepo.tui.app import PepoApp
    from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient, demo_data
    from pepo.tui.widgets import palette

    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    fake_bots.install(client, now_ms=DEMO_NOW, bots_on=True)
    fake_p5_data.install(client, now_ms=DEMO_NOW)
    app = PepoApp(
        client=client, now=lambda: DEMO_NOW, start_daemon=False, attach=FakeAttachFactory()
    )
    async with app.run_test(size=(140, 45)) as pilot:
        await pilot.pause(0.5)
        actions = [i for i in palette.collect(app) if i.kind == "action"]
        titles = [i.title for i in actions]
        assert len(titles) == len(set(titles))
        keys = {i.key for i in actions}
        # one row per settings section, and the pages of all three lanes
        assert {
            "act:settings:orchestration",
            "act:settings:accounts",
            "act:settings:mcp-servers",
            "act:settings:stats",
            "act:settings:git",
            "p5:sessions",
            "workspace:source-control",
            "workspace:board",
        } <= keys
        assert sum("rchestration" in t for t in titles) == 1


def test_accounts_and_usage_are_up_before_anything_can_start_an_agent():
    """A worker resumed while the daemon starts must already find the selected account."""
    from pepo.daemon.server import setup_order

    order = setup_order()
    for early in ("accounts", "usage"):
        for starter in ("agents", "chat", "orchestration", "bots", "automations", "workspace"):
            assert order.index(early) < order.index(starter), (early, starter)
    assert sorted(order) == sorted(set(order))


# ---------------------------------------------------------------- the whole chain, real daemon

CODEX_STUB = '''#!{python}
"""Stands in for codex on a real PTY. As `... app-server` it answers the hook probe the way
Codex lists session-flag hooks; otherwise it records how it was started, reports its
conversation through pepo's status hook like a real Codex, and waits like an idle agent."""
import json, os, subprocess, sys, time

args = sys.argv[1:]
seen = dict(argv=args, codex_home=os.environ.get("CODEX_HOME"),
            account=os.environ.get("PEPO_ACCOUNT"),
            session=os.environ.get("PEPO_AGENT_SESSION_ID"))
if "app-server" in args:
    for line in sys.stdin:
        msg = json.loads(line)
        if msg.get("method") == "hooks/list":
            names = [a.split("=", 1)[0][6:] for a in args if a.startswith("hooks.")]
            hooks = [dict(key=n, currentHash="hash-" + n, source="sessionFlags") for n in names]
            print(json.dumps(dict(id=msg["id"], result=dict(data=[dict(hooks=hooks)]))), flush=True)
            with open(os.path.join({log!r}, "probe-%d.json" % os.getpid()), "w") as f:
                json.dump(seen, f)
            break
    sys.exit(0)
out = os.path.join({log!r}, "start-%d.json" % os.getpid())
with open(out + ".tmp", "w") as f:
    json.dump(seen, f)
os.replace(out + ".tmp", out)
if "resume" not in args:
    payload = json.dumps(dict(hook_event_name="SessionStart", session_id="thread-1"))
    subprocess.run([sys.executable, "-m", "pepo.cli.hook", "codex", "SessionStart"],
                   input=payload.encode(), timeout=30)
time.sleep(600)
'''


async def test_a_codex_terminal_moves_to_the_selected_account_with_its_conversation(tmp_path):
    """Three lanes in one run: the catalog starts Codex with per-run status hooks (docs/10), the
    hook reports the conversation id, an account switch (docs/11) stops the idle terminal and
    starts it again with `resume <id>` in the account's folder."""
    from pepo.client import AsyncClient
    from pepo.contracts.ids import now_ms
    from pepo.daemon.testing import running_daemon
    from pepo.settings import update_settings

    from .p5_data.test_e2e_daemon import starts, wait_until

    log = tmp_path / "starts"
    log.mkdir()
    stub = tmp_path / "codex-stub"
    stub.write_text(CODEX_STUB.format(python=sys.executable, log=str(log)))
    stub.chmod(0o755)
    async with running_daemon(tmp_path) as (daemon, sock):
        update_settings(daemon.paths, {"agent_cmd_overrides": {"codex": str(stub)}})
        wt = tmp_path / "wt"
        wt.mkdir()
        with daemon.store.tx() as conn:
            conn.execute(
                "INSERT INTO projects(id,name,path,created_at) VALUES('prj_1','demo',?,?)",
                (str(tmp_path / "repo"), now_ms()),
            )
            conn.execute(
                "INSERT INTO worktrees(id,project_id,name,path,branch,created_at)"
                " VALUES('wt_1','prj_1','wt',?,'wt',?)",
                (str(wt), now_ms()),
            )
        client = await AsyncClient(socket_path=sock, client="tui").connect()
        try:
            await client.call("system.hello", {"client": "tui"})
            first = await client.call(
                "agent.launch", {"worktree_id": "wt_1", "agent": "codex", "prompt": None}
            )
            started = await wait_until(lambda: starts(log).get(first["id"]))
            # System default: no folder; the status hooks ride on the command line, trusted
            assert started["codex_home"] is None and started["account"] is None
            flags = [a for a in started["argv"] if a.startswith("hooks.")]
            assert any(f.startswith("hooks.SessionStart=") for f in flags)
            assert any(f.startswith("hooks.state=") and "hash-SessionStart" in f for f in flags)

            async def row(sid: str) -> dict[str, Any]:
                agents = (await client.call("agent.list", {"include_ended": True}))["agents"]
                return next(a for a in agents if a["id"] == sid)

            # the hook told pepo the conversation and that the agent sits idle
            for _ in patience():
                now = await row(first["id"])
                if now["provider_session_id"] == "thread-1" and now["state"] == "done":
                    break
                await asyncio.sleep(0.05)
            assert (now["provider_session_id"], now["state"]) == ("thread-1", "done")

            sign_in = await client.call("accounts.add", {"provider": "codex"})
            fx.codex_auth(Path(sign_in["home"]), "team@example.test", plan="team")
            await client.call(
                "accounts.finish", {"provider": "codex", "account_id": sign_in["account_id"]}
            )
            res = await client.call(
                "accounts.select", {"provider": "codex", "account_id": sign_in["account_id"]}
            )
            assert len(res["restarted"]) == 1 and res["held"] == []
            again = await wait_until(lambda: starts(log).get(res["restarted"][0]))
            assert again["codex_home"] == sign_in["home"]
            assert again["account"] == f"codex:{sign_in['account_id']}"
            at = again["argv"].index("resume")
            assert again["argv"][at : at + 2] == ["resume", "thread-1"]
            assert (await row(first["id"]))["ended_at"] is not None
            # the hook probe of a start on the account asks Codex in that folder too
            fresh = await client.call(
                "agent.launch", {"worktree_id": "wt_1", "agent": "codex", "prompt": None}
            )
            assert (await wait_until(lambda: starts(log).get(fresh["id"])))[
                "codex_home"
            ] == sign_in["home"]
        finally:
            for a in (await client.call("agent.list", {}))["agents"]:
                await client.call("agent.stop", {"agent_session_id": a["id"]})
            await client.close()


# ------------------------------------------------- round 2: one catalog under every data service


def test_every_data_service_names_agents_the_catalog_has():
    """Round 2 (contracts v2.15): session history, usage and accounts were widened in one lane
    and the catalog in another. Every agent they name is one the catalog can start, and a
    session pepo resumes as its own agent uses the catalog's resume words."""
    from pepo.accounts import providers
    from pepo.agents.catalog import CATALOG, can_resume, resume_target
    from pepo.contracts import p5_data as c

    assert len(c.SESSION_AGENT_LABELS) == 26  # orca's AiVaultAgent list at 19f0a42
    assert set(c.SESSION_AGENT_LABELS) <= set(CATALOG)
    assert set(c.USAGE_PROVIDERS) <= set(CATALOG)
    assert set(providers.PROVIDER_OF_AGENT) <= set(CATALOG)
    assert set(c.ACCOUNT_PROVIDERS) == set(providers.SPECS)
    # a team's lead is Claude Code: it follows the Claude account
    assert providers.PROVIDER_OF_AGENT["claude-agent-teams"] == "claude"
    # every agent with accounts can be reopened by an account switch
    assert all(can_resume(agent) for agent in providers.PROVIDER_OF_AGENT)
    # the three session agents the catalog cannot resume run their own command instead
    assert {a for a in c.SESSION_AGENT_LABELS if not can_resume(a)} == {"cline", "openclaw", "rovo"}
    # what is resumed: the id, or the session file for the agents that resume by path
    assert resume_target("codex", "thread-1", "/x/rollout.jsonl") == "thread-1"
    assert resume_target("pi", "id-1", "/x/session.jsonl") == "/x/session.jsonl"
    assert resume_target("pi", "id-1", None) is None
    assert resume_target("omp", "id-1", None) == "id-1"
