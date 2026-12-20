"""Status hooks for every agent (contracts v2.12, docs/10 section 4): the event vocabulary, the
managed installers, per-run Codex injection, the hook CLI and the transcript verdict."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib

import pytest

from pepo.agents import hook_inject, hook_install, verdict
from pepo.agents.catalog import CATALOG, resolve_executable
from pepo.agents.hook_events import ASK, RULES, canonical
from pepo.agents.hook_specs import (
    HOOK_SPECS,
    MANAGED,
    NOT_PORTED,
    hook_mode,
    is_managed_command,
    managed_command,
    reports_state,
)
from pepo.contracts.rpc import HookIngestParams
from pepo.contracts.status import TurnOutcome
from pepo.contracts.testing import FakeDaemon

from .test_agents import launch, row, wait_for

# ---------------------------------------------------------------------------- vocabulary


def name(agent, event, /, prev=None, **payload):
    got = canonical(agent, {"hook_event_name": event, **payload}, prev)
    return got["hook_event_name"] if got else None


def test_every_hook_target_has_rules_and_claude_is_untouched():
    from pepo.agents.hook_events_r2 import RULES as RULES_WITH_MEMORY

    for agent in HOOK_SPECS:
        assert agent in RULES or agent in RULES_WITH_MEMORY, agent
    payload = {"hook_event_name": "PostCompact", "trigger": "manual", "x": 1}
    assert canonical("claude", payload) is payload
    assert canonical("nobody", {"hook_event_name": "Stop"}) is None


@pytest.mark.parametrize(
    ("source", "event", "payload", "want"),
    [
        ("gemini", "BeforeAgent", {}, "UserPromptSubmit"),
        ("gemini", "BeforeTool", {}, "PreToolUse"),
        ("gemini", "AfterTool", {}, "PostToolUse"),
        ("gemini", "AfterAgent", {}, "Stop"),
        ("gemini", "SessionStart", {}, None),
        ("cursor", "beforeSubmitPrompt", {}, "UserPromptSubmit"),
        ("cursor", "beforeShellExecution", {"command": "ls"}, "PreToolUse"),
        ("cursor", "stop", {"status": "completed"}, "Stop"),
        ("cursor", "stop", {"status": "error"}, "StopFailure"),
        ("cursor", "stop", {"status": "aborted"}, "Interrupt"),
        ("cursor", "sessionEnd", {}, "SessionEnd"),
        ("codex", "PermissionRequest", {}, "PermissionRequest"),
        ("codex", "Interrupt", {}, "Interrupt"),
        ("codex", "SubagentStop", {}, None),
        ("codex", "PreToolUse", {"agent_id": "child-1"}, None),  # a subagent never moves the row
        ("codebuddy", "SessionStart", {"source": "startup"}, None),
        ("codebuddy", "PermissionRequest", {}, None),
        ("qoder", "Stop", {"is_interrupt": True}, "Interrupt"),
        ("qwen-code", "StopFailure", {}, "StopFailure"),
        ("command-code", "UserPromptSubmit", {}, None),
        ("command-code", "Stop", {}, "Stop"),
        ("copilot", "userPromptSubmitted", {}, "UserPromptSubmit"),
        ("copilot", "agentStop", {}, "Stop"),
        ("copilot", "ErrorOccurred", {"recoverable": True}, "PostToolUse"),
        ("copilot", "ErrorOccurred", {}, "StopFailure"),
        ("copilot", "Notification", {"notificationType": "permission_prompt"}, "Notification"),
        ("copilot", "Notification", {"notification_type": "info"}, None),
        ("devin", "PostCompaction", {}, "PostToolUse"),
        ("devin", "Stop", {"is_interrupt": True}, "Interrupt"),
        ("devin", "SessionStart", {}, None),
        ("droid", "PreToolUse", {"tool_input": {"riskLevel": "high"}}, "PermissionRequest"),
        ("droid", "Notification", {"message": "Droid needs your approval"}, "Notification"),
        ("droid", "Notification", {"message": "Waiting for your input"}, "Stop"),
        (
            "droid",
            "Notification",
            {"message": "waiting for input", "notification_type": "idle_prompt"},
            "Interrupt",
        ),
        ("droid", "Notification", {"message": "task confirmed"}, None),
        ("kimi", "SessionStart", {"source": "resume"}, "SessionStart"),
        ("kimi", "SessionStart", {"source": "startup"}, None),
        ("kimi", "Interrupt", {}, "Interrupt"),
        ("zcode", "SessionStart", {"source": "compact"}, None),
        ("zcode", "Stop", {"is_interrupt": True}, "Interrupt"),
        ("muse", "PermissionRequest", {}, None),
        ("muse", "Notification", {"notification_type": "permission_prompt"}, "Notification"),
        ("grok", "stop_cancelled", {}, "Interrupt"),
        ("grok", "StopFailure", {}, "StopFailure"),
        ("grok", "user_prompt_submit", {}, "UserPromptSubmit"),
        ("grok", "notification", {"notification_type": "idle_prompt"}, "Stop"),
    ],
)
def test_each_agents_event_is_the_claude_event_that_means_the_same(source, event, payload, want):
    assert name(source, event, **payload) == want


def test_a_question_tool_reads_as_a_question_for_every_agent():
    for source, tool in (
        ("kimi", "ask_user_question"),
        ("droid", "AskUser"),
        ("zcode", "AskUserQuestion"),
    ):
        got = canonical(source, {"hook_event_name": "PreToolUse", "tool_name": tool})
        assert got["tool_name"] == ASK, source
    # CodeBuddy's PreToolUse is always work; its question arrives as a Notification
    got = canonical("codebuddy", {"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion"})
    assert "tool_name" not in got


def test_fields_are_read_under_each_agents_own_keys():
    got = canonical(
        "gemini",
        {
            "hook_event_name": "BeforeAgent",
            "prompt": "fix it",
            "sessionId": "s-9",
            "transcriptPath": "/t.jsonl",
        },
    )
    assert (got["prompt"], got["session_id"], got["transcript_path"]) == (
        "fix it",
        "s-9",
        "/t.jsonl",
    )
    done = canonical("gemini", {"hook_event_name": "AfterAgent", "prompt_response": "all green"})
    assert done["last_assistant_message"] == "all green" and "prompt" not in done
    tool = canonical(
        "cursor", {"hook_event_name": "preToolUse", "toolName": "Write", "toolInput": {"path": "a"}}
    )
    assert tool["tool_name"] == "Write" and tool["tool_input"] == {"path": "a"}
    # cursor's afterAgentResponse does not wake a row that already rests
    assert name("cursor", "afterAgentResponse", prev="done") is None
    assert name("cursor", "afterAgentResponse", prev="working") == "PostToolUse"


# ---------------------------------------------------------------------------- applied to a row


async def as_agent(env, agent):
    """A live terminal session that pepo believes is `agent` (the fake waits at a trust screen and
    sends no hook of its own)."""
    d, mgr, att, _srv = env
    a = await launch(mgr, "trust", prompt=None)
    with d.store.tx() as c:
        c.execute("UPDATE agent_sessions SET agent=? WHERE id=?", (agent, a.id))
    return d, mgr, att, a


def send(mgr, a, source, event, **payload):
    return mgr.ingest(
        HookIngestParams(
            source=source,
            agent_session_id=a.id,
            event={"hook_event_name": event, **payload},
        ),
        caller=f"terminal:{a.terminal_id}",
    )


async def test_a_codex_terminal_reports_its_whole_turn(env):
    d, mgr, att, a = await as_agent(env, "codex")
    assert send(mgr, a, "codex", "SessionStart", session_id="thread-1") == "done"
    assert row(mgr, a.id).list_status == "idle"
    assert row(mgr, a.id).provider_session_id == "thread-1"
    assert send(mgr, a, "codex", "UserPromptSubmit", prompt="fix the build") == "working"
    assert row(mgr, a.id).last_text == "fix the build"
    send(mgr, a, "codex", "PreToolUse", tool_name="shell", tool_input={"command": "make"})
    assert row(mgr, a.id).last_tool == "shell"
    assert send(mgr, a, "codex", "PermissionRequest", tool_name="shell") == "waiting"
    assert row(mgr, a.id).list_status == "permission"
    assert [e.kind for e in att.entries()] == ["agent"]
    send(mgr, a, "codex", "PostToolUse", tool_name="shell")
    assert send(mgr, a, "codex", "Stop", last_assistant_message="built") == "done"
    r = row(mgr, a.id)
    assert (r.list_status, r.last_text, r.outcome) == ("done", "built", "success")
    assert att.records[-1]["kind"] == "done"
    # a subagent's event is stored and changes nothing
    assert send(mgr, a, "codex", "PreToolUse", agent_id="child") == "done"
    stored = d.store.conn.execute(
        "SELECT COUNT(*) FROM hook_events WHERE agent_session_id=? AND source='codex'", (a.id,)
    ).fetchone()[0]
    assert stored == 7
    send(mgr, a, "codex", "UserPromptSubmit", prompt="again")
    assert row(mgr, a.id).outcome is None  # a new turn: the old verdict is history
    assert send(mgr, a, "codex", "Interrupt") == "done"
    assert (row(mgr, a.id).list_status, row(mgr, a.id).outcome) == ("interrupted", "cancellation")


async def test_gemini_and_cursor_rows_move_by_their_own_events(env):
    _d, mgr, att, a = await as_agent(env, "gemini")
    assert send(mgr, a, "gemini", "BeforeAgent", prompt="add a test") == "working"
    assert send(mgr, a, "gemini", "BeforeTool", tool_name="write_file") == "working"
    assert send(mgr, a, "gemini", "AfterAgent", prompt_response="added") == "done"
    assert (row(mgr, a.id).list_status, row(mgr, a.id).last_text) == ("done", "added")
    with _d.store.tx() as c:
        c.execute("UPDATE agent_sessions SET agent='cursor' WHERE id=?", (a.id,))
    assert send(mgr, a, "cursor", "beforeSubmitPrompt", prompt="next") == "working"
    assert send(mgr, a, "cursor", "stop", status="error") == "done"
    assert (row(mgr, a.id).list_status, row(mgr, a.id).outcome) == ("failed", "failure")
    assert att.records[-1]["kind"] == "failed"


# ---------------------------------------------------------------------------- transcript verdict


def jsonl(path, rows):
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return str(path)


def assistant(text, **extra):
    message = {
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        **extra.pop("message", {}),
    }
    return {"type": "assistant", "message": message, **extra}


def user(text):
    return {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    }


def test_claudes_transcript_says_how_the_turn_ended(tmp_path):
    done = [user("fix it"), assistant("done", message={"stop_reason": "end_turn"})]
    assert verdict.claude_outcome(done) == TurnOutcome.SUCCESS
    stopped = [user("fix it"), assistant("working"), user("[Request interrupted by user]")]
    assert verdict.claude_outcome(stopped) == TurnOutcome.CANCELLATION
    failed = [user("fix it"), assistant("API Error: 529", isApiErrorMessage=True)]
    assert verdict.claude_outcome(failed) == TurnOutcome.FAILURE
    tool = {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]},
    }
    assert verdict.claude_outcome([user("fix it"), assistant("..."), tool]) is None
    assert verdict.claude_outcome([user("only a prompt")]) is None
    path = jsonl(tmp_path / "t.jsonl", [{"big": "x" * 5000}, *stopped])
    assert verdict.transcript_outcome("claude", path) == TurnOutcome.CANCELLATION
    assert verdict.tail_rows(path, limit=200)[-1] == stopped[-1]  # a cut first line is dropped
    assert verdict.transcript_outcome("claude", str(tmp_path / "missing.jsonl")) is None
    assert verdict.transcript_outcome("gemini", path) is None


def test_codexs_rollout_says_how_the_turn_ended():
    def ev(kind, **more):
        return {"type": "event_msg", "payload": {"type": kind, **more}}

    assert verdict.codex_outcome([ev("task_started"), ev("task_complete")]) == TurnOutcome.SUCCESS
    aborted = [ev("task_started"), ev("turn_aborted", reason="interrupted")]
    assert verdict.codex_outcome(aborted) == TurnOutcome.CANCELLATION
    assert verdict.codex_outcome([ev("task_complete"), ev("task_started")]) is None


async def test_a_plain_stop_is_settled_from_the_transcript(env, tmp_path):
    _d, mgr, att, a = await as_agent(env, "fake")
    stopped = jsonl(
        tmp_path / "s.jsonl", [user("go"), assistant("hm"), user("[Request interrupted by user]")]
    )
    send(mgr, a, "claude", "UserPromptSubmit", prompt="go", transcript_path=stopped)
    assert send(mgr, a, "claude", "Stop", transcript_path=stopped) == "done"
    r = row(mgr, a.id)
    assert (r.list_status, r.outcome) == ("interrupted", "cancellation")
    assert not [x for x in att.records if x["kind"] == "done"]  # a stop by the person is no news

    failed = jsonl(
        tmp_path / "f.jsonl", [user("go"), assistant("API Error", isApiErrorMessage=True)]
    )
    send(mgr, a, "claude", "UserPromptSubmit", prompt="go")
    send(mgr, a, "claude", "Stop", transcript_path=failed)
    assert (row(mgr, a.id).list_status, row(mgr, a.id).outcome) == ("failed", "failure")
    assert att.records[-1]["kind"] == "failed"

    fine = jsonl(
        tmp_path / "ok.jsonl", [user("go"), assistant("ok", message={"stop_reason": "end_turn"})]
    )
    send(mgr, a, "claude", "UserPromptSubmit", prompt="go")
    send(mgr, a, "claude", "Stop", transcript_path=fine)
    assert (row(mgr, a.id).list_status, row(mgr, a.id).outcome) == ("done", "success")


# ---------------------------------------------------------------------------- managed installs


@pytest.fixture
def paths(tmp_path, monkeypatch):
    for var in (
        "KIMI_CODE_HOME",
        "GROK_HOME",
        "COPILOT_HOME",
        "QWEN_HOME",
        "QODERCN_CONFIG_DIR",
        "FACTORY_HOME_OVERRIDE",
    ):
        monkeypatch.delenv(var, raising=False)
    d = FakeDaemon.open(tmp_path)
    yield d.paths
    d.store.conn.close()


def test_the_hook_targets_are_all_of_orcas_23_and_its_two_plugin_families():
    orca = {
        "claude", "openclaude", "codex", "qoder", "qoder-cn", "qwen-code", "codebuddy", "gemini",
        "antigravity", "amp", "cursor", "droid", "command-code", "grok", "copilot", "hermes",
        "devin", "kimi", "muse", "zcode", "dsh", "jcode", "kiro",
    }  # fmt: skip
    plugins = {"opencode", "opencode2", "mimo-code", "pi", "omp", "prime-agent"}
    assert len(orca) == 23
    # v2.14: nothing of orca's is left out
    assert set(HOOK_SPECS) == orca | plugins and not NOT_PORTED
    assert len(HOOK_SPECS) == 29 and len(MANAGED) == 22
    assert hook_mode("claude") == hook_mode("codex") == hook_mode("fake") == "per-run"
    assert hook_mode("opencode") == hook_mode("mimo-code") == hook_mode("pi") == "per-run"
    assert hook_mode("gemini") == hook_mode("prime-agent") == "managed"
    assert hook_mode("aider") is None
    for agent in HOOK_SPECS:
        assert agent in CATALOG, agent


def test_a_managed_command_does_nothing_outside_a_pepo_terminal(tmp_path):
    cmd = managed_command("gemini", "AfterAgent", python=sys.executable)
    assert is_managed_command(cmd) and not is_managed_command("echo hi")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PEPO_")}
    env["PEPO_HOME"] = str(tmp_path / "home")
    out = subprocess.run(
        ["/bin/sh", "-c", cmd], input=b'{"x":1}', env=env, capture_output=True, timeout=20
    )
    assert out.returncode == 0 and out.stdout == b""
    assert not (tmp_path / "home").exists()  # no spool, no log: Python never started
    # inside one (no daemon here) the event is spooled for the next daemon
    env["PEPO_AGENT_SESSION_ID"] = "as_1"
    env["PEPO_TERMINAL_ID"] = "term_1"
    env["PEPO_SOCKET"] = "/tmp/pepo-test-no-daemon.sock"  # short: AF_UNIX paths are limited
    env["PYTHONPATH"] = os.pathsep.join(sys.path)
    out = subprocess.run(
        ["/bin/sh", "-c", cmd],
        input=b'{"prompt_response":"ok"}',
        env=env,
        capture_output=True,
        timeout=20,
    )
    assert out.returncode == 0 and out.stdout == b""
    spooled = list((tmp_path / "home" / "run" / "hook-spool").glob("*.json"))
    assert spooled, (out, list((tmp_path / "home").rglob("*")))
    params = json.loads(spooled[0].read_text())["params"]
    assert params["source"] == "gemini" and params["agent_session_id"] == "as_1"
    assert params["event"] == {"prompt_response": "ok", "hook_event_name": "AfterAgent"}


# the styles added in v2.14 have their own tests (tests/agents/test_r2_hooks.py)
_R2 = ("antigravity", "amp", "hermes", "dsh", "jcode", "kiro", "prime-agent")


@pytest.mark.parametrize("agent", [a for a in MANAGED if a not in ("kimi", "muse", *_R2)])
def test_install_status_remove_keeps_what_the_person_wrote(paths, agent):
    spec = HOOK_SPECS[agent]
    path = hook_install.config_path(spec, paths)
    own_file = spec.style in hook_install.OWN_FILE_STYLES
    mine = {"type": "command", "command": "/usr/local/bin/my-hook"}
    first = spec.events[0]
    if not own_file:
        path.parent.mkdir(parents=True)
        events = {first: [{"hooks": [mine]}], "MyOwnEvent": [{"hooks": [mine]}]}
        hooks = {"events": events} if spec.style == "zcode" else events
        path.write_text(json.dumps({"theme": "dark", "hooks": hooks}))
    assert hook_install.status(spec, paths).state == "not_installed"

    res = hook_install.install(spec, paths)
    assert (res.state, res.config_path, res.events) == ("installed", str(path), list(spec.events))
    config = json.loads(path.read_text())
    events = config["hooks"]["events"] if spec.style == "zcode" else config["hooks"]
    for event in spec.events:
        commands = [c for d in events[event] for c in hook_install._commands(d)]
        assert managed_command(agent, event) in commands, event
    if spec.style in ("cursor", "copilot"):
        assert config["version"] == 1
    if spec.style == "gemini":
        assert events["AfterAgent"][-1]["hooks"][0]["timeout"] == 10_000
    if spec.matcher:
        assert events[spec.matcher[0]][-1]["matcher"] == "*"
    # again: no second copy
    hook_install.install(spec, paths)
    again = json.loads(path.read_text())
    again_events = again["hooks"]["events"] if spec.style == "zcode" else again["hooks"]
    assert len(again_events[first]) == len(events[first])

    # one event lost by hand: partial, and said
    del again_events[spec.events[-1]]
    path.write_text(json.dumps(again))
    partial = hook_install.status(spec, paths)
    assert partial.state == "partial" and spec.events[-1] in partial.detail
    assert hook_install.reconcile(paths, [agent])[0].state == "installed"

    assert hook_install.remove(spec, paths).state == "not_installed"
    if own_file:
        assert not path.exists()
    else:
        left = json.loads(path.read_text())
        left_events = left["hooks"]["events"] if spec.style == "zcode" else left["hooks"]
        assert left["theme"] == "dark"
        assert left_events == {first: [{"hooks": [mine]}], "MyOwnEvent": [{"hooks": [mine]}]}


def test_a_config_pepo_cannot_parse_is_never_rewritten(paths):
    spec = HOOK_SPECS["gemini"]
    path = hook_install.config_path(spec, paths)
    path.parent.mkdir(parents=True)
    path.write_text("{ not json")
    res = hook_install.install(spec, paths)
    assert res.state == "error" and res.detail == "Could not parse settings.json"
    assert path.read_text() == "{ not json"
    assert hook_install.remove(spec, paths).state == "error"
    assert path.read_text() == "{ not json"


def test_a_private_config_stays_private(paths):
    """A 0600 file that holds keys is not opened up by install or remove; new files are 0600."""
    for agent in ("gemini", "kimi"):
        spec = HOOK_SPECS[agent]
        path = hook_install.config_path(spec, paths)
        path.parent.mkdir(parents=True)
        path.write_text('api_key = "k"\n' if agent == "kimi" else '{"mcpServers": {}}')
        path.chmod(0o600)
        assert hook_install.install(spec, paths).state == "installed"
        assert path.stat().st_mode & 0o777 == 0o600
        assert hook_install.remove(spec, paths).state == "not_installed"
        assert path.stat().st_mode & 0o777 == 0o600
        # no temp file left; the one backup of the person's version is as private as the file
        backup = path.with_name(path.name + ".bak")
        assert sorted(p.name for p in path.parent.iterdir()) == [path.name, backup.name]
        assert backup.stat().st_mode & 0o777 == 0o600
    shared = hook_install.config_path(HOOK_SPECS["cursor"], paths)
    shared.parent.mkdir(parents=True)
    shared.write_text("{}")
    shared.chmod(0o644)  # the person's own choice is kept as well
    hook_install.install(HOOK_SPECS["cursor"], paths)
    assert shared.stat().st_mode & 0o777 == 0o644
    fresh = hook_install.config_path(HOOK_SPECS["grok"], paths)
    hook_install.install(HOOK_SPECS["grok"], paths)
    assert fresh.stat().st_mode & 0o777 == 0o600


def test_a_moved_config_home_and_a_symlinked_config(paths, tmp_path, monkeypatch):
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grok-home"))
    spec = HOOK_SPECS["grok"]
    assert (
        hook_install.config_path(spec, paths)
        == tmp_path / "grok-home" / "hooks" / "pepo-status.json"
    )
    real = tmp_path / "dotfiles" / "cursor-hooks.json"
    real.parent.mkdir()
    real.write_text("{}")
    link = hook_install.config_path(HOOK_SPECS["cursor"], paths)
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    assert hook_install.install(HOOK_SPECS["cursor"], paths).state == "installed"
    assert link.is_symlink() and "beforeSubmitPrompt" in json.loads(real.read_text())["hooks"]


def test_kimi_hooks_are_a_marked_block_of_its_toml(paths):
    spec = HOOK_SPECS["kimi"]
    path = hook_install.config_path(spec, paths)
    path.parent.mkdir(parents=True)
    own = 'default_model = "k2"\n\n[[hooks]]\nevent = "Stop"\ncommand = "say done"\n'
    path.write_text(own)
    assert hook_install.install(spec, paths).state == "installed"
    data = tomllib.loads(path.read_text())
    assert data["default_model"] == "k2" and len(data["hooks"]) == 1 + len(spec.events)
    start = next(h for h in data["hooks"] if h["event"] == "SessionStart")
    assert start["matcher"] == "^resume$" and start["command"] == managed_command(
        "kimi", "SessionStart"
    )
    assert hook_install.install(spec, paths).state == "installed"  # no second block
    assert path.read_text().count(hook_install.KIMI_START) == 1
    assert hook_install.remove(spec, paths).state == "not_installed"
    assert path.read_text() == own
    # an inline array cannot take [[hooks]] tables after it: said, and left alone
    path.write_text('hooks = [{ event = "Stop", command = "x" }]\n')
    res = hook_install.install(spec, paths)
    assert res.state == "error" and "inline `hooks = [...]`" in res.detail
    assert path.read_text() == 'hooks = [{ event = "Stop", command = "x" }]\n'


def test_muse_reads_pepos_own_file_named_in_its_settings(paths):
    spec = HOOK_SPECS["muse"]
    settings = hook_install.config_path(spec, paths)
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"model": "m"}))
    assert hook_install.install(spec, paths).state == "installed"
    own = hook_install.pointer_file(paths, spec)
    assert json.loads(settings.read_text()) == {"model": "m", "managed_hooks_path": str(own)}
    assert set(json.loads(own.read_text())["hooks"]) == set(spec.events)
    assert hook_install.remove(spec, paths).state == "not_installed"
    assert json.loads(settings.read_text()) == {"model": "m"} and not own.exists()
    # another tool's managed hooks file is never taken over
    settings.write_text(json.dumps({"managed_hooks_path": "/elsewhere/hooks.json"}))
    res = hook_install.install(spec, paths)
    assert res.state == "error" and "/elsewhere/hooks.json" in res.detail
    assert json.loads(settings.read_text()) == {"managed_hooks_path": "/elsewhere/hooks.json"}


def test_an_agent_reports_state_once_its_hooks_are_installed(paths):
    assert reports_state("codex", paths) and reports_state("claude")
    assert not reports_state("gemini", paths) and not reports_state("aider", paths)
    hook_install.install(HOOK_SPECS["gemini"], paths)
    assert reports_state("gemini", paths)
    assert not reports_state("gemini")  # unknown without the files: not claimed


async def test_hooks_rpc_installs_keeps_and_removes(env):
    d, _mgr, _att, _srv = env
    from pepo.contracts import rpc
    from pepo.contracts.rpc import ErrorCode, RpcError
    from pepo.contracts.runtime import registered_handlers
    from pepo.settings import read_settings

    async def call(method, params=None, caller="owner"):
        model = rpc.METHODS[method][0]
        res = await registered_handlers()[method](
            d.call(caller), model.model_validate(params or {})
        )
        return res.model_dump(mode="json")

    by = {h["agent"]: h for h in (await call("agent.hooks.status"))["hooks"]}
    assert by["claude"]["state"] == by["codex"]["state"] == "per-run"
    assert "PermissionRequest" in by["claude"]["events"] and "Stop" in by["codex"]["events"]
    assert by["gemini"]["state"] == "not_installed" and not by["gemini"]["kept"]
    res = await call("agent.hooks.install", {"agent": "gemini"})
    assert res["state"] == "installed" and res["kept"]
    assert read_settings(d.paths).managed_agent_hooks == ["gemini"]
    detected = {a["id"]: a for a in (await call("agent.detect"))["agents"]}
    assert detected["gemini"]["hooks_state"] == "installed"
    assert {h["agent"]: h for h in (await call("agent.hooks.status"))["hooks"]}["gemini"]["kept"]
    # an agent may not write into another agent's config, or take pepo's hooks out
    for method in ("agent.hooks.install", "agent.hooks.remove"):
        with pytest.raises(RpcError) as ei:
            await call(method, {"agent": "gemini"}, caller="terminal:term_x")
        assert ei.value.code == ErrorCode.REFUSED
    res = await call("agent.hooks.remove", {"agent": "gemini"})
    assert res["state"] == "not_installed"
    assert read_settings(d.paths).managed_agent_hooks == []
    for agent in ("codex", "aider"):
        with pytest.raises(RpcError, match="no status hooks pepo installs"):
            await call("agent.hooks.install", {"agent": agent})


# ---------------------------------------------------------------------------- per-run Codex


def test_codex_hook_flags_are_toml_for_this_start_alone():
    flags = hook_inject.codex_hook_flags(python="/py/python")
    pairs = dict(f.split("=", 1) for f in flags[1::2])
    assert flags[0::2] == ["-c"] * len(HOOK_SPECS["codex"].events)
    assert set(pairs) == {f"hooks.{e}" for e in HOOK_SPECS["codex"].events}
    stop = tomllib.loads(f"v = {pairs['hooks.Stop']}")["v"]
    assert stop == [
        {
            "hooks": [
                {
                    "type": "command",
                    "command": "/py/python -m pepo.cli.hook codex Stop",
                    "timeout": 10,
                }
            ]
        }
    ]
    assert tomllib.loads(f"v = {pairs['hooks.PreToolUse']}")["v"][0]["matcher"] == "*"


async def test_codex_is_asked_for_the_hash_that_trusts_exactly_pepos_hooks(tmp_path):
    base = resolve_executable(CATALOG["fake-codex"])
    hook_inject._cache.clear()
    args = await hook_inject.codex_hook_args(base, cwd=str(tmp_path), source="fake-codex")
    assert args[-2] == "-c" and args[-1].startswith("hooks.state={")
    listed = await hook_inject._list_session_hooks(base, args, str(tmp_path), dict(os.environ))
    assert [h["trustStatus"] for h in listed] == ["trusted"] * 7
    untrusted = await hook_inject._list_session_hooks(
        base, hook_inject.codex_hook_flags("fake-codex"), str(tmp_path), dict(os.environ)
    )
    assert {h["trustStatus"] for h in untrusted} == {"untrusted"}
    # a Codex that cannot say: no hooks, never an error
    assert await hook_inject.codex_hook_args(["/bin/echo"], cwd=str(tmp_path)) == []


# ---------------------------------------------------------------------------- the hook CLI


def test_parse_event_fills_in_the_name_and_survives_odd_payloads():
    from pepo.cli.hook import parse_event

    assert parse_event("gemini", b"", "AfterAgent") == {"hook_event_name": "AfterAgent"}
    assert (
        parse_event("copilot", b'{"hookType":"agentStop"}', "Stop")["hook_event_name"]
        == "agentStop"
    )
    assert parse_event("cursor", b'{"hook_event_name":"stop"}', "x")["hook_event_name"] == "stop"
    assert parse_event("kimi", b"not json", "Stop") == {
        "raw": "not json",
        "hook_event_name": "Stop",
    }
    with pytest.raises(ValueError):
        parse_event("claude", b"not json")


async def test_an_installed_hook_moves_the_row_end_to_end(env):
    """`pepo hook codex Stop` run by a process in the agent's terminal env reaches the daemon."""
    d, mgr, _att, a = await as_agent(env, "codex")
    token = d.store.conn.execute(
        "SELECT caller_token FROM agent_sessions WHERE id=?", (a.id,)
    ).fetchone()[0]
    env_vars = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(sys.path),
        "PEPO_AGENT_SESSION_ID": a.id,
        "PEPO_TERMINAL_ID": a.terminal_id,
        "PEPO_CALLER": f"terminal:{a.terminal_id}",
        "PEPO_CALLER_TOKEN": token,
    }

    async def hook(event, payload):
        import asyncio

        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "pepo.cli.hook",
            "codex",
            event,
            env=env_vars,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        out, _ = await proc.communicate(json.dumps(payload).encode())
        assert proc.returncode == 0 and out == b""  # nothing is ever printed for Codex

    await hook("UserPromptSubmit", {"hook_event_name": "UserPromptSubmit", "prompt": "ship"})
    await wait_for(lambda: row(mgr, a.id).state == "working")
    await hook("Stop", {"last_assistant_message": "shipped"})  # named by the argument alone
    await wait_for(lambda: row(mgr, a.id).state == "done")
    assert row(mgr, a.id).last_text == "shipped"


