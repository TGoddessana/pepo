"""Terminals outlive the daemon (pepo.pty.host): `pepo daemon stop` then `pepo daemon start` keeps
every terminal process, its screen, its output from the down time and its exit code; input works
again; a terminal agent stays live and the hooks it fired meanwhile are applied.
`pepo daemon stop --all` ends terminals and the host.
"""

from __future__ import annotations

import os

from .harness import PepoE2E, wait_for


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def term(w: PepoE2E, tid: str) -> dict:
    ts = w.call("terminal.list", {"include_exited": True})["terminals"]
    return next(t for t in ts if t["id"] == tid)


def create(w: PepoE2E, script: str) -> dict:
    return w.call(
        "terminal.create",
        {"argv": ["/bin/sh", "-c", script], "cwd": str(w.root), "cols": 80, "rows": 24},
    )


def screen_has(w: PepoE2E, tid: str, text: str) -> bool:
    return text in w.screen(tid)


ECHO_LOOP = 'while read l; do echo "got:$l"; done'


def test_terminal_survives_a_daemon_restart(world: PepoE2E):
    w = world
    t = create(w, f"echo before-restart; {ECHO_LOOP}")
    wait_for(lambda: screen_has(w, t["id"], "before-restart"), what="first output")
    w.call("terminal.send", {"terminal_id": t["id"], "text": "one\n"})
    wait_for(lambda: screen_has(w, t["id"], "got:one"), what="echo before the restart")
    pid = t["pid"]
    host = w.host_pid()
    assert host is not None, "no pty host started"

    r_stop = w.cli("daemon", "stop")
    assert "1 terminal(s) keep running" in r_stop.stdout, r_stop.stdout
    assert alive(pid), "the terminal died with the daemon"
    st = w.cli("daemon", "status", check=False)
    assert st.returncode == 3 and f"pty host pid {host} still runs 1 terminal" in st.stdout

    w.start_daemon()
    t2 = term(w, t["id"])
    assert t2["status"] == "running" and t2["pid"] == pid
    lines = w.screen(t["id"])
    assert "before-restart" in lines and "got:one" in lines, lines
    # input reaches the child again, output comes back
    w.call("terminal.send", {"terminal_id": t["id"], "text": "two\n"})
    wait_for(lambda: screen_has(w, t["id"], "got:two"), what="echo after the restart")
    assert w.host_pid() == host
    st = w.cli_json("daemon", "status", "--json")
    assert st["pty_host"] == {"pid": host, "terminals": 1}


def test_output_and_exit_while_the_daemon_is_down(world: PepoE2E):
    w = world
    go = w.root / "go"
    wait_go = f"while [ ! -e {go} ]; do sleep 0.05; done"
    t_exit = create(w, f"echo started; {wait_go}; echo said-while-down; exit 7")
    t_live = create(w, f"echo started; {wait_go}; echo printed-while-down; {ECHO_LOOP}")
    for t in (t_exit, t_live):
        wait_for(lambda t=t: screen_has(w, t["id"], "started"), what="first output")

    w.stop_daemon(keep_terminals=True)
    go.write_text("")
    wait_for(lambda: not alive(t_exit["pid"]), what="the first terminal to exit")
    w.start_daemon()

    gone = term(w, t_exit["id"])
    assert gone["status"] == "exited" and gone["exit_code"] == 7, gone
    assert "said-while-down" in w.screen(t_exit["id"])
    live = term(w, t_live["id"])
    assert live["status"] == "running" and live["pid"] == t_live["pid"]
    wait_for(lambda: screen_has(w, t_live["id"], "printed-while-down"), what="buffered output")
    w.call("terminal.send", {"terminal_id": t_live["id"], "text": "x\n"})
    wait_for(lambda: screen_has(w, t_live["id"], "got:x"), what="echo after the restart")


def test_agent_stays_live_and_hooks_from_the_down_time_apply(make_world):
    w = make_world(FAKE_AGENT_SCENARIO="run", FAKE_AGENT_AUTO_CHECK="0")
    repo = w.make_repo()
    prj = w.cli_json("project", "add", str(repo))
    wt = w.cli_json("worktree", "create", "--project", prj["id"], "--name", "a", "--json")
    go = w.root / "go"
    prompt = f"!bash while [ ! -e {go} ]; do sleep 0.05; done; echo tool-done"
    agent = w.cli_json(
        "agent", "launch", "--worktree", wt["id"], "--agent", "fake", "--json", prompt
    )
    sid, tid = agent["id"], agent["terminal_id"]

    def events() -> list[str]:
        rows = w.rows(
            "SELECT event_name FROM hook_events WHERE agent_session_id=? ORDER BY id", sid
        )
        return [r["event_name"] for r in rows]

    wait_for(lambda: "PreToolUse" in events(), what="PreToolUse while the daemon runs")
    w.stop_daemon(keep_terminals=True)
    go.write_text("")  # the tool finishes: PostToolUse and Stop fire with no daemon
    spool = w.home / "run" / "hook-spool"
    wait_for(lambda: len(list(spool.glob("*.json"))) >= 2, what="hooks spooled")
    w.start_daemon()

    wait_for(lambda: "Stop" in events(), what="the spooled Stop applied")
    assert events()[-2:] == ["PostToolUse", "Stop"], events()
    ag = {a["id"]: a for a in w.call("agent.list", {"include_ended": True})["agents"]}[sid]
    assert ag["ended_at"] is None
    assert ag["state"] == "done", ag
    assert term(w, tid)["status"] == "running"
    wait_for(lambda: screen_has(w, tid, "tool-done"), what="tool output from the down time")
    assert not list(spool.glob("*.json"))
    # the agent takes a new prompt through the same terminal
    w.call("terminal.send", {"terminal_id": tid, "text": "!bash echo again\n"})
    wait_for(lambda: events().count("Stop") >= 2, what="a second turn after the restart")


