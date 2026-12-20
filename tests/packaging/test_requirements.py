"""`pepo doctor` names what is missing (git, an agent CLI, the optional tools) with the fix, and
`pepo --version` answers without a daemon."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from pepo.cli import _requirements as req
from pepo.cli.doctor import ERROR, INFO, OK, WARN

PEPO = [sys.executable, "-P", "-m", "pepo.cli.main"]
AGENTS = [("claude", "Claude Code", "claude"), ("codex", "Codex", "codex")]


def which_of(table: dict[str, str]):
    return lambda name: table.get(name)


def run_of(table: dict[str, str | None]):
    return lambda argv: table.get(os.path.basename(argv[0]))


def test_git_missing_old_and_fine():
    c = req.check_git(which_of({}), run_of({}), plat="linux")
    assert (c.status, c.value) == (ERROR, "not found") and "apt install git" in c.fix
    c = req.check_git(which_of({}), run_of({}), plat="darwin")
    assert c.status == ERROR and ("brew install git" in c.fix or "xcode-select" in c.fix)
    old = req.check_git(
        which_of({"git": "/usr/bin/git"}), run_of({"git": "git version 2.25.1"}), plat="linux"
    )
    assert old.status == WARN and "2.25.1" in old.value and "2.31" in old.need
    fine = req.check_git(
        which_of({"git": "/usr/bin/git"}), run_of({"git": "git version 2.43.0"}), plat="linux"
    )
    assert fine.status == OK and fine.fix == ""


def test_macos_git_stub_without_developer_tools_is_missing_and_never_run():
    """/usr/bin/git on a Mac without the developer tools opens an install dialog when run."""
    ran: list[str] = []

    def run(argv):
        ran.append(argv[0])
        return None if argv[0].endswith("xcode-select") else "git version 2.39.5 (Apple Git-154)"

    c = req.check_git(which_of({"git": "/usr/bin/git"}), run, plat="darwin")
    assert c.status == ERROR and ran == ["/usr/bin/xcode-select"]
    c = req.check_git(which_of({"git": "/opt/homebrew/bin/git"}), run, plat="darwin")
    assert c.status == OK


def test_agents_none_found_lists_how_to_install_each():
    (c,) = req.check_agents(which_of({}), run_of({}), agents=AGENTS)
    assert c.status == WARN and c.value == "none on your PATH"
    assert "Claude Code: " in c.fix and "Codex: " in c.fix and "claude.ai/install.sh" in c.fix
    assert "Claude Code, Codex" in c.need


def test_agents_found_and_the_daemon_that_does_not_see_them():
    which = which_of({"claude": "/home/me/.local/bin/claude"})
    run = run_of({"claude": "2.1.346 (Claude Code)"})
    (c,) = req.check_agents(which, run, agents=AGENTS)
    assert c.status == OK and c.value == "claude 2.1.346 (Claude Code)"
    # the daemon agrees: one line
    same = [{"id": "claude", "path": "/home/me/.local/bin/claude"}, {"id": "codex", "path": None}]
    assert len(req.check_agents(which, run, daemon_agents=same, agents=AGENTS)) == 1
    # the daemon was started before claude was installed, and the login shell lacks the folder
    stale = [{"id": "claude", "path": None}, {"id": "codex", "path": None}]
    _, drift = req.check_agents(which, run, daemon_agents=stale, agents=AGENTS)
    assert drift.status == WARN and "Claude Code" in drift.value
    assert "pepo daemon stop && pepo daemon start" in drift.fix


def test_agents_follow_the_catalog_and_the_command_overrides():
    ids = [a[0] for a in req.agent_commands()]
    assert "claude" in ids and "codex" in ids and not [i for i in ids if i.startswith("fake")]
    # 47 agents: the line names a few and points at the catalog for the rest
    (c,) = req.check_agents(which_of({}), run_of({}))
    assert c.need.count(",") <= req.NAMED_AGENTS and "`pepo agent catalog`" in c.need
    over = dict((a[0], a[2]) for a in req.agent_commands({"claude": "claude-beta"}))
    assert over["claude"] == "claude-beta"


def test_optional_tools_are_info_never_errors():
    gh = req.check_gh(which_of({}), run_of({}), plat="darwin")
    tmux = req.check_tmux(which_of({}), run_of({}), plat="linux")
    assert gh.status == INFO and "gh auth login" in gh.fix
    assert tmux.status == INFO and "apt install tmux" in tmux.fix
    assert (
        req.check_tmux(which_of({"tmux": "/usr/bin/tmux"}), run_of({"tmux": "tmux 3.4"})).status
        == OK
    )


def test_linux_desktop_tools():
    desk = {"WAYLAND_DISPLAY": "wayland-0"}
    clip, note = req.check_linux_desktop(which_of({}), desk)
    assert clip.status == INFO and "wl-clipboard" in clip.fix
    assert note.status == INFO and "libnotify" in note.fix
    clip, note = req.check_linux_desktop(
        which_of({"xclip": "/usr/bin/xclip", "notify-send": "/usr/bin/notify-send"}),
        {"DISPLAY": ":0"},
    )
    assert (clip.status, clip.value, note.status) == (OK, "xclip", OK)
    # a server or an ssh session has no clipboard tool to miss
    clip, _ = req.check_linux_desktop(which_of({}), {"SSH_TTY": "/dev/pts/0", "DISPLAY": ":0"})
    assert clip.status == OK and "OSC 52" in clip.value
    clip, _ = req.check_linux_desktop(which_of({}), {})
    assert clip.status == OK


def test_collect_adds_the_linux_rows_only_on_linux():
    names = [c.name for c in req.collect("linux", ask_daemon=False)]
    assert names[:2] == ["python", "git"] and {"clipboard", "notifications"} <= set(names)
    names = [c.name for c in req.collect("darwin", ask_daemon=False)]
    assert "clipboard" not in names and {"agent CLI", "gh", "tmux"} <= set(names)


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    env.update(TERM="xterm-256color", COLORTERM="truecolor", PEPO_SOCKET=str(tmp_path / "no.sock"))
    env.update(extra)
    return env


def test_doctor_without_git_or_agents_says_so_and_exits_1(tmp_path):
    empty = tmp_path / "bin"
    empty.mkdir()
    r = subprocess.run(
        [*PEPO, "doctor"], capture_output=True, text=True, env=_env(tmp_path, PATH=str(empty))
    )
    assert r.returncode == 1, r.stdout + r.stderr
    out = r.stdout
    assert "Requirements" in out and "error git" in out and "not found" in out
    # the name column is as wide as the longest row, and Linux has longer rows (notifications)
    assert re.search(r"warn  agent CLI +none on your PATH", out)
    assert "fix: Claude Code: " in out and "fix: Codex: " in out
    assert out.splitlines()[0].startswith("pepo ") and " Python " in out.splitlines()[0]
    r = subprocess.run(
        [*PEPO, "doctor", "--json"],
        capture_output=True,
        text=True,
        env=_env(tmp_path, PATH=str(empty)),
    )
    rep = json.loads(r.stdout)
    by = {c["name"]: c for c in rep["requirements"]}
    assert rep["broken"] is True and by["git"]["status"] == "error" and by["gh"]["status"] == "info"
    assert rep["system"].startswith("pepo ")


def test_doctor_with_git_is_not_broken(tmp_path):
    r = subprocess.run(
        [*PEPO, "doctor", "--json"], capture_output=True, text=True, env=_env(tmp_path)
    )
    assert r.returncode == 0, r.stdout + r.stderr
    rep = json.loads(r.stdout)
    by = {c["name"]: c for c in rep["requirements"]}
    assert by["git"]["status"] == "ok" and by["python"]["status"] == "ok"


def test_version_flag_and_command_agree_and_need_no_daemon(tmp_path):
    import pepo
    from pepo.contracts import CONTRACT_VERSION

    env = _env(tmp_path)
    outs = [
        subprocess.run([*PEPO, *a], capture_output=True, text=True, env=env).stdout.strip()
        for a in (["--version"], ["-V"], ["version"])
    ]
    assert (
        outs[0] == outs[1] == outs[2] == f"pepo {pepo.__version__} (contracts {CONTRACT_VERSION})"
    )
    assert pepo.__version__[0].isdigit()


def test_version_is_the_one_in_pyproject_when_installed():
    """The shared interpreter has pepo installed: metadata and pyproject.toml must agree."""
    import tomllib
    from importlib.metadata import PackageNotFoundError, version

    project = tomllib.loads((Path(__file__).parents[2] / "pyproject.toml").read_text())["project"]
    try:
        installed = version("pepo")
    except PackageNotFoundError:
        return  # a bare source tree: nothing to compare
    assert installed == project["version"]
