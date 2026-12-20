"""`pepo status --needs-count` (tmux status-right) and `pepo doctor` (read only)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from pepo.cli.doctor import check_tmux
from pepo.contracts.models import NeedsYouEntry
from pepo.daemon.testing import running_daemon

PEPO = str(Path(sys.executable).parent / "pepo")


def _clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    env.update(extra)
    return env


def _run(*args: str, env: dict[str, str]) -> tuple[subprocess.CompletedProcess[str], float]:
    t0 = time.perf_counter()
    r = subprocess.run([PEPO, *args], capture_output=True, text=True, env=env, timeout=30)
    return r, time.perf_counter() - t0


def test_needs_count_daemon_down(tmp_path):
    env = _clean_env(PEPO_SOCKET=str(tmp_path / "none.sock"))
    r, _ = _run("status", "--needs-count", env=env)
    assert r.returncode == 0
    assert r.stdout == "\n"


async def test_needs_count_with_daemon(tmp_path):
    async with running_daemon(tmp_path, modules=["store", "attention"]) as (daemon, sock):
        entry = NeedsYouEntry(key="question:q1", kind="question", ref="q1", title="?", at=1)
        daemon.service("attention").add_source("lab", lambda: [entry])
        env = _clean_env()
        r, took = await asyncio.to_thread(_run, "status", "--needs-count", env=env)
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == "1"
        # status-right runs it every few seconds: it must not pay for the parser and pydantic
        r2, _ = await asyncio.to_thread(
            _run_py, "import sys, pepo.cli.main; print('pydantic' in sys.modules)"
        )
        assert r2.stdout.strip() == "False"
        assert took < 1.0, took  # measured ~20 ms (the full CLI parser costs ~140 ms)


def _run_py(code: str):
    t0 = time.perf_counter()
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    return r, time.perf_counter() - t0


class FakeReader:
    def __init__(self, values: dict[str, str | None]):
        self.values = values

    def run(self, *args: str) -> str | None:
        return self.values.get(" ".join(args))

    def server(self, opt: str) -> str | None:
        return self.values.get(f"s {opt}")

    def glob(self, opt: str) -> str | None:
        return self.values.get(f"g {opt}")

    def fmt(self, f: str) -> str | None:
        return self.values.get(f)


def test_doctor_checks_from_values():
    tm = FakeReader(
        {
            "#{version}": "3.7c",
            "#{client_termname}": "xterm-ghostty",
            "#{client_termfeatures}": "bpaste,clipboard,focus,RGB,title",
            "s extended-keys": "off",
            "s extended-keys-format": "xterm",
            "s escape-time": "500",
            "g focus-events": "off",
            "s set-clipboard": "external",
            "s default-terminal": "tmux-256color",
            "g prefix": "C-]",
            "list-keys -T root": "bind-key -T root S-Enter send-keys x",
        }
    )
    checks, info = check_tmux(tm)  # type: ignore[arg-type]
    by = {c.name: c for c in checks}
    assert by["extended-keys"].status == "info"  # optional: pepo works without tmux changes
    assert by["extended-keys"].fix == "set -s extended-keys on"
    assert (
        by["terminal-features extkeys"].fix == "set -as terminal-features ',xterm-ghostty:extkeys'"
    )
    assert by["terminal-features RGB"].status == "ok"
    assert by["escape-time"].fix == "set -s escape-time 10"
    assert by["set-clipboard"].fix == "set -s set-clipboard on"
    assert by["prefix"].status == "warn"
    assert "S-Enter" in by["root key bindings"].value
    assert info["version"] == "3.7c"


@pytest.fixture
def test_server(tmp_path):
    if shutil.which("tmux") is None:
        pytest.skip("tmux not installed")
    name = f"pepo-test-k-{uuid.uuid4().hex[:8]}"
    conf = tmp_path / "tmux.conf"
    conf.write_text(
        "set -s extended-keys always\nset -s extended-keys-format csi-u\n"
        "set -s escape-time 0\nset -s set-clipboard on\nset -g focus-events on\n"
    )
    env = _clean_env()
    subprocess.run(
        ["tmux", "-L", name, "-f", str(conf), "new-session", "-d", "-s", "doc", "sleep 600"],
        check=True,
        env=env,
    )
    sock = subprocess.run(
        ["tmux", "-L", name, "display", "-p", "#{socket_path}"],
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()
    try:
        yield name, sock
    finally:
        subprocess.run(["tmux", "-L", name, "kill-server"], capture_output=True, env=env)
        if os.path.basename(sock).startswith("pepo-test-k-"):
            with __import__("contextlib").suppress(OSError):
                os.unlink(sock)


def test_doctor_reads_test_server_and_changes_nothing(tmp_path, test_server):
    name, sock = test_server

    def options() -> str:
        return (
            subprocess.run(
                ["tmux", "-L", name, "show", "-s"], capture_output=True, text=True
            ).stdout
            + subprocess.run(
                ["tmux", "-L", name, "show", "-g"], capture_output=True, text=True
            ).stdout
        )

    before = options()
    env = _clean_env(TMUX=f"{sock},0,0", PEPO_SOCKET=str(tmp_path / "none.sock"))
    r, _ = _run("doctor", "--json", env=env)
    assert r.returncode == 0, r.stderr
    rep = json.loads(r.stdout)
    by = {c["name"]: c for c in rep["checks"]}
    assert rep["inside_tmux"] and rep["tmux"]["socket"] == sock
    assert by["extended-keys"] == {**by["extended-keys"], "value": "always", "status": "ok"}
    assert by["extended-keys-format"]["value"] == "csi-u"
    assert by["escape-time"]["value"] == "0"
    assert by["set-clipboard"]["status"] == "ok"
    assert by["focus-events"]["value"] == "on"
    assert by["daemon"]["status"] == "warn"
    r, _ = _run("doctor", env=env)
    assert r.returncode == 0 and "pepo never changes tmux" not in r.stdout  # nothing to fix
    assert options() == before


def test_doctor_outside_tmux(tmp_path):
    env = _clean_env(TERM="xterm-256color", PEPO_SOCKET=str(tmp_path / "none.sock"))
    env.pop("COLORTERM", None)
    r, _ = _run("doctor", env=env)
    assert r.returncode == 0
    assert "not inside tmux" in r.stdout and "COLORTERM" in r.stdout
    env["TERM"] = "dumb"
    r, _ = _run("doctor", env=env)
    assert r.returncode == 1


def test_doctor_lists_old_tmux_layout_leftovers_and_they_undo_it(tmp_path, test_server):
    """The removed tmux layout mode (contracts v1.x) left a window-resized hook running
    `pepo tui reflow` (now exit 2, shown by tmux in the pane), border tab lines, a status-right
    badge and the prefix P table. doctor lists the commands that undo them; it runs none."""
    name, sock = test_server
    env = _clean_env()

    def tm(*args: str) -> str:
        return subprocess.run(
            ["tmux", "-L", name, *args], capture_output=True, text=True, env=env
        ).stdout.strip()

    w = tm("display", "-p", "-t", "doc:", "#{window_id}")
    tm("set-hook", "-w", "-t", w, "window-resized", "run-shell -b 'pepo tui reflow --window @1'")
    tm("set", "-w", "-t", w, "pane-border-status", "top")
    tm("set", "-w", "-t", w, "@pepo_window", "1")
    tm("set", "-w", "-t", w, "@pepo_tabline", "1 zsh")
    tm("set", "-t", "doc", "@pepo_orig_status_right", "MINE")
    tm("set", "-t", "doc", "@pepo_orig_status_right_local", "1")
    tm("set", "-t", "doc", "status-right", "badge MINE")
    tm("bind", "-T", "pepo", "b", "run-shell", "true")
    tm("bind", "-T", "prefix", "P", "if-shell", "-F", "#{@pepo_window}", "switch-client -T pepo")
    before = tm("show", "-t", "doc")

    r, _ = _run("doctor", "--json", env=_clean_env(TMUX=f"{sock},0,0"))
    cmds = json.loads(r.stdout)["legacy_cleanup"]
    assert f"tmux set-hook -w -u -t {w} window-resized" in cmds
    assert any("status-right 'MINE'" in c for c in cmds)
    assert "tmux unbind -a -T pepo" in cmds and "tmux unbind -T prefix P" in cmds
    assert tm("show", "-t", "doc") == before  # doctor changed nothing

    r, _ = _run("doctor", "--undo-old-layout", "--yes", env=_clean_env(TMUX=f"{sock},0,0"))
    assert r.returncode == 0 and "done:" in r.stdout, r.stdout + r.stderr
    assert tm("show-hooks", "-w", "-t", w) == ""
    assert tm("show", "-qv", "-t", "doc", "status-right") == "MINE"
    assert "@pepo" not in tm("show", "-t", "doc") + tm("show", "-w", "-t", w)
    r, _ = _run("doctor", "--json", env=_clean_env(TMUX=f"{sock},0,0"))
    assert json.loads(r.stdout)["legacy_cleanup"] == []


def test_doctor_undo_asks_first_and_runs_nothing_on_no(tmp_path, test_server, capsys):
    from pepo.cli.doctor import undo_old_layout

    name, sock = test_server
    ran = undo_old_layout(
        sock,
        ["tmux set -u -t doc @pepo_x", "tmux kill-pane -t %9  # old pepo center pane"],
        yes=False,
        ask=lambda _q: "n",
    )
    out = capsys.readouterr().out
    assert ran == 0 and "nothing changed" in out


def test_clipboard_tool_choice():
    from pepo.tui.clipboard import clipboard_command

    assert clipboard_command({"PEPO_NO_CLIPBOARD": "1"}, "darwin") is None
    assert clipboard_command({"SSH_CONNECTION": "1 2 3 4"}, "darwin") is None
    if shutil.which("pbcopy"):
        assert clipboard_command({}, "darwin") == ["pbcopy"]
    assert clipboard_command({}, "linux") is None  # no display: nothing local


def test_child_osc52_goes_to_the_app_clipboard():
    """Claude Code's copy (OSC 52) inside a pepo tab reaches App.copy_to_clipboard, which uses
    the system tool: no tmux set-clipboard needed."""
    import base64

    from pepo.tui.widgets.terminal import TerminalWidget

    got: list[str] = []

    class App:
        def copy_to_clipboard(self, text: str) -> None:
            got.append(text)

    class Tab(TerminalWidget):
        app = property(lambda self: App())  # type: ignore[assignment]

    w = Tab(cols=20, rows=5)
    data = b"x\x1b]52;c;" + base64.b64encode("안녕 hi".encode()) + b"\x07y\x1b]52;c;?\x07"
    w._copy_requests(data)
    assert got == ["안녕 hi"]
