"""Status hooks for orca's other six targets and its two plugin families (contracts v2.14,
docs/10-p5.html section 4): the event rules, the installers, and the per-run plugin folders.
The end-to-end path through stand-in agents is in test_r2_standins.py."""

from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

from pepo.agents import hook_install, hook_install_r2, plugin_inject
from pepo.agents.hook_events import canonical
from pepo.agents.hook_install_r2 import PLUGIN_MARKER, asset_text
from pepo.agents.hook_specs import HOOK_SPECS, is_managed_command, managed_command, reports_state
from pepo.cli.hook import parse_event
from pepo.contracts.status import claude_hook_state
from pepo.contracts.testing import FakeDaemon

AGY = "11111111-2222-3333-4444-555555555555"


def play(source: str, steps: list[tuple[str, dict]]) -> list[str | None]:
    """The row's state after each event (None: the event said nothing), with one memory for the
    whole run, as AgentManager keeps one per session."""
    memory: dict = {}
    state: str | None = None
    out: list[str | None] = []
    for name, payload in steps:
        said = canonical(source, {"hook_event_name": name, **payload}, state, memory)
        if said is None:
            out.append(None)
            continue
        got = claude_hook_state(str(said["hook_event_name"]), said)
        if got is None:
            out.append(None)
            continue
        state = got.value
        out.append(f"{said['hook_event_name']}:{state}")
    return out


def test_amp_threads_and_late_tool_posts():
    t = {"threadId": "T-1"}
    assert play(
        "amp",
        [
            ("session.start", t),
            ("agent.start", {**t, "message": "go"}),
            ("tool.call", {**t, "tool": "Bash", "input": {"cmd": "ls"}}),
            ("tool.result", {**t, "tool": "Bash", "status": "error", "error": "boom"}),
            ("agent.end", {**t, "message": "done", "status": "done"}),
            ("tool.result", {**t, "tool": "Bash"}),  # after the thread ended: dropped
            ("agent.start", {**t, "message": "again"}),
            ("agent.end", {**t, "status": "cancelled"}),
        ],
    ) == [
        None,
        "UserPromptSubmit:working",
        "PreToolUse:working",
        "PostToolUseFailure:working",
        "Stop:done",
        None,
        "UserPromptSubmit:working",
        "Interrupt:done",
    ]
    said = canonical("amp", {"hook_event_name": "agent.start", "message": "go", **t}, None, {})
    assert said["prompt"] == "go"


def test_jcode_reads_snake_case_and_a_json_string_of_arguments():
    assert play(
        "jcode",
        [
            ("session_start", {}),
            ("turn_start", {"prompt": "go"}),
            ("pre_tool", {"tool_name": "bash", "tool_input": '{"command": "ls"}'}),
            ("pre_tool", {"tool_name": "request_permission", "tool_input": '{"intent": "push"}'}),
            ("post_tool", {"tool_name": "request_permission"}),
            ("turn_end", {"status": "error", "error": "overloaded"}),
            ("session_end", {}),  # keeps the failed verdict: says nothing
        ],
    ) == [
        None,
        "UserPromptSubmit:working",
        "PreToolUse:working",
        "PermissionRequest:waiting",
        "PostToolUse:working",
        "StopFailure:done",
        None,
    ]
    said = canonical(
        "jcode",
        {"hook_event_name": "pre_tool", "tool_name": "bash", "tool_input": '{"c": 1}'},
        None,
    )
    assert said["tool_input"] == {"c": 1}


def test_kiro_v2_and_v3_names():
    assert play(
        "kiro",
        [
            ("SessionStart", {}),  # V3 fires it just before the first prompt: says nothing
            ("UserPromptSubmit", {"prompt": "go"}),
            ("PreToolUse", {"tool_name": "fs_write"}),
            ("Stop", {"assistant_response": "ok"}),
            ("agentSpawn", {}),
            ("userPromptSubmit", {"prompt": "go"}),
            ("postToolUse", {}),
            ("stop", {}),
        ],
    ) == [
        None,
        "UserPromptSubmit:working",
        "PreToolUse:working",
        "Stop:done",
        "SessionStart:done",
        "UserPromptSubmit:working",
        "PostToolUse:working",
        "Stop:done",
    ]
    said = canonical("kiro", {"hook_event_name": "Stop", "assistant_response": "ok"}, "working", {})
    assert said["last_assistant_message"] == "ok"


def test_hermes_children_smart_approvals_and_tools_after_the_turn():
    s = {"session_id": "lead"}
    assert play(
        "hermes",
        [
            ("on_session_start", {**s, "platform": "cli"}),
            ("pre_llm_call", {**s, "user_message": "go"}),
            ("pre_approval_request", {"command": "rm x", "surface": "smart"}),
            ("pre_approval_request", {"command": "rm x", "surface": "cli"}),
            ("post_approval_response", {"command": "rm x", "choice": "once"}),
            ("pre_llm_call", {"session_id": "kid", "platform": "subagent"}),
            ("post_llm_call", {"session_id": "kid"}),  # no platform: known by its session id
            ("post_llm_call", {**s, "assistant_response": "done"}),
            ("pre_tool_call", {**s, "tool_name": "memory"}),
            ("on_session_reset", s),
        ],
    ) == [
        "SessionStart:done",
        "UserPromptSubmit:working",
        None,
        "PermissionRequest:waiting",
        "PostToolUse:working",
        None,
        None,
        "Stop:done",
        None,
        "SessionStart:done",
    ]


