"""P4 socket, restart, palette and tmux. Only local repos and the fake chat backend."""

import time
from pathlib import Path

import pytest

from pepo.client import SyncClient

from .harness import wait_for
from .screens import TmuxRig, tmux_bin


def test_workspace_restart_and_delivery(world):
    repo = world.make_repo()
    project = world.call("project.add", dict(path=str(repo)))
    wt = world.call(
        "worktree.create", dict(project_id=project["id"], name="topic", run_setup=False)
    )
    wid = wt["id"]

    def source(action, **data):
        with SyncClient(socket_path=world.socket, client="tui") as client:
            return client.call("workspace.source", dict(worktree_id=wid, action=action, data=data))

    world.call("workspace.board", dict(worktree_id=wid, action="move", lane="in-review"))
    path = Path(wt["path"]) / "한 글.txt"
    path.write_text("before\n")
    file = world.cli_json("workspace", "source", "status", wid)["files"][0]
    patch = source("diff", **file)
    note = source(
        "note_add",
        **file,
        body="Fix spelling",
        side="new",
        start_line=1,
        end_line=1,
        fingerprint=patch["fingerprint"],
    )
    world.stop_daemon()
    world.start_daemon()
    assert any(
        r["lane"] == "in-review" for r in world.call("workspace.board", dict(action="list"))["rows"]
    )
    assert source("notes")["notes"][0]["id"] == note["id"]
    agent = world.call("agent.launch", dict(worktree_id=wid, mode="chat", agent="fake"))
    assert source("send", agent_id=agent["id"], ids=[note["id"]])["sent"] == 1
    wait_for(
        lambda: "Fix spelling" in world.chat_dump(agent["chat_session_id"]), what="review delivered"
    )
    assert not source("notes")["notes"]


@pytest.mark.skipif(not tmux_bin(), reason="requires isolated tmux server")
def test_p4_palette_tmux(world):
    repo = world.make_repo()
    world.call("project.add", dict(path=str(repo)))
    (repo / "sample.txt").write_text("change in the workspace\n")
    rig = TmuxRig(world, cols=116, rows=32)
    try:
        rig.start()
        rig.run_pepo()
        rig.palette("Source Control")
        rig.wait_text("+change in the workspace")
        rig.keys("C-s")
        wait_for(
            lambda: world.git(repo, "diff", "--cached", "--name-only") == "sample.txt",
            what="stage through tmux",
        )
        rig.wait_text("Staged")
        rig.keys("Escape")
        rig.wait_text("PROJECTS")
        rig.palette("Workspace Board")
        rig.wait_text("In progress")
        rig.keys("Right")
        rig.wait_text("In review")
        rig.keys("Enter")
        rig.wait_text("PROJECTS")
    finally:
        rig.close()


