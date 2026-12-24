"""Stand-in agents that load pepo's real hook and plugin files (contracts v2.14, docs/10-p5.html
section 4). None of these agents is installed here, so each has a stand-in that does what the
agent does with a hook: OpenCode imports a plugin from its config folder and calls server(), Pi
loads `--extension`, Amp loads its plugins folder, Hermes loads the plugins its config enables,
and agy, DSH, Kiro and jcode run the command their config names. The stand-in then plays one turn
and pepo's row must follow it. The files they load are the ones pepo installs or hands over.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pepo.agents import hook_install
from pepo.agents.hook_specs import HOOK_SPECS
from pepo.settings import update_settings

STANDINS = Path(__file__).parent / "standins"
NODE = shutil.which("node")


def _node_runs_typescript() -> bool:
    if not NODE:
        return False
    try:
        out = subprocess.run([NODE, "--version"], capture_output=True, text=True, timeout=10).stdout
        major, minor = (int(x) for x in out.strip().lstrip("v").split(".")[:2])
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return (major, minor) >= (23, 6)


needs_node = pytest.mark.skipif(
    not _node_runs_typescript(), reason="needs Node 23.6+ (it runs the plugins' TypeScript)"
)


async def _wait(cond, timeout=30.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = cond()
        if got:
            return got
        await asyncio.sleep(0.05)
    raise AssertionError("timed out")


def _events(d, sid):
    return [
        (r["event_name"], json.loads(r["payload"]))
        for r in d.store.conn.execute(
            "SELECT event_name, payload FROM hook_events WHERE agent_session_id=? ORDER BY id",
            (sid,),
        )
    ]


def _names(d, sid):
    return [name for name, _p in _events(d, sid)]


def _row(d, sid):
    return d.store.conn.execute("SELECT * FROM agent_sessions WHERE id=?", (sid,)).fetchone()


def _screen(d, tid) -> str:
    return "\n".join(d.service("pty").snapshot(tid).lines)


async def _play(env, agent, command, monkeypatch, *, until, extra_env=None):
    """Start `agent` with the stand-in as its program and wait until its row is `until`."""
    d, mgr, _att, _srv = env
    monkeypatch.setenv("HOME", str(d.paths.agent_home))
    # the extension keeps only the newest waiting event, so a step must outlast a slow delivery
    monkeypatch.setenv("HOST_STEP_MS", "150")
    for key, value in (extra_env or {}).items():
        monkeypatch.setenv(key, value)
    update_settings(d.paths, {"agent_cmd_overrides": {agent: command}})
    s = await mgr.launch(worktree_id="wt_main", agent=agent, prompt=None)

    def reached():
        row = _row(d, s.id)
        if "STANDIN FAILED" in _screen(d, s.terminal_id) or row["ended_at"] is not None:
            raise AssertionError(_screen(d, s.terminal_id))
        if until.startswith("event:"):
            names = _names(d, s.id)
            return bool(names) and names[-1] == until[6:] and row
        return row["list_status"] == until and row

    try:
        row = await _wait(reached)
    except AssertionError:
        raise AssertionError(
            f"{_names(d, s.id)}\n{dict(_row(d, s.id))}\n{_screen(d, s.terminal_id)}"
        ) from None
    return d, s, row


# ---------------------------------------------------------------------------- in-agent plugins


@needs_node
@pytest.mark.parametrize(
    ("agent", "var", "first"),
    [
        ("opencode", "OPENCODE_CONFIG_DIR", "SessionStart"),
        ("opencode2", "OPENCODE_CONFIG_DIR", "SessionStart"),
        ("mimo-code", "MIMOCODE_CONFIG_DIR", "MessagePart"),
    ],
)
async def test_the_opencode_plugin_reports_a_turn(env, monkeypatch, agent, var, first):
    monkeypatch.delenv(var, raising=False)
    d, s, row = await _play(
        env, agent, f"{NODE} {STANDINS / 'opencode_host.mjs'}", monkeypatch, until="done"
    )
    names = _names(d, s.id)
    assert names[0] == first and "SessionBusy" in names and names[-1] == "SessionIdle"
    parts = [p for n, p in _events(d, s.id) if n == "MessagePart"]
    assert parts[0]["role"] == "user" and parts[0]["text"] == "fix the bug"
    assert row["state"] == "done" and row["last_text"] == "The bug is fixed."
    assert row["provider_session_id"] == "ses_root"
    # nothing was written into the agent's own folders: the plugin came through pepo's layer
    overlay = d.paths.home / "agent-plugins" / agent / "config" / "plugins"
    assert [p.name for p in overlay.glob("pepo-*-status.js")]
    assert not (d.paths.agent_home / ".config").exists()


@needs_node
async def test_an_opencode_permission_prompt_shows_as_waiting(env, monkeypatch):
    monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    d, s, row = await _play(
        env,
        "opencode",
        f"{NODE} {STANDINS / 'opencode_host.mjs'}",
        monkeypatch,
        until="permission",
        extra_env={"HOST_SCENARIO": "permission"},
    )
    assert row["state"] == "waiting" and row["last_tool"] == "bash"
    await _wait(lambda: _row(d, s.id)["list_status"] == "done")


@needs_node
async def test_the_persons_own_opencode_config_folder_still_loads(env, monkeypatch, tmp_path):
    theirs = tmp_path / "their-opencode"
    (theirs / "plugins").mkdir(parents=True)
    (theirs / "opencode.json").write_text('{"theme": "mine"}')
    (theirs / "plugins" / "mine.js").write_text("export default {}\n")
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(theirs))
    d, s, _row_ = await _play(
        env, "opencode", f"{NODE} {STANDINS / 'opencode_host.mjs'}", monkeypatch, until="done"
    )
    overlays = list((d.paths.home / "agent-plugins" / "opencode" / "config-overlays").iterdir())
    assert len(overlays) == 1
    overlay = overlays[0]
    assert (overlay / "opencode.json").is_symlink()
    assert (overlay / "opencode.json").read_text() == '{"theme": "mine"}'
    assert (overlay / "plugins").is_dir() and not (overlay / "plugins").is_symlink()
    assert (overlay / "plugins" / "mine.js").is_symlink()
    assert (overlay / "plugins" / "pepo-opencode-status.js").is_file()
    assert (overlay / "plugins" / "pepo-opencode-status-tui" / "tui.js").is_file()
    registered = json.loads((overlay / "tui.json").read_text())["plugin"]
    assert registered == [(overlay / "plugins" / "pepo-opencode-status-tui" / "tui.js").as_uri()]
    # their folder is as it was
    assert sorted(p.name for p in theirs.iterdir()) == ["opencode.json", "plugins"]
    assert [p.name for p in (theirs / "plugins").iterdir()] == ["mine.js"]


@needs_node
@pytest.mark.parametrize("agent", ["pi", "omp"])
async def test_the_pi_extension_rides_on_the_command_line(env, monkeypatch, agent):
    d, s, row = await _play(
        env, agent, f"{NODE} {STANDINS / 'pi_host.mjs'}", monkeypatch, until="done"
    )
    argv = json.loads(
        d.store.conn.execute("SELECT argv FROM terminals WHERE id=?", (s.terminal_id,)).fetchone()[
            0
        ]
    )
    at = argv.index("--extension")
    assert argv[at + 1] == str(d.paths.home / "agent-plugins" / agent / "pepo-agent-status.ts")
    names = _names(d, s.id)
    assert names[:2] == ["session_start", "before_agent_start"] or "before_agent_start" in names
    assert "tool_execution_start" in names and names[-1] == "agent_end"
    assert row["state"] == "done" and row["last_text"] == "Added the test."
    assert not (d.paths.agent_home / f".{agent}").exists()


@needs_node
async def test_prime_agent_loads_the_extension_pepo_installed(env, monkeypatch):
    d = env[0]
    spec = HOOK_SPECS["prime-agent"]
    assert hook_install.install(spec, d.paths).state == "installed"
    ext = d.paths.agent_home / ".prime" / "agent" / "extensions" / "pepo-agent-status.ts"
    d, s, row = await _play(
        env,
        "prime-agent",
        f"{NODE} {STANDINS / 'pi_host.mjs'}",
        monkeypatch,
        until="done",
        # Prime Agent loads its extensions in a frontend and in a daemon worker; the extension
        # reports only from the worker, which Prime marks with this variable
        extra_env={"PI_HOST_EXTENSION": str(ext), "PRIME_AGENT_INTERNAL_DAEMON_WORKER": "1"},
    )
    assert row["last_text"] == "Added the test."


@needs_node
@pytest.mark.parametrize("agent", ["pi", "omp", "prime-agent"])
async def test_the_reply_survives_a_slow_daemon(env, monkeypatch, agent):
    """While a delivery takes longer than the agent's next events, the extension's latest-only
    queue drops the message_end, so agent_end has to bring the reply itself."""
    d, mgr = env[0], env[1]
    ingest = mgr.ingest

    def slow(p, *args, **kw):
        if p.event.get("hook_event_name") == "tool_execution_end":  # the event before the reply
            time.sleep(0.6)
        return ingest(p, *args, **kw)

    monkeypatch.setattr(mgr, "ingest", slow)
    extra = {}
    if agent == "prime-agent":
        assert hook_install.install(HOOK_SPECS[agent], d.paths).state == "installed"
        ext = d.paths.agent_home / ".prime" / "agent" / "extensions" / "pepo-agent-status.ts"
        extra |= {"PI_HOST_EXTENSION": str(ext), "PRIME_AGENT_INTERNAL_DAEMON_WORKER": "1"}
    d, s, row = await _play(
        env,
        agent,
        f"{NODE} {STANDINS / 'pi_host.mjs'}",
        monkeypatch,
        until="done",
        extra_env=extra,
    )
    assert row["last_text"] == "Added the test."
    assert "message_end" not in _names(d, s.id)  # the case this test is about did happen


@needs_node
@pytest.mark.parametrize(("end", "status"), [("done", "done"), ("cancelled", "interrupted")])
async def test_the_amp_plugin_reports_a_thread(env, monkeypatch, end, status):
    d = env[0]
    assert hook_install.install(HOOK_SPECS["amp"], d.paths).state == "installed"
    d, s, row = await _play(
        env,
        "amp",
        f"{NODE} {STANDINS / 'amp_host.mjs'}",
        monkeypatch,
        until=status,
        extra_env={"AMP_HOST_END": end},
    )
    assert _names(d, s.id) == [
        "session.start",
        "agent.start",
        "tool.call",
        "tool.result",
        "agent.end",
    ]
    assert row["state"] == "done"
    if end == "done":
        assert row["last_text"] == "Renamed."


@pytest.mark.parametrize("approval", [False, True])
async def test_the_hermes_plugin_reports_a_turn(env, monkeypatch, approval):
    d = env[0]
    monkeypatch.setenv("HERMES_HOME", str(d.paths.agent_home / ".hermes"))
    assert hook_install.install(HOOK_SPECS["hermes"], d.paths).state == "installed"
    extra = {"HERMES_HOST_APPROVAL": "1"} if approval else {}
    command = f"{sys.executable} {STANDINS / 'hermes_host.py'}"
    if approval:
        d, s, row = await _play(
            env, "hermes", command, monkeypatch, until="permission", extra_env=extra
        )
        assert row["last_tool"] == "approval"
        row = await _wait(lambda: (r := _row(d, s.id))["list_status"] == "done" and r)
    else:
        d, s, row = await _play(env, "hermes", command, monkeypatch, until="done")
    # the child's turn and the tool hook after the turn did not move the row
    names = await _wait(lambda: (n := _names(d, s.id))[-1] == "pre_tool_call" and n)
    row = _row(d, s.id)
    assert row["state"] == "done" and row["last_text"] == "Tidied."
    assert row["list_status"] == "done" and names.count("post_llm_call") == 2


# ---------------------------------------------------------------------------- command hooks


async def test_antigravity_hooks_run_as_agy_runs_them(env, monkeypatch):
    d = env[0]
    assert hook_install.install(HOOK_SPECS["antigravity"], d.paths).state == "installed"
    d, s, row = await _play(
        env,
        "antigravity",
        f"{sys.executable} {STANDINS / 'hook_agent.py'} antigravity",
        monkeypatch,
        until="event:TuiConversationChanged",
    )
    names = _names(d, s.id)
    row = await _wait(lambda: (r := _row(d, s.id))["provider_session_id"].startswith("9999") and r)
    assert names == [
        "PreInvocation",
        "PreToolUse",
        "PostToolUse",
        "PreInvocation",
        "Stop",
        "Stop",
        "Stop",
        "TuiConversationChanged",
    ]
    # the turn ended on the lead's last Stop, then the terminal was resumed on another conversation
    assert row["provider_session_id"] == "99999999-2222-3333-4444-555555555555"
    assert row["last_text"] == "Planned."


async def test_an_antigravity_turn_that_fails_is_a_failure(env, monkeypatch):
    d = env[0]
    hook_install.install(HOOK_SPECS["antigravity"], d.paths)
    # no title slot this time: the run ends on the failed Stop
    settings = d.paths.agent_home / ".gemini" / "antigravity-cli" / "settings.json"
    data = json.loads(settings.read_text())
    data["title"]["command"] = "/bin/sh -c 'cat >/dev/null'"
    settings.write_text(json.dumps(data))
    d, s, row = await _play(
        env,
        "antigravity",
        f"{sys.executable} {STANDINS / 'hook_agent.py'} antigravity",
        monkeypatch,
        until="failed",
        extra_env={"AGY_END": "ERROR"},
    )
    assert row["state"] == "done"


async def test_dsh_hooks_run_through_its_patch_file(env, monkeypatch):
    d = env[0]
    monkeypatch.delenv("DSH_HOME", raising=False)
    res = hook_install.install(HOOK_SPECS["dsh"], d.paths)
    assert res.state == "installed" and "dsh-hooks-claude-code" in (res.detail or "")
    d, s, row = await _play(
        env, "dsh", f"{sys.executable} {STANDINS / 'hook_agent.py'} dsh", monkeypatch, until="done"
    )
    assert row["last_text"] == "Ported." and row["provider_session_id"] == "lead"
    assert "SubagentStart" in _names(d, s.id)


async def test_kiro_hooks_run_from_its_hooks_file_and_agent_files(env, monkeypatch):
    d = env[0]
    monkeypatch.delenv("KIRO_HOME", raising=False)
    agents = d.paths.agent_home / ".kiro" / "agents"
    agents.mkdir(parents=True)
    (agents / "reviewer.json").write_text(
        json.dumps({"name": "reviewer", "hooks": {"stop": [{"command": "echo mine"}]}})
    )
    assert hook_install.install(HOOK_SPECS["kiro"], d.paths).state == "installed"
    d, s, row = await _play(
        env,
        "kiro",
        f"{sys.executable} {STANDINS / 'hook_agent.py'} kiro",
        monkeypatch,
        until="event:stop",
    )
    row = await _wait(lambda: (r := _row(d, s.id))["last_text"] == "Done again." and r)
    assert row["list_status"] == "done"
    assert _names(d, s.id) == [
        "SessionStart",
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "Stop",
        "userPromptSubmit",
        "stop",
    ]


@pytest.mark.parametrize(("end", "status"), [("ok", "done"), ("error", "failed")])
async def test_jcode_hooks_run_from_its_hooks_table(env, monkeypatch, end, status):
    d = env[0]
    monkeypatch.delenv("JCODE_HOME", raising=False)
    config = d.paths.agent_home / ".jcode" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('model = "jm-1"\n\n[hooks]\npre_tool = ["my-gate --check"]  # mine\n')
    res = hook_install.install(HOOK_SPECS["jcode"], d.paths)
    assert res.state == "installed", res
    d, s, row = await _play(
        env,
        "jcode",
        f"{sys.executable} {STANDINS / 'hook_agent.py'} jcode",
        monkeypatch,
        until=status,
        extra_env={"JCODE_END": end},
    )
    events = dict(_events(d, s.id))
    assert events["pre_tool"]["tool_name"] == "bash" and events["pre_tool"]["session_id"] == "jc-1"
    assert row["provider_session_id"] == "jc-1"
    assert row["last_text"] == ("Bumped." if end == "ok" else "provider overloaded")