def test_dsh_children_report_on_the_leads_terminal():
    assert play(
        "dsh",
        [
            ("SessionStart", {"session_id": "lead"}),
            ("UserPromptSubmit", {"session_id": "lead", "prompt": "go"}),
            ("UserPromptSubmit", {"session_id": "kid"}),  # announced inside the lead's turn
            ("SubagentStart", {"session_id": "lead", "agent_id": "kid2"}),
            ("PreToolUse", {"session_id": "kid2", "tool_name": "bash"}),
            ("Stop", {"session_id": "kid"}),
            ("PreToolUse", {"session_id": "lead", "tool_name": "ask_user_question"}),
            ("PostToolUse", {"session_id": "lead"}),
            ("SubagentStop", {"session_id": "lead", "agent_id": "kid2"}),
            ("Stop", {"session_id": "lead"}),
        ],
    ) == [
        "SessionStart:done",
        "UserPromptSubmit:working",
        None,
        None,
        None,
        None,
        "PreToolUse:waiting",
        "PostToolUse:working",
        None,
        "Stop:done",
    ]


def test_antigravity_busy_stops_children_swarm_wait_and_verdicts():
    c = {"conversationId": AGY, "transcriptPath": "/t/a.jsonl"}
    tool = {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}
    assert (
        play(
            "antigravity",
            [
                ("PreInvocation", {**c, "lastUserInput": "go"}),
                ("PreToolUse", {**c, **tool}),
                ("PostToolUse", {**c, **tool}),
                ("PreToolUse", {**c, "toolCall": {"name": "ask_question", "args": {}}}),
                ("PostInvocation", c),
                ("PreInvocation", {"conversationId": "kid", "parentConversationId": AGY}),
                ("Stop", {"conversationId": "kid", "parentConversationId": AGY, "fullyIdle": True}),
                ("Stop", {**c, "fullyIdle": False}),  # between tools
                ("PreToolUse", {**c, "toolCall": {"name": "swarm_wait", "args": {}}}),
                ("Stop", {**c, "fullyIdle": True}),  # parked for the swarm
                ("PreInvocation", {**c, "lastUserInput": "more"}),
                ("Stop", {**c, "fullyIdle": True, "last_assistant_message": "ok"}),
                ("PostToolUse", {**c, **tool}),  # bookkeeping after the end: dropped
                ("PreInvocation", {**c, "lastUserInput": "again"}),
                ("Stop", {**c, "terminationReason": "ERROR", "error": "quota"}),
                ("PreInvocation", c),
                ("Stop", {**c, "terminationReason": "USER_CANCELED"}),
                ("TuiConversationChanged", {"conversation_id": AGY, "agent_state": "idle"}),
                (
                    "TuiConversationChanged",
                    {"conversation_id": "2" + AGY[1:], "agent_state": "idle"},
                ),
            ],
        )
        == [
            "UserPromptSubmit:working",
            "PreToolUse:working",
            "PostToolUse:working",
            "PreToolUse:waiting",
            "PostToolUse:working",
            None,
            None,
            "PostToolUse:working",
            "PreToolUse:working",
            "PostToolUse:working",
            "UserPromptSubmit:working",
            "Stop:done",
            None,
            "UserPromptSubmit:working",
            "StopFailure:done",
            "UserPromptSubmit:working",
            "Interrupt:done",
            None,
            "SessionStart:done",
        ]
    )


def test_the_opencode_family():
    steps = [
        ("SessionStart", {"sessionID": "s1"}),
        ("MessagePart", {"role": "user", "text": "go"}),
        ("SessionBusy", {}),
        ("PermissionRequest", {"permission": "bash", "metadata": {"command": "rm x"}}),
        ("SessionBusy", {}),
        ("AskUserQuestion", {"questions": [{"question": "Which?"}]}),
        ("MessagePart", {"role": "assistant", "text": "done"}),
        ("SessionIdle", {}),
    ]
    want = [
        "SessionStart:done",
        "UserPromptSubmit:working",
        "PostToolUse:working",
        "PermissionRequest:waiting",
        "PostToolUse:working",
        "PreToolUse:waiting",
        "PostToolUse:working",
        "Stop:done",
    ]
    assert play("opencode", steps) == want and play("opencode2", steps) == want
    assert play("mimo-code", steps) == [None, *want[1:]]
    assert play(
        "opencode",
        [("SessionIdle", {"root_state": "done", "root_turn_error_name": "MessageAbortedError"})],
    ) == ["Interrupt:done"]
    assert play(
        "opencode",
        [("SessionIdle", {"root_state": "done", "root_turn_error_name": "ProviderAuthError"})],
    ) == ["StopFailure:done"]
    said = canonical(
        "opencode",
        {"hook_event_name": "PermissionRequest", "permission": "edit", "patterns": ["a", "b"]},
        "working",
        {},
    )
    assert said["tool_name"] == "edit" and said["tool_input"] == {"command": "a, b"}