def test_the_version_pepo_replaces_is_kept_as_a_backup(paths):
    """orca keeps one earlier version of an agent's config it edits (hooks-json-write.ts:56-58,
    rolling-file-backup.ts). A file that is pepo's alone gets none."""
    spec = HOOK_SPECS["gemini"]
    path = hook_install.config_path(spec, paths)
    path.parent.mkdir(parents=True)
    theirs = '{"theme":"dark"}'
    path.write_text(theirs)
    backup = path.with_name(path.name + ".bak")
    assert hook_install.install(spec, paths).state == "installed"
    assert backup.read_text() == theirs
    installed = path.read_text()
    # the same install again writes nothing, so the person's version is still the backup
    assert hook_install.install(spec, paths).state == "installed"
    assert backup.read_text() == theirs and path.read_text() == installed
    assert hook_install.remove(spec, paths).state == "not_installed"
    assert json.loads(path.read_text()) == json.loads(theirs)
    assert backup.read_text() == installed  # one version back, each time
    # a backup path that is a link could send the copy into another file: refused, nothing written
    elsewhere = paths.agent_home / "elsewhere.txt"
    elsewhere.write_text("not a backup")
    backup.unlink()
    backup.symlink_to(elsewhere)
    before = path.read_text()
    res = hook_install.install(spec, paths)
    assert res.state == "error" and "settings.json.bak" in (res.detail or "")
    assert path.read_text() == before and elsewhere.read_text() == "not a backup"
    # files that are pepo's alone (Grok's own hooks file) get no backup beside them
    grok = HOOK_SPECS["grok"]
    assert hook_install.install(grok, paths).state == "installed"
    own = hook_install.config_path(grok, paths)
    own.write_text(own.read_text() + "\n")  # not what pepo writes: the next install rewrites it
    assert hook_install.install(grok, paths).state == "installed"
    assert [p.name for p in own.parent.iterdir()] == [own.name]
