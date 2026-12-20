"""The agent catalog (contracts v2.12, docs/10 section 3): every agent orca 19f0a42 launches, how
each is found, started, given its first prompt, its permission and an earlier conversation."""

from __future__ import annotations

import pytest

from pepo.agents import catalog, launch_env
from pepo.agents.catalog import CATALOG, build_argv, get_spec, permission_args, permission_env
from pepo.agents.detect import detect
from pepo.agents.launch_policy import first_detected, plan_launch
from pepo.agents.startup_prompt import sanitize, type_prompt
from pepo.contracts.rpc import ErrorCode, RpcError, Settings
from pepo.contracts.testing import FakeDaemon

from .test_agents import wait_for


def argv(agent, prompt="fix it", **kw):
    spec = get_spec(agent)
    return build_argv(spec, [spec.command, *spec.launch], prompt=prompt, **kw)


def test_the_catalog_is_orcas():
    ids = [s.id for s in catalog.listed()]
    # orca's TuiAgent union has 47 members; v2.14 has all of them (tests/agents/test_r2_agent_teams)
    assert len(ids) == 47 and len(set(ids)) == 47
    assert ids[:5] == ["claude", "claude-agent-teams", "codebuddy", "openclaude", "codex"]
    assert not set(ids) & catalog.FAKE_AGENTS
    for s in catalog.listed():
        assert s.prompt_mode in catalog.PROMPT_MODES, s.id
        assert s.chat in (None, "claude", "codex", "acp"), s.id
    assert CATALOG["kiro"].command == "kiro-cli" and CATALOG["kiro"].launch == ("chat", "--tui")
    assert CATALOG["continue"].command == "cn"
    assert CATALOG["dsh"].requires == ("dsh",) and CATALOG["dsh"].aliases == ("dst",)
    with pytest.raises(RpcError) as ei:
        get_spec("nope")
    assert ei.value.code == ErrorCode.INVALID_PARAMS


@pytest.mark.parametrize(
    ("agent", "want"),
    [
        ("claude", ["claude", "--", "fix it"]),
        ("codex", ["codex", "--", "fix it"]),
        ("cursor", ["cursor-agent", "fix it"]),
        ("opencode", ["opencode", "--prompt", "fix it"]),
        ("opencode2", ["opencode2", "--standalone", "--prompt", "fix it"]),
        ("gemini", ["gemini", "--prompt-interactive", "fix it"]),
        ("copilot", ["copilot", "-i", "fix it"]),
        ("command-code", ["command-code", "--trust", "fix it"]),
        ("devin", ["devin", "--", "fix it"]),
        ("hermes", ["hermes", "chat", "--query=fix it", "--tui"]),
        # typed in after start: nothing on the command line
        ("aider", ["aider"]),
        ("kiro", ["kiro-cli", "chat", "--tui"]),
        ("rovo", ["acli", "rovodev", "run"]),
        ("dsh", ["dsh-tui", "."]),
    ],
)
def test_the_first_prompt_reaches_each_agent_its_own_way(agent, want):
    assert argv(agent) == want
    typed = catalog.prompt_words(get_spec(agent), "fix it")[1]
    assert (typed == "fix it") is (get_spec(agent).prompt_mode == "stdin-after-start")


def test_prompt_edge_cases():
    assert argv("claude", prompt="  ") == ["claude"]
    # a prompt that is exactly a MiniMax Code subcommand stays a prompt
    assert argv("minimax-code", prompt="login") == ["mcode", "--", "login "]
    assert argv("minimax-code", prompt="log in") == ["mcode", "--", "log in"]
    # Hermes: pepo owns chat, --query and --tui, whatever the person's Arguments say
    got = argv("hermes", extra_args=["--yolo", "-q", "other", "--tui"], permission_choice="own")
    assert got == ["hermes", "chat", "--query=fix it", "--yolo", "--tui"]