def test_publish_review_checks_and_cleanup(make_world, tmp_path):
    """Real Git push, fake gh and fake chat. Neither executable can contact a provider."""
    import sys

    gh = tmp_path / "gh"
    generator = tmp_path / "generate"
    gh.write_text(
        f"#!{sys.executable}\n"
        + """import json, subprocess, sys
from pathlib import Path
state = Path(__file__).with_name("fixture")
command = sys.argv[1:3]
url = 'https://github.com/example/pepo'
if command == ['pr','view']:
    if not state.exists():
        print('{}')
    else:
        sha = subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip()
        phase=state.read_text()
        print(json.dumps(dict(number=8,headRefOid=sha,url=url+'/pull/8',title='Fix',isDraft=False,
            mergeable='MERGEABLE',state='MERGED' if phase=='merged' else 'OPEN',
            statusCheckRollup=[dict(name='unit',status='COMPLETED',
              conclusion='FAILURE' if phase=='red' else 'SUCCESS',detailsUrl=url+'/actions/runs/21/job/3')])))
elif command == ['pr','create']:
    state.write_text('red')
    print(url+'/pull/8')
elif command == ['run','view']:
    print('unit failed')
elif command == ['run','rerun']:
    assert '--failed' in sys.argv
    state.write_text('green')
elif command == ['pr','merge']:
    assert state.read_text()=='green'
    state.write_text('merged')
elif command[0] == 'api' and '.stack' in sys.argv:
    print('null')  # not part of a stack: the ordinary merge follows
else:
    raise SystemExit(1)
"""
    )
    generator.write_text(
        f"#!{sys.executable}\n"
        + """import sys
prompt=sys.stdin.read()
assert 'new content' in prompt
print('{"title":"Fix","body":"A description"}' if 'GitHub PR' in prompt else 'Initial message')
"""
    )
    gh.chmod(0o700)
    generator.chmod(0o700)
    w = make_world(start=False, PEPO_GH_BIN=str(gh))
    w.write_settings(source_agent="claude", agent_cmd_overrides={"claude": str(generator)})
    w.start_daemon()
    repo = w.make_repo()
    project = w.call("project.add", dict(path=str(repo)))
    w.git(repo, "init", "--bare", str(tmp_path / "origin.git"))
    w.git(repo, "remote", "add", "origin", str(tmp_path / "origin.git"))
    w.git(repo, "push", "origin", "main")
    tree = w.call("worktree.create", dict(project_id=project["id"], name="topic"))
    wid = tree["id"]
    agent = w.call(
        "agent.launch",
        dict(
            worktree_id=wid,
            mode="chat",
            agent="fake",
            prompt="!bash echo 'new content' > file",
            permission_mode="bypassPermissions",
        ),
    )
    wait_for(lambda: Path(tree["path"], "file").exists(), what="fake chat edits file")
    with SyncClient(socket_path=w.socket, client="tui") as client:

        def call(domain, action, **data):
            return client.call(
                "workspace." + domain, dict(worktree_id=wid, action=action, data=data)
            )

        def commit():
            file = call("source", "status")["files"][0]
            call("source", "stage", **file)
            draft = call("source", "generate")
            call("source", "commit", tree=draft["tree"], message=draft["message"] + " edited")

        file = call("source", "status")["files"][0]
        diff = call("source", "diff", **file)
        note = call(
            "source",
            "note_add",
            **file,
            body="Update\n!bash echo reviewed >> file",
            side="new",
            start_line=1,
            end_line=1,
            fingerprint=diff["fingerprint"],
        )
        call("source", "send", ids=[note["id"]], agent_id=agent["id"])
        wait_for(
            lambda: "reviewed" in call("source", "diff", **file)["patch"], what="review applied"
        )
        commit()
        call("source", "publish")
        seed = call("review", "view")
        fields = call("review", "generate", **seed)
        assert call("review", "create", **(seed | fields))["url"].endswith("/8")
        pr = call("review", "checks")["pr"]
        assert pr["checks"] == "failure"
        head = dict(url=pr["url"], headRefOid=pr["headRefOid"])
        call(
            "review",
            "fix",
            **head,
            agent_id=agent["id"],
            name="unit",
            check_url=pr["rows"][0]["url"],
        )
        wait_for(
            lambda: "unit failed" in w.chat_dump(agent["chat_session_id"]),
            what="CI failure delivery",
        )
        w.call("chat.send", dict(chat_id=agent["chat_session_id"], text="!bash echo fixed >> file"))
        wait_for(
            lambda: "fixed" in Path(tree["path"], "file").read_text(), what="fake agent repairs"
        )
        commit()
        call("source", "push")
        pr = call("review", "checks")["pr"]
        head["headRefOid"] = pr["headRefOid"]
        call("review", "failed", **head)
        assert call("review", "checks")["pr"]["checks"] == "success"
        call("review", "merge", **head)
        w.git(repo, "merge", "--ff-only", "topic")
        w.call("agent.stop", dict(agent_session_id=agent["id"]))

        def card(action):
            return next(
                r
                for r in client.call("workspace.board", dict(action=action))["rows"]
                if r["id"] == wid
            )

        assert card("list")["pr"]["state"] == "MERGED"
        candidate = card("scan")
        assert candidate["reasons"] == []
        result = client.call(
            "workspace.board", dict(action="remove", confirmed={wid: candidate["token"]})
        )
        assert result["results"] == [
            dict(id=wid, ok=True, deleted=True, archived=False, forced=False)
        ]
        assert not Path(tree["path"]).exists()


