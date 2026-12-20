"""v2.9 lane 2 (docs/08 section 4 "Agents", section 5, scene 5): what the person's settings add to
an agent start. The fake agent stands in for Claude (claude-shaped argv); Claude and Codex argv are
built, never started."""

from __future__ import annotations

import pytest

from pepo.agents.catalog import CATALOG, build_argv, permission_args, resolve_base_argv
from pepo.agents.launch_policy import default_agent, first_detected, plan_launch
from pepo.contracts.rpc import ErrorCode, RpcError, Settings
from pepo.settings import update_settings

from .test_agents import FAST
from .test_chat_mode import chat_env  # noqa: F401

CLAUDE = CATALOG["claude"]
CODEX = CATALOG["codex"]


def argv(spec, **kw):
    return build_argv(spec, [f"/bin/{spec.id}"], prompt="do it", **kw)


# ------------------------------------------------------------------ argv, per agent and choice


@pytest.mark.parametrize(
    "choice,flags",
    [
        ("full-access", ["--dangerously-skip-permissions"]),
        ("auto", ["--permission-mode", "auto"]),
        ("accept-edits", ["--permission-mode", "acceptEdits"]),
        ("ask", ["--permission-mode", "default"]),
        ("own", []),
        (None, []),
    ],
)
def test_claude_gets_the_flags_of_the_choice(choice, flags):
    # tmp/orca/src/shared/agent-launch/permissions/tui-agent-permissions.ts:8-23, -choice.ts:38-62
    assert permission_args("claude", choice) == flags
    assert argv(CLAUDE, permission_choice=choice) == ["/bin/claude", *flags, "--", "do it"]


@pytest.mark.parametrize(
    "choice,flags",
    [
        ("full-access", ["--dangerously-bypass-approvals-and-sandbox"]),
        ("auto", ["--approve-for-me"]),
        ("ask", ["-a", "on-request", "-s", "read-only", "-c", "approvals_reviewer=user"]),
        ("accept-edits", []),  # codex has no flag for it
        ("own", []),
    ],
)
def test_codex_gets_the_flags_of_the_choice(choice, flags):
    assert argv(CODEX, permission_choice=choice) == ["/bin/codex", *flags, "--", "do it"]


def test_an_explicit_permission_mode_wins_over_the_choice():
    out = argv(CLAUDE, permission_mode="plan", permission_choice="full-access")
    assert "--dangerously-skip-permissions" not in out
    assert out[1:3] == ["--permission-mode", "plan"]
    assert "--dangerously-bypass-approvals-and-sandbox" not in argv(
        CODEX, permission_mode="default", permission_choice="full-access"
    )


def test_arguments_come_after_the_flags_and_before_the_prompt():
    out = argv(CLAUDE, permission_choice="full-access", extra_args=["--verbose", "--add-dir", "/x"])
    assert out == [
        "/bin/claude",
        "--dangerously-skip-permissions",
        "--verbose",
        "--add-dir",
        "/x",
        "--",
        "do it",
    ]


def test_arguments_that_already_set_the_permission_keep_it_and_pepo_adds_no_flag():
    own = ["--permission-mode", "plan"]
    assert argv(CLAUDE, permission_choice="full-access", extra_args=own) == [
        "/bin/claude",
        *own,
        "--",
        "do it",
    ]
    assert "--approve-for-me" not in argv(
        CODEX, permission_choice="auto", extra_args=["-a", "never"]
    )


def test_a_command_override_is_what_runs(tmp_path):
    exe = tmp_path / "my-codex"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    assert resolve_base_argv(CODEX, command=str(exe)) == [str(exe)]
    with pytest.raises(RpcError, match="not installed .*no-such-codex"):
        resolve_base_argv(CODEX, command="no-such-codex-anywhere")


# ------------------------------------------------------------------ the policy


def settings(**kw) -> Settings:
    return Settings.model_validate(kw)


def test_per_agent_override_beats_the_default_and_the_default_is_full_access():
    assert Settings().agent_permission_default == "full-access"
    s = settings(
        agent_permission_default="ask", agent_permission_overrides={"claude": "full-access"}
    )
    assert (
        plan_launch(s, CLAUDE, permission_mode=None, user_permission=True).choice == "full-access"
    )
    assert plan_launch(s, CODEX, permission_mode=None, user_permission=True).choice == "ask"


def test_a_worker_or_an_explicit_mode_takes_no_choice():
    s = settings(agent_permission_default="full-access")
    w = plan_launch(s, CLAUDE, permission_mode=None, user_permission=False)
    assert (w.choice, w.applied) == (None, "own")
    e = plan_launch(s, CLAUDE, permission_mode="bypassPermissions", user_permission=True)
    assert (e.choice, e.applied) == (None, "full-access")


def test_a_turned_off_agent_is_refused_with_the_page_to_go_to():
    s = settings(disabled_agents=["codex"])
    with pytest.raises(RpcError) as e:
        plan_launch(s, CODEX, permission_mode=None, user_permission=True)
    assert e.value.code == ErrorCode.REFUSED and "Settings > Agents" in e.value.message
    assert plan_launch(s, CLAUDE, permission_mode=None, user_permission=True)