def test_the_pi_family():
    turn = [
        ("session_start", {}),
        ("before_agent_start", {"prompt": "go"}),
        ("agent_start", {}),
        ("tool_execution_start", {"tool_name": "bash", "tool_input": {"command": "ls"}}),
        ("tool_execution_end", {"tool_name": "bash"}),
        ("message_end", {"role": "assistant", "text": "done"}),
        ("model_select", {"model": "x/y"}),
        ("agent_end", {}),
    ]
    want = [
        None,
        "UserPromptSubmit:working",
        "PostToolUse:working",
        "PreToolUse:working",
        "PostToolUse:working",
        "PostToolUse:working",
        None,
        "Stop:done",
    ]
    for agent in ("pi", "omp", "prime-agent"):
        assert play(agent, turn) == want, agent
    assert play("pi", [("tool_call", {"tool_name": "ask_user_question"})]) == ["PreToolUse:waiting"]
    assert play("prime-agent", [("tool_call", {"tool_name": "ask_user_question"})]) == [
        "PreToolUse:working"
    ]
    assert play("pi", [("ui_prompt_start", {}), ("ui_prompt_end", {"is_idle": True})]) == [
        "Notification:waiting",
        "Stop:done",
    ]
    assert play("pi", [("agent_end", {"interrupted": True})]) == ["Interrupt:done"]
    assert play("pi", [("agent_end", {"session_boundary": True})]) == ["SessionStart:done"]
    # OMP: while an approval is open only its answer or a new turn moves the row
    assert play(
        "omp",
        [
            ("before_agent_start", {"prompt": "go"}),
            ("tool_approval_requested", {"tool_name": "bash", "reason": "rm -rf x"}),
            ("tool_execution_start", {"tool_name": "bash"}),
            ("tool_approval_resolved", {"is_idle": False}),
            ("tool_call", {"tool_name": "ask"}),
            ("plan_review_requested", {"review_id": "r1", "plan": "1. do"}),
            ("agent_end", {}),
            ("plan_review_resolved", {"is_idle": True}),
        ],
    ) == [
        "UserPromptSubmit:working",
        "PermissionRequest:waiting",
        None,
        "PostToolUse:working",
        "PreToolUse:waiting",
        "PermissionRequest:waiting",
        None,
        "Stop:done",
    ]
    said = canonical(
        "pi", {"hook_event_name": "agent_end", "session_file": "/s/1.jsonl"}, "working", {}
    )
    assert said["transcript_path"] == "/s/1.jsonl"


def test_the_event_on_the_command_line_wins_for_agents_that_name_it_there(monkeypatch):
    raw = json.dumps({"type": "tool", "event": "other", "tool_name": "bash"}).encode()
    assert parse_event("jcode", raw, "pre_tool")["hook_event_name"] == "pre_tool"
    assert parse_event("gemini", raw, "BeforeTool")["hook_event_name"] == "other"
    monkeypatch.setenv("PEPO_HOOK_SESSION_ID", "jc-9")
    monkeypatch.setenv("PEPO_HOOK_CWD", "/w")
    got = parse_event("jcode", b"{}", "turn_start")
    assert (got["session_id"], got["cwd"]) == ("jc-9", "/w")
    assert "session_id" not in parse_event("claude", b'{"hook_event_name": "Stop"}')


# ---------------------------------------------------------------------------- installers


@pytest.fixture
def paths(tmp_path, monkeypatch):
    for var in ("HERMES_HOME", "DSH_HOME", "JCODE_HOME", "KIRO_HOME"):
        monkeypatch.delenv(var, raising=False)
    d = FakeDaemon.open(tmp_path)
    yield d.paths
    d.store.conn.close()


def test_antigravity_bundle_and_title_slot(paths):
    spec = HOOK_SPECS["antigravity"]
    path = paths.agent_home / ".gemini" / "config" / "hooks.json"
    mine = {"type": "command", "command": "/usr/local/bin/mine"}
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"my-bundle": {"Stop": [mine]}, "pepo-status": {"Stop": [mine], "Mine": [mine]}})
    )
    settings = paths.agent_home / ".gemini" / "antigravity-cli" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"theme": "dark"}))
    assert hook_install.status(spec, paths).state == "not_installed"
    res = hook_install.install(spec, paths)
    assert (res.state, res.config_path) == ("installed", str(path))
    config = json.loads(path.read_text())
    bundle = config["pepo-status"]
    assert config["my-bundle"] == {"Stop": [mine]} and bundle["Mine"] == [mine]
    assert bundle["Stop"][0] == mine and bundle["Stop"][1]["type"] == "command"
    assert bundle["PreToolUse"][0]["matcher"] == "*"
    command = bundle["PreToolUse"][0]["hooks"][0]["command"]
    assert command.startswith("/bin/sh -c ") and is_managed_command(command)
    # what agy reads as the hook's answer, outside a pepo terminal too
    for event, want in (
        ("Stop", '{"decision":""}\n'),
        ("PreToolUse", ""),
        ("PreInvocation", "{}\n"),
    ):
        out = subprocess.run(
            ["/bin/sh", "-c", hook_install_r2.agy_command(event)],
            input=b"{}",
            capture_output=True,
            env={"PATH": "/usr/bin:/bin"},
        )
        assert (out.returncode, out.stdout.decode()) == (0, want), event
    slot = json.loads(settings.read_text())
    assert slot["theme"] == "dark" and is_managed_command(slot["title"]["command"])
    assert (paths.home / "agent-hooks" / "antigravity-tui-state.sh").stat().st_mode & 0o100
    hook_install.install(spec, paths)  # again: no second copy
    assert len(json.loads(path.read_text())["pepo-status"]["Stop"]) == 2
    # a title of the person's: pepo takes the status line, stacked on agy's own
    hook_install.remove(spec, paths)
    settings.write_text(json.dumps({"title": {"type": "command", "command": "mine"}}))
    hook_install.install(spec, paths)
    slot = json.loads(settings.read_text())
    assert slot["title"]["command"] == "mine" and slot["statusLine"]["stack_with_default"] is True
    assert hook_install.remove(spec, paths).state == "not_installed"
    left = json.loads(path.read_text())
    assert left == {"my-bundle": {"Stop": [mine]}, "pepo-status": {"Stop": [mine], "Mine": [mine]}}
    assert json.loads(settings.read_text()) == {"title": {"type": "command", "command": "mine"}}
    path.write_text("{not json")
    assert hook_install.install(spec, paths).state == "error"
    assert path.read_text() == "{not json"