@pytest.mark.parametrize(
    ("agent", "choice", "flags", "env"),
    [
        ("claude", "ask", ["--permission-mode", "default"], {}),
        ("claude", "accept-edits", ["--permission-mode", "acceptEdits"], {}),
        (
            "codex",
            "ask",
            ["-a", "on-request", "-s", "read-only", "-c", "approvals_reviewer=user"],
            {},
        ),
        ("codex", "accept-edits", [], {}),  # Codex has no edits-only flag
        ("codex", "full-access", ["--dangerously-bypass-approvals-and-sandbox"], {}),
        ("cursor", "auto", ["--auto-review"], {}),
        ("gemini", "full-access", ["--yolo"], {}),
        ("kimi", "full-access", ["--auto"], {}),  # its --yolo still asks
        ("droid", "full-access", ["--auto", "high"], {}),
        (
            "devin",
            "full-access",
            ["--permission-mode", "bypass", "--respect-workspace-trust", "false"],
            {},
        ),
        ("goose", "full-access", [], {"GOOSE_MODE": "auto"}),
        ("dsh", "full-access", [], {"DSH_PERMISSION_MODE": "danger-full-access"}),
        ("pi", "full-access", [], {}),
        ("gemini", "own", [], {}),
    ],
)
def test_a_permission_choice_is_the_agents_own_flags_or_env(agent, choice, flags, env):
    assert permission_args(agent, choice) == flags
    assert permission_env(agent, choice) == env
    if flags:
        assert argv(agent, prompt=None, permission_choice=choice)[1:][-len(flags) :] == flags


def test_choices_per_agent_for_the_settings_page():
    assert catalog.permission_choices("claude") == [
        "own",
        "ask",
        "accept-edits",
        "auto",
        "full-access",
    ]
    assert catalog.permission_choices("codex") == ["own", "ask", "auto", "full-access"]
    assert catalog.permission_choices("aider") == ["own", "full-access"]
    assert catalog.permission_choices("pi") == ["own"]
    # a chat mode counts too: Goose's terminal has only full access, its chat has ask and auto
    assert catalog.permission_choices("goose") == ["own", "ask", "auto", "full-access"]


def test_the_persons_own_permission_flags_win_and_a_workers_are_taken_out():
    assert catalog.sets_permission(["--approval-mode", "auto_edit"], "gemini")
    assert not catalog.sets_permission(["--approval-mode", "auto_edit"], "claude")
    assert catalog.sets_permission(["-c", "sandbox_mode=workspace-write"], "codex")
    assert not catalog.sets_permission(["-c", "model=o"], "codex")
    assert argv("gemini", prompt=None, extra_args=["-y"], permission_choice="full-access") == [
        "gemini",
        "-y",
    ]
    clean = catalog.without_permission(
        ["--search", "-a", "never", "-c", "approval_policy=never", "-c", "model=o", "--yolo"],
        "codex",
    )
    assert clean == ["--search", "-c", "model=o"]
    assert catalog.without_permission(["--auto", "high", "-m", "x"], "droid") == ["-m", "x"]
    plan = plan_launch(
        Settings(agent_default_args={"gemini": ["--yolo --model pro"]}),
        get_spec("gemini"),
        permission_mode="default",
        user_permission=False,
    )
    assert plan.args == ["--model", "pro"]


def test_an_explicit_mode_is_the_choice_it_names_for_every_agent():
    assert argv("gemini", prompt=None, permission_mode="bypassPermissions") == ["gemini", "--yolo"]
    assert argv("codex", prompt=None, permission_mode="default")[1:] == catalog.ASK_ARGS["codex"]
    assert argv("aider", prompt=None, permission_mode="default") == ["aider"]  # nothing to add


@pytest.mark.parametrize(
    ("agent", "want"),
    [
        ("codex", ["codex", "resume", "s1"]),
        ("cursor", ["cursor-agent", "--resume", "s1"]),
        ("copilot", ["copilot", "--resume=s1"]),
        ("antigravity", ["agy", "--conversation", "s1"]),
        ("opencode", ["opencode", "--session", "s1"]),
        ("kiro", ["kiro-cli", "chat", "--tui", "--resume-id", "s1"]),
        ("dsh", ["dsh-tui", ".", "--backend=dsh", "--resume", "s1"]),
    ],
)
def test_resume_argv(agent, want):
    assert argv(agent, prompt=None, resume="s1") == want
    assert catalog.can_resume(agent)