@pytest.mark.skipif(not tmux_bin(), reason="requires isolated tmux server")
def test_explorer_and_server(make_world, tmp_path):
    import shlex
    import subprocess
    import sys

    editor = tmp_path / "edit"
    editor.write_text('#!/bin/sh\necho edited-in-explorer >> "$1"\n')
    editor.chmod(0o700)
    opened = tmp_path / "opened"
    for cmd in ("open", "xdg-open"):
        stub = tmp_path / cmd
        stub.write_text(f'#!/bin/sh\necho "$1" > {shlex.quote(str(opened))}\n')
        stub.chmod(0o700)
    world = make_world(VISUAL="", EDITOR=str(editor))
    repo = world.make_repo()
    world.call("project.add", dict(path=str(repo)))
    rig = TmuxRig(world, cols=120, rows=34)
    server = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-c",
            "from http.server import HTTPServer, SimpleHTTPRequestHandler as Handler;"
            "s=HTTPServer(('127.0.0.1',0),Handler); print(s.server_port); s.serve_forever()",
        ],
        env=world.env,
        cwd=repo,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        port = int(server.stdout.readline())
        rig.start()
        rig.type(f'export PATH={shlex.quote(str(tmp_path))}:"$PATH"')
        rig.keys("Enter")
        rig.run_pepo()
        rig.palette("Explorer")
        rig.wait_text("README.md")
        rig.keys("Enter")
        wait_for(lambda: "edited-in-explorer" in (repo / "README.md").read_text(), what="editor")
        rig.wait_text("README.md")
        rig.keys("Escape")
        rig.wait_text("PROJECTS")
        rig.palette("Source Control")
        rig.wait_text("+edited-in-explorer")
        rig.keys("Escape")
        rig.wait_text("PROJECTS")
        rig.palette("Ports")
        rig.wait_text(f"127.0.0.1:{port}")
        rig.keys("Enter")
        wait_for(
            lambda: opened.exists() and opened.read_text().strip() == f"http://127.0.0.1:{port}",
            what="browser request",
        )
        rig.keys("x")
        rig.wait_text(f"PID {server.pid})")
        rig.type("yes")
        rig.keys("Enter")
        assert server.wait(timeout=6) == -15
        wait_for(lambda: f"127.0.0.1:{port}" not in rig.text(), what="listener gone")
    finally:
        rig.close()
        if server.poll() is None:
            server.terminate()
            server.wait(timeout=5)


# ---------------------------------------------------------------- P4 gaps (docs/09)


def open_tool(rig, name, expected, timeout=10):
    """Open a P4 screen from the palette and wait for words only that screen shows. The
    palette helper types as soon as "Search" is on screen, which the sidebar always shows,
    so on a busy machine the first keys can miss the palette: try again."""
    for attempt in range(3):
        rig.palette(name)
        try:
            return rig.wait_text(expected, timeout=timeout)
        except AssertionError:
            if attempt == 2:
                raise
            rig.keys("Escape")
            time.sleep(0.5)


def test_notes_reach_a_terminal_agent(make_world):
    """Diff notes go to a terminal agent as one pasted prompt. Proof that it arrived comes from
    the agent's side: the prompt it echoed on its own screen, and the UserPromptSubmit hook the
    fake agent ran (the same pipeline a real Claude uses) with the full text."""
    import json

    world = make_world(FAKE_AGENT_SCENARIO="quick")
    repo = world.make_repo()
    project = world.call("project.add", dict(path=str(repo)))
    wt = world.call(
        "worktree.create", dict(project_id=project["id"], name="topic", run_setup=False)
    )
    wid = wt["id"]

    def source(action, **data):
        with SyncClient(socket_path=world.socket, client="tui") as client:
            return client.call("workspace.source", dict(worktree_id=wid, action=action, data=data))

    path = Path(wt["path"]) / "notes.txt"
    path.write_text("first line\nsecond lien\nthird line\n")
    file = source("status")["files"][0]
    patch = source("diff", **file)
    for body, line in (("Fix the spelling of lien", 2), ("Say why this line exists", 3)):
        source(
            "note_add",
            **file,
            body=body,
            side="new",
            start_line=line,
            end_line=line,
            fingerprint=patch["fingerprint"],
        )
    agent = world.cli_json("agent", "launch", "--worktree", wid, "--agent", "fake", "--json")
    assert agent["mode"] == "terminal" and agent["terminal_id"]
    wait_for(lambda: "> _" in world.screen(agent["terminal_id"]), what="the agent's prompt")
    targets = source("notes")["targets"]
    assert [(t["id"], t["mode"]) for t in targets] == [(agent["id"], "terminal")]
    ids = [n["id"] for n in source("notes")["notes"]]
    assert source("send", agent_id=agent["id"], ids=ids)["sent"] == 2

    def received():
        rows = world.rows(
            "SELECT payload FROM hook_events WHERE agent_session_id=? AND event_name=?",
            agent["id"],
            "UserPromptSubmit",
        )
        return json.loads(rows[0]["payload"])["prompt"] if rows else None

    prompt = wait_for(received, what="the agent's UserPromptSubmit hook")
    # one prompt, both notes, each with its file, lines and the code it is about
    assert prompt.startswith("Please address these diff review notes.")
    assert "notes.txt (unstaged  new 2-2)\nsecond lien\nReview: Fix the spelling of lien" in prompt
    assert "third line\nReview: Say why this line exists" in prompt
    assert "\x1b" not in prompt  # the paste markers were the terminal's, not the prompt's
    screen = wait_for(
        lambda: s if "Turn finished." in (s := world.screen(agent["terminal_id"])) else None,
        what="the agent finishing the turn",
    )
    assert "> Please address these diff review notes." in screen
    assert "Review: Say why this line exists" in screen
    # the daemon shows the agent took it, and the delivered notes are gone
    listed = {a["id"]: a for a in world.call("agent.list", {})["agents"]}
    assert "diff review notes" in listed[agent["id"]]["last_text"]
    assert source("notes")["notes"] == []