def test_stop_all_ends_terminals_and_the_host(world: PepoE2E):
    w = world
    t = create(w, ECHO_LOOP)
    wait_for(lambda: w.host_pid() is not None, what="the pty host")
    host = w.host_pid()
    r = w.cli("daemon", "stop", "--all")
    assert "1 terminal(s) ended" in r.stdout, r.stdout
    wait_for(lambda: not alive(t["pid"]), what="the terminal to end")
    wait_for(lambda: host is not None and not alive(host), what="the host to exit")
    w.start_daemon()
    assert term(w, t["id"])["status"] == "exited"


def test_host_alone_is_stopped_by_stop_all(world: PepoE2E):
    """The daemon is gone (crash) but the host still runs: `stop --all` still ends it."""
    w = world
    t = create(w, ECHO_LOOP)
    host = wait_for(w.host_pid, what="the pty host")
    w.stop_daemon(keep_terminals=True)
    assert alive(t["pid"]) and alive(host)
    w.cli("daemon", "stop", "--all")
    wait_for(lambda: not alive(t["pid"]) and not alive(host), what="terminal and host to end")


def test_crash_restart_rebuilds_the_screen_from_the_log(world: PepoE2E):
    """A daemon killed with SIGKILL saves no screen: the next one replays the raw log tail."""
    w = world
    t = create(w, f"echo crash-before; {ECHO_LOOP}")
    wait_for(lambda: screen_has(w, t["id"], "crash-before"), what="first output")
    pid = w.daemon_pids[-1]
    os.kill(pid, 9)
    wait_for(lambda: not alive(pid), what="the daemon to die")
    w.daemon_pids.clear()
    assert alive(t["pid"])
    w.start_daemon()
    assert term(w, t["id"])["status"] == "running"
    assert "crash-before" in w.screen(t["id"])
    w.call("terminal.send", {"terminal_id": t["id"], "text": "after-crash\n"})
    wait_for(lambda: screen_has(w, t["id"], "got:after-crash"), what="echo after the crash")


def test_restart_brings_back_the_same_screen(world: PepoE2E):
    """A full-screen app with a header of wide and box glyphs at the top, at a non-default size,
    that never repaints: after a clean stop (saved screen) and after a crash (raw log), the
    snapshot equals the one from before, first rows included."""
    import sys

    from tests.pty.test_pty import AGENT_APP

    w = world
    t = w.call(
        "terminal.create",
        {"argv": [sys.executable, "-c", AGENT_APP], "cwd": str(w.root), "cols": 160, "rows": 45},
    )
    wait_for(lambda: screen_has(w, t["id"], "status 160x45"), what="the app's screen")
    keys = ("cols", "rows", "lines", "cursor", "alt_screen", "ansi")

    def snap() -> dict:
        s = w.call("terminal.snapshot", {"terminal_id": t["id"]})
        return {k: s[k] for k in keys}

    before = snap()
    assert before["lines"][0].startswith(" ▐▛███▜▌   Claude Code") and before["alt_screen"]
    w.stop_daemon(keep_terminals=True)
    w.start_daemon()
    assert snap() == before
    os.kill(w.daemon_pids[-1], 9)
    wait_for(lambda: not alive(w.daemon_pids[-1]), what="the daemon to die")
    w.daemon_pids.clear()
    w.start_daemon()
    after = snap()
    assert after["lines"] == before["lines"] and after["cursor"] == before["cursor"]
    assert after["alt_screen"]


def test_an_open_app_attaches_its_terminal_tab_again(make_world):
    """What the upgrade notice asks for (`pepo daemon stop`, then `pepo daemon start`) with the
    app left open: the tab of a running agent is not declared dead. It shows what the agent
    printed while the daemon was away and takes keys again, with no "process exited" line."""
    import pytest

    from .screens import TmuxRig, tmux_bin

    if not tmux_bin():
        pytest.skip("requires isolated tmux server")
    w = make_world(FAKE_AGENT_SCENARIO="basic")
    repo = w.make_repo()
    project = w.call("project.add", dict(path=str(repo)))
    wt = w.call("worktree.create", dict(project_id=project["id"], name="alpha", run_setup=False))
    agent = w.cli_json(
        "agent", "launch", "--worktree", wt["id"], "--agent", "fake", "--json", "run tests"
    )
    ask = "Allow Bash(echo fake test run)? [y/n]"
    wait_for(lambda: screen_has(w, agent["terminal_id"], ask), what="the agent's question")
    rig = TmuxRig(w, cols=120, rows=34)
    try:
        rig.start()
        rig.run_pepo()
        rig.wait_text("fake · needs", timeout=20)
        x, y = rig.find("fake · needs")  # the agent's row in the sidebar
        rig.click(x + 1, y)  # opens its terminal tab and focuses it
        rig.wait_text(ask, timeout=20)
        w.stop_daemon(keep_terminals=True)
        w.start_daemon()
        wait_for(
            lambda: any(
                t["id"] == agent["terminal_id"] and t["attached_clients"] >= 1
                for t in w.call("terminal.list", {})["terminals"]
            ),
            timeout=30,
            what="the app attached to the terminal again",
        )
        assert "process exited" not in rig.text() and ask in rig.text()
        # typed in the app, the answer reaches the agent through the new connection
        rig.type("y")
        rig.keys("Enter")
        wait_for(
            lambda: screen_has(w, agent["terminal_id"], "Turn finished."),
            timeout=20,
            what="the agent took the answer typed in the app",
        )
        rig.wait_text("Turn finished.", timeout=20)
        assert "process exited" not in rig.text()
    finally:
        rig.close()