def test_an_agent_that_cannot_resume_says_so():
    assert not catalog.can_resume("aider")
    with pytest.raises(RpcError, match="cannot resume"):
        argv("aider", prompt=None, resume="s1")


def test_model_effort_and_hook_flags_come_before_the_prompt():
    got = argv("codex", model="gpt-x", effort="high", hook_args=["-c", "hooks.Stop=[]"])
    assert got == [
        "codex",
        "-c",
        "hooks.Stop=[]",
        "--model",
        "gpt-x",
        "-c",
        "model_reasoning_effort=high",
        "--",
        "fix it",
    ]


def test_a_command_override_may_hold_words_and_replaces_the_launch_words(tmp_path, monkeypatch):
    exe = tmp_path / "kiro-next"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    spec = get_spec("kiro")
    assert catalog.resolve_base_argv(spec, command="kiro-next chat --classic") == [
        str(exe),
        "chat",
        "--classic",
    ]
    with pytest.raises(RpcError) as ei:
        catalog.resolve_base_argv(spec)  # kiro-cli itself is not there
    assert ei.value.code == ErrorCode.UNAVAILABLE
    # an alias is the same agent; a missing required command is said by name
    (tmp_path / "dst").write_text("#!/bin/sh\n")
    (tmp_path / "dst").chmod(0o755)
    with pytest.raises(RpcError, match="needs `dsh`"):
        catalog.resolve_base_argv(get_spec("dsh"))
    (tmp_path / "dsh").write_text("#!/bin/sh\n")
    (tmp_path / "dsh").chmod(0o755)
    assert catalog.resolve_base_argv(get_spec("dsh")) == [str(tmp_path / "dst"), "."]