@pytest.mark.parametrize("agent", ["amp", "prime-agent"])
def test_a_plugin_file_is_never_written_over_the_persons(paths, agent):
    spec = HOOK_SPECS[agent]
    path = hook_install.config_path(spec, paths)
    assert hook_install.install(spec, paths).state == "installed"
    assert path.read_text() == asset_text(spec.plugin) and PLUGIN_MARKER in path.read_text()
    path.write_text(path.read_text() + "// older\n")
    assert hook_install.status(spec, paths).state == "partial"
    assert hook_install.reconcile(paths, [agent])[0].state == "installed"
    assert hook_install.remove(spec, paths).state == "not_installed" and not path.exists()
    path.write_text("// my own plugin with the same name\n")
    res = hook_install.install(spec, paths)
    assert res.state == "partial" and "not pepo's" in res.detail
    assert path.read_text() == "// my own plugin with the same name\n"
    hook_install.remove(spec, paths)
    assert path.exists()


def test_the_amp_plugin_is_orcas_with_pepos_transport():
    text = asset_text("amp/pepo-agent-status.ts")
    for handler in ("session.start", "agent.start", "tool.call", "tool.result", "agent.end"):
        assert f"amp.on('{handler}'" in text
    assert "pepoHookFetch(`http://127.0.0.1:${coords.port}/hook/amp`" in text
    assert "stablyai/orca @ 19f0a42" in text and "ORCA_" not in text


def test_hermes_plugin_folder_and_config(paths):
    spec = HOOK_SPECS["hermes"]
    config = paths.agent_home / ".hermes" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("# my hermes\nmodel:\n  default: m1  # keep\n")
    assert hook_install.status(spec, paths).state == "not_installed"
    res = hook_install.install(spec, paths)
    assert (res.state, res.config_path) == ("installed", str(config))
    text = config.read_text()
    assert text.startswith("# my hermes\nmodel:\n  default: m1  # keep\n")
    loaded = yaml.safe_load(text)
    assert loaded["plugins"]["enabled"] == ["pepo-status"]
    folder = config.parent / "plugins" / "pepo-status"
    assert yaml.safe_load((folder / "plugin.yaml").read_text())["name"] == "pepo-status"
    compile((folder / "__init__.py").read_text(), "plugin", "exec")
    assert hook_install.install(spec, paths).state == "installed" and config.read_text() == text
    (folder / "__init__.py").write_text(
        "# Managed by pepo. Do not edit; changes may be overwritten.\n"
    )
    assert hook_install.status(spec, paths).state == "partial"
    assert hook_install.reconcile(paths, ["hermes"])[0].state == "installed"
    assert hook_install.remove(spec, paths).state == "not_installed"
    assert config.read_text() == "# my hermes\nmodel:\n  default: m1  # keep\n"
    assert not folder.exists()


def test_hermes_plugins_section_of_the_person_is_edited_in_place(paths):
    """orca edits plugins.enabled where it is (hermes-config-source-edits.ts); so does pepo, one
    line, and takes that line out again."""
    spec = HOOK_SPECS["hermes"]
    config = paths.agent_home / ".hermes" / "config.yaml"
    config.parent.mkdir(parents=True)
    theirs = (
        "# mine\nplugins:\n  enabled:\n    - mine  # theirs\n  disabled: []\n"
        "terminal:\n  backend: local\n"
    )
    config.write_text(theirs)
    config.chmod(0o640)
    assert hook_install.install(spec, paths).state == "installed"
    text = config.read_text()
    assert text == theirs.replace(
        "    - mine  # theirs\n", "    - mine  # theirs\n    - pepo-status\n"
    )
    assert config.stat().st_mode & 0o777 == 0o640
    assert (config.parent / "config.yaml.bak").read_text() == theirs  # the version before pepo
    assert hook_install.install(spec, paths).state == "installed" and config.read_text() == text
    assert (config.parent / "config.yaml.bak").read_text() == theirs  # not pushed out by a rerun
    assert hook_install.remove(spec, paths).state == "not_installed"
    assert config.read_text() == theirs
    assert not (config.parent / "plugins" / "pepo-status").exists()
    # the shapes a Hermes config has: each gets the name, reads back, and gives it up again
    for shape in (
        "plugins:\n  enabled: [mine, other]\n",
        "plugins:\n  enabled: []\nfoo: 1\n",
        "plugins:\n  enabled: [\n    mine,\n    other\n  ]\n",
        "plugins:\n  disabled:\n    - x\nfoo: 1\n",
        "plugins:\n  # enabled:\n  #   - a\nfoo: 1\n",
        "plugins:   # none yet\n",
        "a: 1\r\nplugins:\r\n  enabled:\r\n    - mine\r\nterminal: {}\r\n",
        "plugins:\n    enabled:\n        - 'mine'\nz: 1\n",
    ):
        edited = hook_install_r2.hermes_edit(shape, True)
        before, after = yaml.safe_load(shape), yaml.safe_load(edited)
        was = ((before.get("plugins") or {}).get("enabled")) or []
        assert after["plugins"]["enabled"] == [*was, "pepo-status"], shape
        assert hook_install_r2.hermes_edit(edited, True) == edited
        assert hook_install_r2.hermes_edit(edited, False) == shape, shape
    # the person named it themselves: nothing to add but pepo's block of variables
    by_hand = "plugins:\n  enabled:\n    - mine\n    - pepo-status\n"
    config.write_text(by_hand)
    assert hook_install.install(spec, paths).state == "installed"
    text = config.read_text()
    assert text.startswith(by_hand + "# >>> pepo-status (managed by pepo; do not edit) >>>\n")
    loaded = yaml.safe_load(text)
    assert loaded["plugins"]["enabled"] == ["mine", "pepo-status"]
    assert "PEPO_AGENT_SESSION_ID" in loaded["terminal"]["client_env_passthrough"]
    assert hook_install.remove(spec, paths).state == "not_installed"
    assert config.read_text() == "plugins:\n  enabled:\n    - mine\n"


