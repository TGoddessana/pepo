"""Claude Code Agent Teams in pepo terminal tabs (contracts v2.14, docs/10-p5.html section 3).

The lead here is a stand-in for `claude --teammate-mode auto`: a script that does what Claude Code
does when it thinks it is in tmux. It finds `tmux` on its PATH, asks it for a pane, types a
teammate's start command into it and reads the pane list. pepo's stand-in tmux answers each
command with a terminal tab. The teammate is tools/fake-agent, started through pepo's `claude`
stand-in, so its hooks show the teammate's status.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

from pepo.agents import catalog, teams
from pepo.agents.teams import parse_tmux_args, render_format, send_keys_text, split_tmux_command
from pepo.contracts.launchenv import ENV_REMOVE, removed_names
from pepo.settings import update_settings

FAKE_AGENT = Path(__file__).resolve().parents[2] / "tools" / "fake-agent"

LEAD = """#!{python}
import os, subprocess, sys, time, json
out = {{"argv": sys.argv[1:], "env": {{k: os.environ.get(k) for k in (
    "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS", "TMUX", "TMUX_PANE", "TERM", "TERM_PROGRAM")}}}}
if os.environ.get("TMUX_PANE") != "%1":
    # a teammate: the same program, as Claude Code starts its teammates
    os.execv(sys.executable, [sys.executable, {fake!r}, *sys.argv[1:]])
def tmux(*a):
    r = subprocess.run(["tmux", *a], capture_output=True, text=True)
    return [r.returncode, r.stdout, r.stderr]
out["version"] = tmux("-V")
out["extended"] = tmux("show", "-gv", "extended-keys")
out["me"] = tmux("display-message", "-p", "#{{pane_id}} #{{session_name}}:#{{window_index}}")
out["split"] = tmux("split-window", "-t", "%1", "-h", "-P", "-F", "#{{pane_id}}")
pane = out["split"][1].strip()
out["layout"] = tmux("select-layout", "-t", "pepo:0", "main-vertical")
out["send"] = tmux("send-keys", "-t", pane, "claude --scenario quick -- hello teammate", "Enter")
deadline = time.time() + 20
while time.time() < deadline and not os.path.exists({mark!r}):
    time.sleep(0.1)
out["panes"] = tmux("list-panes", "-F", "#{{pane_id}} #{{pane_index}}")
out["capture"] = tmux("capture-pane", "-p", "-t", pane)
out["kill_lead"] = tmux("kill-pane", "-t", "%1")
out["bad"] = tmux("kill-pane", "-t", "%9")
out["nope"] = tmux("new-session")
if os.environ.get("LEAD_KILLS") == "1":
    out["kill"] = tmux("kill-pane", "-t", pane)
    out["after"] = tmux("list-panes", "-F", "#{{pane_id}}")