@pytest.mark.skipif(not tmux_bin(), reason="requires isolated tmux server")
def test_tui_reconnects_and_keeps_the_open_screen(world):
    """The daemon restarts under an open P4 screen: the TUI reconnects by itself, the screen is
    still the one that was open, and it shows what changed meanwhile without a key press."""
    repo = world.make_repo()
    project = world.call("project.add", dict(path=str(repo)))
    wt = world.call(
        "worktree.create", dict(project_id=project["id"], name="topic", run_setup=False)
    )
    (repo / "sample.txt").write_text("before the restart\n")
    rig = TmuxRig(world, cols=116, rows=32)
    try:
        rig.start()
        rig.run_pepo()
        open_tool(rig, "Source Control", "+before the restart")
        world.stop_daemon(keep_terminals=True)
        (repo / "sample.txt").write_text("written while the daemon was down\n")
        world.start_daemon()
        rig.wait_text("+written while the daemon was down", timeout=30)
        assert "Source control" in rig.text() and "PROJECTS" not in rig.text().splitlines()[1]
        rig.keys("C-s")  # the screen still acts: stage through the new connection
        wait_for(
            lambda: world.git(repo, "diff", "--cached", "--name-only") == "sample.txt",
            what="stage after reconnect",
        )
        rig.keys("Escape")
        rig.wait_text("PROJECTS")
        # the same for the board: a card moved by someone else while the TUI was cut off
        open_tool(rig, "Workspace Board", "Left/Right move")
        world.stop_daemon(keep_terminals=True)
        world.start_daemon()
        world.call("workspace.board", dict(action="move", ids=[wt["id"]], lane="in-review"))
        rig.wait_text("In review", timeout=30)
        assert "Workspace Board" in rig.text()
        rig.keys("Escape")
        rig.wait_text("PROJECTS")
    finally:
        rig.close()