def test_hermes_config_pepo_cannot_edit_is_left_alone(paths):
    spec = HOOK_SPECS["hermes"]
    config = paths.agent_home / ".hermes" / "config.yaml"
    config.parent.mkdir(parents=True)
    for theirs in (
        "plugins: {enabled: [a]}\n",  # a flow mapping
        "plugins: ~\n",
        "plugins:\n  enabled: &names\n    - a\nother: *names\n",  # the list is shared
        "plugins:\n  enabled: 3\n",
        "plugins:\n  enabled:\n    - a\n  disabled:\n    - pepo-status\n",  # switched off
    ):
        config.write_text(theirs)
        res = hook_install.install(spec, paths)
        assert res.state == "error" and "by hand" in res.detail, theirs
        assert config.read_text() == theirs
        assert not (config.parent / "plugins" / "pepo-status").exists()
        assert not (config.parent / "config.yaml.bak").exists()
    # a terminal section of the person's is not touched: the plugin still goes in
    config.write_text("terminal:\n  backend: local\n")
    assert hook_install.install(spec, paths).state == "installed"
    loaded = yaml.safe_load(config.read_text())
    assert loaded["terminal"] == {"backend": "local"}
    assert loaded["plugins"]["enabled"] == ["pepo-status"]
    # a passthrough list gets pepo's variables only when it is a list pepo can read
    wanted = hook_install_r2.hermes_wanted({"terminal": {"client_env_passthrough": ["X"]}}, True)
    assert wanted["terminal"]["client_env_passthrough"][:2] == ["X", "PEPO_TERMINAL_ID"]
    back = hook_install_r2.hermes_wanted(wanted, False)
    assert back["terminal"]["client_env_passthrough"] == ["X"]
    assert back["plugins"]["enabled"] == []
    config.write_text("plugins: [broken\n")
    assert hook_install.status(spec, paths).state == "error"


def test_dsh_patch_block_and_hooks_file(paths):
    spec = HOOK_SPECS["dsh"]
    patch = paths.agent_home / ".dsh" / "cordis.patch.yml"
    patch.parent.mkdir(parents=True)
    patch.write_text("# mine\n- insert:\n    - id: my-row\n      name: 'x'\n")
    res = hook_install.install(spec, paths)
    assert res.state == "installed" and "dsh-hooks-claude-code" in res.detail
    rows = yaml.safe_load(patch.read_text())
    assert [r["insert"][0]["id"] for r in rows] == ["my-row", "pepo-agent-hooks"]
    hooks_file = Path(rows[1]["insert"][0]["config"]["configPath"])
    assert hooks_file == paths.home / "agent-hooks" / "dsh-hooks.json"
    hooks = json.loads(hooks_file.read_text())["hooks"]
    assert list(hooks) == list(spec.events)
    assert hooks["Stop"][0]["hooks"][0]["command"] == managed_command("dsh", "Stop")
    before = patch.read_text()
    hook_install.install(spec, paths)
    assert patch.read_text() == before
    hooks_file.write_text("{}")
    assert hook_install.status(spec, paths).state == "partial"
    assert hook_install.remove(spec, paths).state == "not_installed"
    assert patch.read_text() == "# mine\n- insert:\n    - id: my-row\n      name: 'x'\n"
    assert not hooks_file.exists()
    # an empty flow list can take the block; one with entries cannot
    patch.write_text("[]  # nothing yet\n")
    assert hook_install.install(spec, paths).state == "installed"
    assert yaml.safe_load(patch.read_text())[0]["insert"][0]["id"] == "pepo-agent-hooks"
    patch.write_text("[{insert: []}]\n")
    res = hook_install.install(spec, paths)
    assert res.state == "error" and patch.read_text() == "[{insert: []}]\n"