def test_command_and_arguments_of_the_settings_reach_the_plan():
    s = settings(
        agent_cmd_overrides={"claude": "/opt/claude"},
        agent_default_args={"claude": ["--a b", "-c"]},
    )
    p = plan_launch(s, CLAUDE, permission_mode=None, user_permission=True)
    assert (p.command, p.args) == ("/opt/claude", ["--a", "b", "-c"])  # one entry may hold words


# ------------------------------------------------------------------ default_agent


def test_default_agent_auto_blank_and_the_variable(monkeypatch):
    monkeypatch.delenv("PEPO_DEFAULT_AGENT", raising=False)
    found = {"codex"}
    monkeypatch.setattr("shutil.which", lambda cmd, **kw: f"/bin/{cmd}" if cmd in found else None)
    assert first_detected(Settings()) == "codex"  # Auto: the first found, in catalog order
    found.add("claude")
    assert first_detected(Settings()) == "claude"
    assert first_detected(settings(disabled_agents=["claude"])) == "codex"
    assert default_agent(settings(default_agent="codex")) == "codex"
    assert default_agent(settings(default_agent="blank")) == "claude"  # a worker needs an agent
    assert default_agent(settings(default_agent="blank"), blank_ok=True) == "blank"
    assert default_agent(settings(default_agent="nonsense")) == "claude"
    monkeypatch.setenv("PEPO_DEFAULT_AGENT", "codex")
    assert default_agent(settings(default_agent="claude")) == "codex"  # the variable wins


# ------------------------------------------------------------------ a real start (fake agent)


async def started(env, **kw):
    d, mgr, *_ = env
    a = await mgr.launch(
        worktree_id="wt_main", agent="fake", prompt="hi", extra_env=dict(FAST), **kw
    )
    return a, d.service("pty").get(a.terminal_id).argv


async def test_a_terminal_agent_starts_with_the_page_default_and_records_it(env):
    d, mgr, *_ = env
    a, args = await started(env)  # Full access is the default
    assert "--dangerously-skip-permissions" in args and a.permission == "full-access"
    assert args[-2:] == ["--", "hi"]
    update_settings(d.paths, {"agent_permission_default": "own"})  # read fresh at each start
    a, args = await started(env)
    assert "--dangerously-skip-permissions" not in args and "--permission-mode" not in args
    assert a.permission == "own"
    update_settings(
        d.paths, {"agent_permission_default": "ask", "agent_permission_overrides": {"fake": "auto"}}
    )
    a, args = await started(env)
    assert args[args.index("--permission-mode") + 1] == "auto" and a.permission == "auto"
    assert mgr.get(a.id).permission == "auto"  # the row says how it started


async def test_an_explicit_mode_and_a_worker_start_do_not_take_the_page_choice(env):
    a, args = await started(env, permission_mode="default")
    assert "--dangerously-skip-permissions" not in args
    assert args[args.index("--permission-mode") + 1] == "default" and a.permission == "ask"
    a, args = await started(env, user_permission=False)  # what a worker's start passes
    assert "--dangerously-skip-permissions" not in args and "--permission-mode" not in args
    assert a.permission == "own"


async def test_arguments_and_the_off_switch_of_the_page(env):
    d, mgr, *_ = env
    update_settings(d.paths, {"agent_default_args": {"fake": ["--once", "--scenario", "quick"]}})
    _, args = await started(env)
    assert args[-5:] == ["--once", "--scenario", "quick", "--", "hi"]
    before = len(mgr.list(include_ended=True))
    update_settings(d.paths, {"disabled_agents": ["fake"]})
    with pytest.raises(RpcError, match="turned off in Settings > Agents"):
        await started(env)
    assert len(mgr.list(include_ended=True)) == before  # nothing was started for the refused one
    update_settings(d.paths, {"disabled_agents": []})
    await started(env)


async def test_a_chat_follows_the_page_unless_it_is_a_workers_or_names_its_mode(chat_env):  # noqa: F811
    d, _ = chat_env
    agents, chat = d.service("agents"), d.service("chat")

    async def chat_of(**kw):
        a = await agents.launch(worktree_id="wt_main", agent="fake", mode="chat", prompt="hi", **kw)
        return a, chat.get(a.chat_session_id).permission_mode

    a, mode = await chat_of()  # Full access (the default of the page)
    assert (mode, a.permission) == ("bypassPermissions", "full-access")
    update_settings(d.paths, {"agent_permission_default": "accept-edits"})
    assert (await chat_of())[1] == "acceptEdits"
    update_settings(d.paths, {"agent_permission_default": "own"})
    assert (await chat_of())[1] == "default"  # a chat has no flag to leave out: it asks
    update_settings(d.paths, {"agent_permission_default": "full-access"})
    assert (await chat_of(permission_mode="default"))[1] == "default"  # asked for outright
    a, mode = await chat_of(
        user_permission=False
    )  # a worker's chat: its chat's permission, passed by the caller
    assert mode == "default" and a.permission == "own"