@pytest.mark.skipif(not tmux_bin(), reason="requires isolated tmux server")
def test_switching_screens_while_agents_run(make_world, tmp_path):
    """Two agents wait on a permission prompt while the person goes through every P4 screen
    several times. Nothing is lost: each screen opens with its content, the agents are still
    there, and they finish when answered."""
    gh = tmp_path / "gh"  # a branch with no pull request and no checks, never the real gh
    gh.write_text(
        "#!/bin/sh\n"
        'case "$1 $2" in\n'
        "'pr view') echo 'no pull requests found for branch main' >&2; exit 1;;\n"
        "'repo view') echo https://github.com/example/repo;;\n"
        "api*) echo '[]';;\n"
        "esac\n"
    )
    gh.chmod(0o700)
    world = make_world(FAKE_AGENT_SCENARIO="basic", PEPO_GH_BIN=str(gh))
    repo = world.make_repo()
    project = world.call("project.add", dict(path=str(repo)))
    (repo / "sample.txt").write_text("change in the main checkout\n")
    agents = []
    for name in ("alpha", "beta"):
        wt = world.call(
            "worktree.create", dict(project_id=project["id"], name=name, run_setup=False)
        )
        agents.append(
            world.cli_json(
                "agent", "launch", "--worktree", wt["id"], "--agent", "fake", "--json", "run tests"
            )
        )
    ids = {a["id"] for a in agents}
    wait_for(
        lambda: {e["agent_session_id"] for e in world.call("needs_you.list")["entries"]} == ids,
        what="both agents waiting",
    )
    rig = TmuxRig(world, cols=120, rows=34)
    try:
        rig.start()
        rig.run_pepo()
        # each screen is known by words only it shows (the sidebar and the palette show names)
        screens = (
            ("Source Control", "+change in the main checkout"),
            ("Workspace Board", "Left/Right move"),
            ("Workspace Cleanup", "Work in progress"),
            ("Explorer", "s search in files"),
            ("Ports", "c copy URL"),
            ("Checks", "No checks reported."),
        )
        for _ in range(3):
            for name, expected in screens:
                open_tool(rig, name, expected, timeout=15)
                rig.keys("Escape")
                wait_for(lambda text=expected: text not in rig.text(), what=f"{name} closed")
                rig.wait_text("PROJECTS")
        # nothing happened to the agents: both still wait, on screen and in the daemon
        waiting = world.call("needs_you.list")["entries"]
        assert {e["agent_session_id"] for e in waiting} == ids
        for a in agents:
            assert "Allow Bash(echo fake test run)? [y/n]" in world.screen(a["terminal_id"])
            world.cli("terminal", "send", a["terminal_id"], "y", "--enter")
        wait_for(
            lambda: (
                {a["state"] for a in world.call("agent.list", {})["agents"] if a["id"] in ids}
                == {"done"}
            ),
            what="both agents done after the screen switching",
        )
        open_tool(rig, "Workspace Board", "Left/Right move")
        assert "alpha" in rig.text() and "Traceback" not in rig.text()
    finally:
        rig.close()


def test_cli_reaches_the_p4_actions(world):
    """The command line uses the same RPC as the app: reads and forward-moving changes run,
    what destroys or overrides is left to a person in the app."""
    from .harness import CliError

    repo = world.make_repo()
    project = world.call("project.add", dict(path=str(repo)))
    wt = world.call(
        "worktree.create", dict(project_id=project["id"], name="topic", run_setup=False)
    )
    wid = wt["id"]
    path = Path(wt["path"])
    (path / "notes.txt").write_text("alpha\nneedle in here\n")

    def ws(*args, **data):
        extra = ("--data", __import__("json").dumps(data)) if data else ()
        return world.cli_json("workspace", *args, *extra)

    agents = ws("assist", "agents")["agents"]
    assert len(agents) == 15 and agents[-1]["id"] == "custom"
    assert ws("assist", "models", "copilot")["models"][0]["id"] == "auto"
    found = ws("local", "search", wid, query="needle")
    assert [(m["path"], m["line"]) for m in found["matches"]] == [("notes.txt", 2)]
    file = ws("source", "status", wid)["files"][0]
    ws("source", "stage", wid, **file)
    assert world.git(path, "diff", "--cached", "--name-only") == "notes.txt"
    ws("source", "commit", wid, message="add notes")
    assert ws("source", "status", wid)["operation"] == ""
    assert ws("source", "refresh_base", wid)["status"] == "nothing_to_do"
    cols = ws("board", "columns")["columns"]
    assert [c["id"] for c in cols] == ["todo", "in-progress", "in-review", "completed"]
    assert ws("board", "move", ids=[wid], lane="in-review")["count"] == 1
    rows = ws("board", "list", filters=dict(lanes=["in-review"], hide_main=True))["rows"]
    assert [r["id"] for r in rows] == [wid]
    assert ws("board", "preview")["rows"]
    assert ws("board", "run")["trigger"] == "cli"
    assert ws("board", "report")["runs"][0]["trigger"] == "cli"
    assert ws("board", "archived")["rows"] == []
    # a person in the app has to start these
    for refused in (
        ("source", "force_push", wid),
        ("source", "rebase_base", wid),
        ("source", "op_abort", wid),
        ("local", "trash", wid),
        ("board", "column_add"),
        ("board", "unarchive", wid),
    ):
        with pytest.raises(CliError):
            world.cli_json("workspace", *refused)
    assert path.exists()