def test_dsh_profiles_that_cannot_load_the_hooks_package_are_named(paths):
    """orca dsh-hook-packages.ts: DSH imports the executor from each profile's node_modules, so
    the row alone is not "installed" when a profile lacks the package or holds another line."""
    from pepo.agents import dsh_packages as dp

    spec = HOOK_SPECS["dsh"]
    home = paths.agent_home / ".dsh"
    home.mkdir(parents=True)
    assert hook_install.install(spec, paths).state == "installed"  # no profile yet: nothing to say

    def package(profile: str, name: str, manifest: dict) -> None:
        folder = home / "profiles" / profile / "node_modules" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "package.json").write_text(json.dumps(manifest))

    def profile(name: str, deps: dict | None = None) -> None:
        folder = home / "profiles" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "package.json").write_text(json.dumps({"dependencies": deps or {}}))

    profile("good")
    package("good", "@deepseek-ai/dsh-agent", {"version": "2.4.1"})
    for pkg in dp.HOOK_PACKAGES:
        package("good", pkg, {"version": "2.4.0", "engines": {"dsh": "^2.4.0"}})
    (home / "profiles" / "not-a-profile").mkdir()  # no package.json: skipped
    assert dp.describe_missing(home) is None
    assert hook_install.status(spec, paths).state == "installed"
    profile("bare", {"@deepseek-ai/dsh-llm": "^3.0.0-beta.2"})
    package("bare", dp.EXECUTOR, {"version": "2.4.0", "peerDependencies": {
        "@deepseek-ai/dsh-agent": ">=2.0.0 <3.0.0"}})  # fmt: skip
    res = hook_install.status(spec, paths)
    assert res.state == "partial"
    assert "profiles/bare (incompatible @deepseek-ai/dsh-hooks-claude-code@2.4.0" in res.detail
    assert "requires @deepseek-ai/dsh-agent >=2.0.0 <3.0.0, profile runs 3.0.0-beta.2" in res.detail
    assert (
        "missing @deepseek-ai/dsh-hook-protocol" in res.detail and "profiles/good" not in res.detail
    )
    assert "pnpm add @deepseek-ai/dsh-hooks-claude-code@3.0.0-beta.2" in res.detail
    # DSH's loader rules: npm ranges with prereleases included; unreadable counts as compatible
    ok = dp.satisfies
    assert ok("2.4.1", "^2.4.0") and not ok("3.0.0", "^2.4.0") and ok("0.3.9", "^0.3.1")
    assert not ok("0.4.0", "^0.3.1") and ok("1.2.9", "~1.2.3") and not ok("1.3.0", "~1.2.3")
    assert ok("1.5.0", "1.x") and ok("1.5.0", "1") and not ok("2.0.0", "1.x")
    assert ok("2.0.0-rc.1", ">=2.0.0-beta.3") and not ok("2.0.0-alpha.1", ">=2.0.0-beta.3")
    assert (
        ok("3.1.0", "^2.0.0 || ^3.0.0")
        and ok("1.5.0", "1.2.0 - 1.9")
        and not ok("2.0.0", "1.2 - 1.9")
    )
    assert (
        ok("9.9.9", "*")
        and ok("9.9.9", "workspace:*")
        and ok("9.9.9", "github:x/y")
        and ok("?", "^1")
    )
    assert not ok("3.0.0-beta.2", "^3.0.0") and ok("3.0.0-beta.2", "^3.0.0-beta.1")


def test_jcode_hooks_table(paths):
    spec = HOOK_SPECS["jcode"]
    config = paths.agent_home / ".jcode" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        'model = "m"\n\n[hooks]\n# my gates\npre_tool = ["gate --a", "gate --b"]  # two\n'
        'turn_end = "notify-me"\npre_tool_timeout_ms = 500\n\n[ui]\ntheme = "dark"\n'
    )
    res = hook_install.install(spec, paths)
    assert res.state == "partial" and "User-owned hooks kept for events: turn_end" in res.detail
    command = hook_install_r2.jcode_command(paths)
    table = tomllib.loads(config.read_text())
    assert table["hooks"]["pre_tool"] == ["gate --a", "gate --b", command]
    assert table["hooks"]["turn_end"] == "notify-me" and table["hooks"]["turn_start"] == command
    assert table["hooks"]["pre_tool_timeout_ms"] == 500 and table["ui"] == {"theme": "dark"}
    assert "# my gates" in config.read_text() and "# two" in config.read_text()
    script = paths.home / "agent-hooks" / "jcode-hook.sh"
    assert script.stat().st_mode & 0o100 and "JCODE_HOOK_PAYLOAD" in script.read_text()
    once = config.read_text()
    hook_install.install(spec, paths)
    assert config.read_text() == once
    hook_install.remove(spec, paths)
    left = tomllib.loads(config.read_text())
    assert left["hooks"] == {
        "pre_tool": ["gate --a", "gate --b"],
        "turn_end": "notify-me",
        "pre_tool_timeout_ms": 500,
    }
    assert not script.exists()
    # no config at all: a [hooks] table of pepo's own, and all six events
    config.unlink()
    assert hook_install.install(spec, paths).state == "installed"
    assert set(tomllib.loads(config.read_text())["hooks"]) == set(spec.events)
    config.write_text("hooks = [broken\n")
    assert hook_install.install(spec, paths).state == "error"
    assert config.read_text() == "hooks = [broken\n"
    # outside a pepo terminal the script only drains what jcode writes to it
    hook_install.install(HOOK_SPECS["jcode"], paths) if False else None
    config.unlink()
    hook_install.install(spec, paths)
    out = subprocess.run(
        [str(script)],
        input=b"x" * 200_000,
        capture_output=True,
        env={"PATH": "/usr/bin:/bin", "JCODE_HOOK_EVENT": "pre_tool", "JCODE_HOOK_PAYLOAD": "{}"},
    )
    assert out.returncode == 0 and out.stdout == b""