async def test_detect_lists_the_whole_catalog_with_what_each_can_do(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("gemini", "cbc"):
        f = bin_dir / name
        f.write_text(f"#!/bin/sh\necho {name} 9.9.9\n")
        f.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    d = FakeDaemon.open(tmp_path / "home")
    res = await detect(Settings(disabled_agents=["aider"]), d.paths)
    by = {a.id: a for a in res.agents}
    assert len(by) == 47
    assert by["gemini"].path == str(bin_dir / "gemini") and by["gemini"].version == "gemini 9.9.9"
    assert by["codebuddy"].command == "cbc" and by["codebuddy"].path  # found by its alias
    assert by["claude"].path is None and by["claude"].hooks == "per-run"
    assert by["aider"].disabled and not by["aider"].chat and by["aider"].hooks is None
    g = by["gemini"]
    assert (g.chat, g.chat_kind, g.prompt_mode) == (True, "acp", "flag-prompt-interactive")
    assert g.permissions == ["own", "ask", "full-access"]
    assert (g.hooks, g.hooks_state, g.min_chat_version) == ("managed", "not_installed", "0.68.0")
    assert g.login == ["gemini"] and g.resume
    assert by["codex"].chat_kind == "codex" and by["codex"].hooks == "per-run"
    # Auto: the first found agent in catalog order that is not turned off
    assert first_detected(Settings()) == "codebuddy"
    assert first_detected(Settings(disabled_agents=["codebuddy"])) == "gemini"
    d.store.conn.close()


def test_launch_env_appliers_reach_every_surface():
    seen = []

    def account(agent, surface, env):
        seen.append((agent, surface, dict(env)))
        return {"CODEX_HOME": "/acct/work", "DROP": None} if agent == "codex" else None

    launch_env.register_env_applier(account)
    try:
        out = launch_env.launch_env("codex", "terminal", {"A": "1", "DROP": "x"})
        # v2.14: a removed variable is also named in the remove list, so the child does not get
        # it from the daemon's own environment either (pepo.contracts.launchenv)
        assert out == {"A": "1", "CODEX_HOME": "/acct/work", "PEPO_ENV_REMOVE": "DROP"}
        assert launch_env.launch_env("claude", "chat", {"A": "1"}) == {"A": "1"}
        launch_env.register_env_applier(lambda *a: 1 / 0)  # a broken applier is skipped
        assert launch_env.launch_env("codex", "chat", {})["CODEX_HOME"] == "/acct/work"
    finally:
        launch_env._appliers.clear()
    assert [(a, s) for a, s, _ in seen] == [
        ("codex", "terminal"),
        ("claude", "chat"),
        ("codex", "chat"),
    ]


async def test_a_terminal_start_gets_the_persons_env_the_choices_env_and_the_appliers(
    env, tmp_path, monkeypatch
):
    d, mgr, _att, _srv = env
    from pepo.settings import update_settings

    script = tmp_path / "goose"
    script.write_text('#!/bin/sh\necho "env: $MINE $ACCOUNT $GOOSE_MODE"\nsleep 30\n')
    script.chmod(0o755)
    monkeypatch.setitem(
        CATALOG, "goose", __import__("dataclasses").replace(CATALOG["goose"], command=str(script))
    )
    update_settings(
        d.paths,
        {"agent_default_env": {"goose": {"MINE": "1"}}, "agent_permission_default": "full-access"},
    )
    launch_env.register_env_applier(lambda agent, surface, e: {"ACCOUNT": f"{agent}:{surface}"})
    try:
        a = await mgr.launch(worktree_id="wt_main", agent="goose", prompt=None)
    finally:
        launch_env._appliers.clear()
    pty = d.service("pty")
    # the person's variable, the applier's (the selected account), and Goose's full access
    await wait_for(
        lambda: "env: 1 goose:terminal auto" in "\n".join(pty.snapshot(a.terminal_id).lines)
    )
    assert mgr.get(a.id).permission == "full-access"
    await mgr.stop(a.id)


class _Pty:
    """A terminal that turns bracketed paste on after a moment."""

    def __init__(self, modes_after=2, gone=False):
        self.sent: list[bytes] = []
        self.calls = 0
        self.modes_after = modes_after
        self.gone = gone

    def snapshot(self, tid):
        if self.gone:
            raise KeyError(tid)
        self.calls += 1
        modes = [2004] if self.calls > self.modes_after else []
        return type("S", (), {"lines": ["> "], "modes": modes})()

    async def send(self, tid, data):
        self.sent.append(data)


async def test_a_prompt_for_a_tui_is_pasted_once_it_is_ready_then_submitted():
    pty = _Pty()
    ok = await type_prompt(pty, "t1", "fix the\ntests\x1b[2J", timeout=2, quiet=0.05, settle=0.01)
    assert ok and pty.sent == [b"\x1b[200~fix the\ntests[2J\x1b[201~", b"\r"]
    # never ready: typed as one line when the deadline passes
    slow = _Pty(modes_after=10**6)
    assert await type_prompt(slow, "t1", "a\nb", timeout=0.2, quiet=0.05, settle=0.01)
    assert slow.sent == [b"a b", b"\r"]
    gone = _Pty(gone=True)
    assert not await type_prompt(gone, "t1", "x", timeout=0.2) and gone.sent == []
    assert sanitize("a\r\nb\x07") == "a\nb"


async def test_a_stdin_after_start_agent_gets_its_prompt_typed_in(env, monkeypatch):
    d, mgr, _att, _srv = env
    # `cat` stands in for a TUI that takes no prompt on its command line
    monkeypatch.setitem(
        CATALOG, "aider", __import__("dataclasses").replace(CATALOG["aider"], command="cat")
    )
    monkeypatch.setattr("pepo.agents.startup_prompt.READY_TIMEOUT_S", 0.3)
    monkeypatch.setattr("pepo.agents.startup_prompt.SUBMIT_SETTLE_S", 0.05)
    from pepo.settings import update_settings

    update_settings(d.paths, {"agent_permission_default": "own"})
    a = await mgr.launch(worktree_id="wt_main", agent="aider", prompt="hello tui")
    pty = d.service("pty")
    await wait_for(lambda: any("hello tui" in line for line in pty.snapshot(a.terminal_id).lines))
    assert mgr.get(a.id).state is None  # no hooks: its state is not read
    await mgr.stop(a.id)