json.dump(out, open({result!r}, "w"))
time.sleep(60)
"""


def test_tmux_arguments_are_read_as_orca_reads_them():
    assert split_tmux_command(["-L", "x", "split-window", "-h"]) == ("split-window", ["-h"])
    assert split_tmux_command(["-V"]) == ("-V", [])
    with pytest.raises(teams.TmuxError):
        split_tmux_command(["-L", "x"])
    got = parse_tmux_args(
        ["-dPh", "-t%2", "-F", "#{pane_id}", "--", "echo", "-n"],
        ["-c", "-F", "-l", "-t"],
        ["-P", "-b", "-d", "-f", "-h", "-v"],
    )
    assert got.flags == {"-d", "-P", "-h"}
    assert got.value("-t") == "%2" and got.value("-F") == "#{pane_id}"
    assert got.positional == ["echo", "-n"]
    assert render_format("#{pane_id} #{nope}", {"pane_id": "%3"}, "x") == "%3"
    assert render_format(None, {}, "%4") == "%4"
    assert send_keys_text(["ls", "Space", "-la", "Enter"], False) == "ls -la\r"
    assert send_keys_text(["Enter"], True) == "Enter"
    assert send_keys_text(["C-c", "Escape"], False) == "\x03\x1b"


def test_the_catalog_entry_is_claude_with_teams_on():
    spec = catalog.get_spec("claude-agent-teams")
    assert spec.name == "Claude Agent Teams" and spec.command == "claude"
    assert spec.launch == ("--teammate-mode", "auto") and spec.prompt_mode == "stdin-after-start"
    assert spec.env_remove == ("TERM_PROGRAM",) and spec.teams
    argv = catalog.build_argv(
        spec, ["/x/claude", *spec.launch], prompt="hi", permission_choice="full-access"
    )
    assert argv == ["/x/claude", "--teammate-mode", "auto", "--dangerously-skip-permissions"]
    assert catalog.permission_choices("claude-agent-teams") == catalog.permission_choices("claude")
    assert catalog.resume_args("claude-agent-teams", "s1") == ["--resume", "s1"]
    assert [s.id for s in catalog.listed()][:2] == ["claude", "claude-agent-teams"]


async def _wait(cond, timeout=20.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = cond()
        if got:
            return got
        await asyncio.sleep(0.05)
    raise AssertionError("timed out")


@pytest.mark.parametrize("kills", [False, True])
async def test_a_team_runs_in_pepo_terminal_tabs(env, tmp_path, monkeypatch, kills):
    d, mgr, _att, _srv = env
    result, mark = tmp_path / "lead.json", tmp_path / "teammate-started"
    lead = tmp_path / "claude-stand-in"
    lead.write_text(
        LEAD.format(python=sys.executable, fake=str(FAKE_AGENT), mark=str(mark), result=str(result))
    )
    lead.chmod(0o755)
    update_settings(
        d.paths,
        {
            "agent_cmd_overrides": {"claude-agent-teams": str(lead)},
            "terminal_default_shell": "/bin/sh",
            "terminal_default_shell_args": [],
        },
    )
    monkeypatch.setenv("TERM_PROGRAM", "SomeTerminal")
    monkeypatch.setenv("FAKE_AGENT_STEP_MS", "20")
    if kills:
        monkeypatch.setenv("LEAD_KILLS", "1")
    s = await mgr.launch(worktree_id="wt_main", agent="claude-agent-teams", prompt=None)
    team = (await _wait(lambda: d.service("agent-teams").list()))[0]
    assert team.leader_terminal_id == s.terminal_id and team.leader_session_id == s.id

    # the teammate's tab is an agent row under the lead, and its Claude reports through hooks
    def teammate():
        return d.store.conn.execute(
            "SELECT * FROM agent_sessions WHERE parent_session_id=?", (s.id,)
        ).fetchone()

    row = await _wait(lambda: (r := teammate()) is not None and r["state"] == "done" and r)
    assert row["agent"] == "claude" and row["worktree_id"] == "wt_main"
    assert row["terminal_id"] != s.terminal_id
    mark.write_text("go")
    out = json.loads(await _wait(lambda: result.exists() and result.read_text()))

    assert out["argv"][:2] == ["--teammate-mode", "auto"] and "--settings" in out["argv"]
    assert out["env"]["CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"] == "1"
    assert out["env"]["TMUX"].startswith(teams.TMUX_DIR) and out["env"]["TMUX_PANE"] == "%1"
    assert out["env"]["TERM"] == "screen-256color"
    assert out["env"]["TERM_PROGRAM"] is None  # the catalog's env_remove reached the terminal
    assert out["version"] == [0, "tmux 3.4\n", ""]
    assert out["extended"] == [0, "on\n", ""]
    assert out["me"] == [0, "%1 pepo:0\n", ""]
    assert out["split"] == [0, "%2\n", ""]
    assert out["layout"][0] == 0 and out["send"][0] == 0
    assert out["panes"] == [0, "%1 0\n%2 1\n", ""]
    assert "hello teammate" in out["capture"][1]
    assert out["kill_lead"][0] == 1 and "refusing to kill leader pane" in out["kill_lead"][2]
    assert out["bad"][0] == 1 and "unknown pane: %9" in out["bad"][2]
    assert out["nope"][0] == 1 and "unsupported command: new-session" in out["nope"][2]
    if kills:
        assert out["kill"][0] == 0 and out["after"] == [0, "%1\n", ""]
        await _wait(lambda: teammate()["ended_at"] is not None)

    # the token is the authority, and the lead's end ends the team
    res = await d.service("agent-teams").tmux(
        team_id=team.id, token="wrong", env_pane="%1", argv=["-V"]
    )
    assert not res.ok and "stale or unauthorized agent team" in res.stderr
    assert json.loads(d.service("agent-teams").state_file.read_text())["teams"]
    await mgr.stop(s.id)
    await _wait(lambda: not d.service("agent-teams").list())


def test_remove_lists_merge_and_the_later_wins():
    from pepo.contracts.launchenv import apply_removed, blank_removed, merge_env, with_removed

    env = with_removed({"A": "1", "B": "2"}, ["B", "C"])
    assert env == {"A": "1", ENV_REMOVE: "B:C"}
    merged = merge_env(env, {"C": "set", ENV_REMOVE: "A"})
    assert merged["C"] == "set" and "A" not in merged
    assert removed_names(merged) == ("B", "A")
    assert apply_removed({"A": "x", "B": "y", "C": "z", **merged}) == {"C": "set"}
    assert blank_removed({"K": "v", ENV_REMOVE: "X"}) == {"K": "v", "X": ""}