def test_jcode_array_over_several_lines_is_edited_in_place(paths):
    """orca's hook-command-array.ts: pepo's command becomes one more line of the person's array,
    with their indent, comments and comma style; removing it gives the file back byte for byte."""
    spec = HOOK_SPECS["jcode"]
    config = paths.agent_home / ".jcode" / "config.toml"
    config.parent.mkdir(parents=True)
    command = hook_install_r2.jcode_command(paths)
    for original in (
        # no trailing comma, a comment inside the array
        '[hooks]\npre_tool = [\n    "gate --a",  # first\n    "gate --b"\n]\nturn_end = [\n]\n',
        # trailing comma and tabs
        '[hooks]\npre_tool = [\n\t"gate --a",\n\t\'gate --b\',\n]\n\n[ui]\ntheme = "dark"\n',
    ):
        config.write_text(original)
        assert hook_install.install(spec, paths).state == "installed"
        text = config.read_text()
        table = tomllib.loads(text)
        assert table["hooks"]["pre_tool"] == ["gate --a", "gate --b", command]
        assert all(table["hooks"][event] in (command, [command]) or event == "pre_tool"
                   for event in spec.events)  # fmt: skip
        # the person's lines are where they were; pepo's is a line of its own before `]`
        person = [x for x in original.split("\n") if "gate" in x]
        kept = [x.rstrip(",") for x in text.split("\n") if "gate" in x]
        assert kept == [x.rstrip(",") for x in person]
        (mine,) = [x for x in text.split("\n") if "jcode-hook" in x and "=" not in x]
        indent = person[-1][: len(person[-1]) - len(person[-1].lstrip())]
        assert mine.startswith(indent + '"') and mine.endswith(",") == person[-1].endswith(",")
        once = text
        hook_install.install(spec, paths)
        assert config.read_text() == once
        hook_install.remove(spec, paths)
        left = tomllib.loads(config.read_text())
        assert left["hooks"]["pre_tool"] == ["gate --a", "gate --b"]
        assert "agent-hooks" not in config.read_text()
        assert left.get("ui", {}) == tomllib.loads(original).get("ui", {})
    # a stale pepo path inside a multi-line array is repaired, not doubled
    config.write_text(
        '[hooks]\npre_tool = [\n  "gate",\n  "/old/home/agent-hooks/jcode-hook.sh"\n]\n'
    )
    hook_install.install(spec, paths)
    assert tomllib.loads(config.read_text())["hooks"]["pre_tool"] == ["gate", command]
    # an array of something else is the person's: left alone and said so
    config.write_text("[hooks]\npre_tool = [\n  1,\n  2\n]\n")
    res = hook_install.install(spec, paths)
    assert res.state in ("partial", "error")
    assert tomllib.loads(config.read_text())["hooks"]["pre_tool"] == [1, 2]


def test_kiro_hooks_file_and_agent_files(paths):
    spec = HOOK_SPECS["kiro"]
    base = paths.agent_home / ".kiro"
    (base / "agents").mkdir(parents=True)
    mine = {"command": "echo mine"}
    v2 = base / "agents" / "reviewer.json"
    v2.write_text(json.dumps({"name": "reviewer", "hooks": {"stop": [mine]}}))
    upgraded = base / "agents" / "upgraded.json"
    upgraded.write_text(json.dumps({"name": "u", "permissions": {}, "hooks": [{"name": "x"}]}))
    odd = base / "agents" / "odd.json"
    odd.write_text(json.dumps({"hooks": "nope"}))
    (base / "agents" / "broken.json").write_text("{")
    assert hook_install.status(spec, paths).state == "not_installed"
    res = hook_install.install(spec, paths)
    assert res.state == "installed", res
    doc = json.loads((base / "hooks" / "pepo-agent-status.json").read_text())
    assert doc["version"] == "v1"
    assert [h["trigger"] for h in doc["hooks"]] == list(hook_install_r2.KIRO_TRIGGERS)
    assert doc["hooks"][2] == {
        "name": "pepo-agent-status-PreToolUse",
        "trigger": "PreToolUse",
        "matcher": "*",
        "action": {"type": "command", "command": managed_command("kiro", "PreToolUse")},
        "timeout": 10,
    }
    hooks = json.loads(v2.read_text())["hooks"]
    assert hooks["stop"] == [
        mine,
        {"command": managed_command("kiro", "stop"), "timeout_ms": 10000},
    ]
    assert hooks["preToolUse"][0]["matcher"] == "*"
    listed = json.loads(upgraded.read_text())["hooks"]
    assert listed[0] == {"name": "x"} and [h.get("trigger") for h in listed[1:]] == list(
        spec.events
    )
    assert json.loads(odd.read_text()) == {"hooks": "nope"}
    hook_install.install(spec, paths)
    assert json.loads(v2.read_text())["hooks"] == hooks
    # a new agent file since: partial, and the daemon's start repairs it
    fresh = base / "agents" / "fresh.json"
    fresh.write_text(json.dumps({"name": "fresh"}))
    partial = hook_install.status(spec, paths)
    assert partial.state == "partial" and "fresh.json" in partial.detail
    assert hook_install.reconcile(paths, ["kiro"])[0].state == "installed"
    assert hook_install.remove(spec, paths).state == "not_installed"
    assert json.loads(v2.read_text()) == {"name": "reviewer", "hooks": {"stop": [mine]}}
    assert json.loads(upgraded.read_text())["hooks"] == [{"name": "x"}]
    assert json.loads(fresh.read_text()) == {"name": "fresh"}
    assert not (base / "hooks" / "pepo-agent-status.json").exists()
    # a hooks file of that name with someone else's entries is not replaced
    (base / "hooks" / "pepo-agent-status.json").write_text(
        json.dumps({"version": "v1", "hooks": [{"name": "theirs"}]})
    )
    assert hook_install.install(spec, paths).state == "error"


# ---------------------------------------------------------------------------- per-run plugins


def test_per_run_plugins_touch_nothing_of_the_agents(paths, monkeypatch):
    monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("MIMOCODE_CONFIG_DIR", raising=False)
    env, args = plugin_inject.prepare(HOOK_SPECS["opencode"], paths, {})
    overlay = Path(env["OPENCODE_CONFIG_DIR"])
    assert overlay == paths.home / "agent-plugins" / "opencode" / "config" and args == []
    server = (overlay / "plugins" / "pepo-opencode-status.js").read_text()
    tui = (overlay / "plugins" / "pepo-opencode-status-tui" / "tui.js").read_text()
    assert server == asset_text("opencode/pepo-opencode-status.js")
    assert "tui: setupLegacyOpenCodeTui" in tui and "\nexport default process.env" not in tui
    assert json.loads((overlay / "tui.json").read_text())["plugin"] == [
        (overlay / "plugins" / "pepo-opencode-status-tui" / "tui.js").as_uri()
    ]
    # a start from inside a pepo terminal finds pepo's own folder in the variable: used as it is
    again, _ = plugin_inject.prepare(HOOK_SPECS["opencode"], paths, dict(env))
    assert again == env
    env2, _ = plugin_inject.prepare(HOOK_SPECS["opencode2"], paths, {})
    two = Path(env2["OPENCODE_CONFIG_DIR"])
    assert (two / "plugins" / "pepo-opencode2-status-tui" / "tui.js").read_text() == asset_text(
        "opencode2/pepo-opencode2-status.js"
    )
    assert not (two / "tui.json").exists()  # OpenCode 2 finds a plugins subfolder by itself
    mimo, _ = plugin_inject.prepare(HOOK_SPECS["mimo-code"], paths, {})
    assert list(mimo) == ["MIMOCODE_CONFIG_DIR"]
    assert not (Path(mimo["MIMOCODE_CONFIG_DIR"]) / "plugins" / "pepo-mimocode-status-tui").exists()
    env3, args3 = plugin_inject.prepare(HOOK_SPECS["pi"], paths, {})
    assert env3 == {} and args3[0] == "--extension"
    assert Path(args3[1]).read_text().startswith("// @pepo-managed-pi-extension\n")
    assert plugin_inject.prepare(HOOK_SPECS["codex"], paths, {}) == ({}, [])
    assert plugin_inject.prepare(HOOK_SPECS["prime-agent"], paths, {}) == ({}, [])
    assert not paths.agent_home.exists() or not any(paths.agent_home.iterdir())
    assert reports_state("opencode", paths) and reports_state("pi", paths)
    assert not reports_state("amp", paths)
    hook_install.install(HOOK_SPECS["amp"], paths)
    assert reports_state("amp", paths)


def test_a_mirrored_folder_follows_the_persons(paths, tmp_path):
    theirs = tmp_path / "theirs"
    (theirs / "plugins").mkdir(parents=True)
    (theirs / "opencode.json").write_text("{}")
    (theirs / "agents").mkdir()
    (theirs / "plugins" / "a.js").write_text("export default {}")
    (theirs / "plugins" / "pepo-opencode-status.js").write_text("// not pepo's")
    env, _ = plugin_inject.prepare(
        HOOK_SPECS["opencode"], paths, {"OPENCODE_CONFIG_DIR": str(theirs)}
    )
    overlay = Path(env["OPENCODE_CONFIG_DIR"])
    assert overlay.parent.name == "config-overlays"
    assert (overlay / "agents").is_symlink() and (overlay / "plugins" / "a.js").is_symlink()
    assert (overlay / "plugins" / "pepo-opencode-status.js").read_text() != "// not pepo's"
    (overlay / "node_modules").mkdir()  # something the agent wrote into the overlay
    (theirs / "agents").rmdir()
    (theirs / "plugins" / "a.js").unlink()
    (theirs / "plugins" / "b.js").write_text("export default {}")
    plugin_inject.prepare(HOOK_SPECS["opencode"], paths, {"OPENCODE_CONFIG_DIR": str(theirs)})
    assert not (overlay / "agents").exists() and not (overlay / "plugins" / "a.js").exists()
    assert (overlay / "plugins" / "b.js").is_symlink() and (overlay / "node_modules").is_dir()
    assert (theirs / "plugins" / "pepo-opencode-status.js").read_text() == "// not pepo's"
