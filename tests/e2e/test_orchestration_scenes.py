"""The scenes of docs/07-orchestration.html section 8 that need the whole system: a real daemon, the
real `pepo` CLI run by fake agents (tools/fake-agent in PTYs, pepo.chat.fake for chats). No tokens.
The other scenes are covered next to the code (tests/orchestration/test_v28_*.py, tests/chat,
tests/tui); the table in docs/07 section 8 says which test covers which scene.
"""

from __future__ import annotations

import json
import os
import shlex
import signal

import pytest

from .harness import PepoE2E, wait_for

DONE = "!bash pepo orchestration send --type worker_done --subject {s} --body {b} --outcome {o}"
CLOSE_S = 2.0  # instead of the real 2 minutes


def report(subject: str, body: str = "Did it. Found nothing. Nothing left.", outcome="succeeded"):
    return DONE.format(s=shlex.quote(subject), b=shlex.quote(body), o=outcome)


@pytest.fixture
def w(make_world) -> PepoE2E:
    return make_world(FAKE_AGENT_SCENARIO="run", PEPO_WORKER_AUTO_CLOSE_S=str(CLOSE_S))


class Bot:
    """A bot on the fake chat whose Home Chat the test types scripts into."""

    def __init__(self, w: PepoE2E, name: str = "scout", mode: str = "default") -> None:
        self.w, self.name = w, name
        self.repo = w.cli_json("project", "add", str(w.make_repo(f"repo-{name}")))
        args = ("bot", "create", name, "--agent", "fake", "--permission-mode", mode)
        self.bot = w.cli_json(*args, "--purpose", "Run work.")
        opened = w.cli_json("bot", "chat", "open", "--bot", name)
        self.bc, self.chat = opened["bot_chat"]["id"], opened["chat"]["id"]

    def say(self, *lines: str, wait: bool = True) -> list[dict]:
        """One message to the bot. Mail may wake it in between, so wait for this message's own turn:
        a chat runs its messages in order, one turn each."""
        text = "\n".join(lines)
        self.w.cli("bot", "chat", "send", self.bc, "--text", text)
        if not wait:
            return []

        def done():
            said = [e for e in self.events() if e["kind"] == "user_message"]
            nth = max(i for i, e in enumerate(said) if e["data"]["text"] == text)
            return self._finished() > nth

        try:
            wait_for(done, timeout=30, what="the bot's turn")
        except AssertionError as e:
            raise AssertionError(f"{e}\n{self.w.chat_dump(self.chat)}") from None
        return self.events()

    def events(self) -> list[dict]:
        return self.w.call("chat.history", {"chat_id": self.chat, "limit": 2000})["events"]

    def _finished(self) -> int:
        return sum(e["kind"] == "turn_finished" for e in self.events())

    def start(self, spec: str, *args: str, title: str = "work") -> dict:
        """worker-start from the bot's own chat, in a new worktree unless args name one; returns
        the Dispatch row."""
        before = {d["id"] for d in dispatches(self.w)}
        file = self.w.root / f"spec-{len(before)}.md"  # a spec may have several lines
        file.write_text(spec)
        cmd = ["pepo", "orchestration", "worker-start", "--agent", "fake"]
        cmd += ["--spec-file", str(file), "--task-title", title, *args]
        if "--worktree" not in args:
            cmd += ["--worktree", "new-child", "--repo", self.repo["id"]]
        ev = self.say("!bash " + shlex.join(cmd))
        new = [d for d in dispatches(self.w) if d["id"] not in before]
        assert new, self.w.chat_dump(self.chat) + f"\n{ev[-3:]}"
        return new[0]


def dispatches(w: PepoE2E) -> list[dict]:
    return w.rows(
        "SELECT dc.*, wd.state AS worker_state, wd.keep_open, wd.auto_close_at, wd.closed_at,"
        " wd.terminal_id, wd.chat_session_id, wd.agent_session_id, wd.worktree_id"
        " FROM dispatch_contexts dc LEFT JOIN worker_dispatches wd ON wd.dispatch_id = dc.id"
        " ORDER BY dc.created_at"
    )


def dispatch(w: PepoE2E, did: str) -> dict:
    return next(d for d in dispatches(w) if d["id"] == did)


def task(w: PepoE2E, tid: str) -> dict:
    return w.rows("SELECT * FROM tasks WHERE id=?", tid)[0]


def mail_to(w: PepoE2E, handle: str) -> list[dict]:
    rows = w.rows("SELECT * FROM messages WHERE to_handle=? ORDER BY seq", handle)
    return [{**r, "payload": json.loads(r["payload"] or "{}")} for r in rows]


def permission_cards(w: PepoE2E, chat: str) -> list[dict]:
    rows = w.rows("SELECT * FROM chat_requests WHERE chat_id=? ORDER BY rowid", chat)
    return [{**r, "data": json.loads(r["data"])} for r in rows if r["kind"] == "permission"]


def coordinator(w: PepoE2E, name: str = "alpha") -> tuple[dict, dict, dict]:
    """A terminal agent in its own worktree: (project, worktree, agent session)."""
    prj = w.cli_json("project", "add", str(w.make_repo(f"repo-{name}")))
    wt = w.cli_json("worktree", "create", "--project", prj["id"], "--name", name, "--json")
    args = ("agent", "launch", "--worktree", wt["id"], "--agent", "fake", "--json")
    return prj, wt, w.cli_json(*args, "hello")


def as_agent(w: PepoE2E, agent: dict) -> dict[str, str]:
    """The env a command run by that terminal agent has."""
    row = w.rows("SELECT * FROM agent_sessions WHERE id=?", agent["id"])[0]
    return {
        "PEPO_CALLER": f"terminal:{row['terminal_id']}",
        "PEPO_CALLER_TOKEN": row["caller_token"],
        "PEPO_WORKTREE_ID": row["worktree_id"],
    }


# ------------------------------------------------------------------ scene 1


def test_scene_01_success_failure_and_a_question(w):
    bot = Bot(w)
    a = bot.start(report("login done"), "--name", "wk-login", title="login")
    b = bot.start(
        report("no access", "Tried. No access to the repo. All of it.", "failed"),
        "--name",
        "wk-search",
        title="search",
    )
    c = bot.start(
        "!bash pepo orchestration ask --question 'Stripe or Toss?' --options Stripe,Toss",
        "--name",
        "wk-pay",
        title="payment",
    )
    wait_for(lambda: task(w, a["task_id"])["status"] == "completed", what="A completed")
    wait_for(lambda: task(w, b["task_id"])["status"] == "failed", what="B failed")
    assert dispatch(w, b["id"])["failure_count"] == 0
    bot_mail = lambda: mail_to(w, f"bot-chat:{bot.bc}")  # noqa: E731
    q = wait_for(
        lambda: [m for m in bot_mail() if m["type"] == "question"], what="the worker's question"
    )[0]
    assert q["subject"] == "Stripe or Toss?"
    assert task(w, c["task_id"])["status"] == "dispatched"
    # the answer carries the worker's next script: it goes on and finishes
    answer = "Toss\n" + report("paid with Toss")
    (w.root / "answer.md").write_text(answer)
    bot.say(f"!bash pepo orchestration reply --id {q['id']} --body-file {w.root / 'answer.md'}")
    wait_for(lambda: task(w, c["task_id"])["status"] == "completed", what="C completed")
    # every result woke the bot, each as its own message
    woke = [e["data"]["text"] for e in bot.events() if e["kind"] == "user_message"]
    for subject in ("login done", "no access", "paid with Toss"):
        assert any(subject in t for t in woke), w.chat_dump(bot.chat)
    # no card: a worker's plain pepo commands run on their own in an asking bot's worker
    for d in dispatches(w):
        assert d["chat_session_id"], "a bot's worker is a chat"
        assert permission_cards(w, d["chat_session_id"]) == []


# ------------------------------------------------------------------ scene 2


def test_scene_02_three_exits_break_the_circuit_and_reopening_starts_at_zero(w):
    _prj, wt, coord = coordinator(w)
    env = as_agent(w, coord)

    def start(*args: str, check: bool = True):
        return w.cli(
            *("orchestration", "worker-start", "--agent", "fake", "--json"),
            *args,
            env=env,
            check=check,
        )

    def crash(did: str) -> None:
        pid = wait_for(
            lambda: w.rows(
                "SELECT t.pid FROM terminals t JOIN worker_dispatches wd ON wd.terminal_id=t.id"
                " WHERE wd.dispatch_id=? AND t.pid IS NOT NULL",
                did,
            ),
            what="the worker's process",
        )[0]["pid"]
        os.kill(pid, signal.SIGKILL)
        wait_for(lambda: dispatch(w, did)["status"] in ("failed", "circuit_broken"), what="its end")

    start("--spec", "crash please", "--worktree", "current")
    first = dispatches(w)[-1]
    crash(first["id"])
    assert task(w, first["task_id"])["status"] == "ready"
    assert dispatch(w, first["id"])["failure_count"] == 1
    prev = first["id"]
    for n in (2, 3):
        start("--task", first["task_id"], "--retry-of", prev)
        prev = dispatches(w)[-1]["id"]
        assert dispatch(w, prev)["worktree_id"] == wt["id"]  # the retried worker's workspace
        crash(prev)
        assert dispatch(w, prev)["failure_count"] == n
    assert task(w, first["task_id"])["status"] == "failed"
    assert dispatch(w, prev)["status"] == "circuit_broken"
    r = start("--task", first["task_id"], "--retry-of", prev, check=False)
    assert r.returncode != 0 and len(dispatches(w)) == 3, r.stdout + r.stderr
    w.cli("orchestration", "task-update", "--id", first["task_id"], "--status", "ready", env=env)
    start("--task", first["task_id"], "--worktree", "current")
    assert dispatches(w)[-1]["failure_count"] == 0


# ------------------------------------------------------------------ scenes 4, 5, 6


def test_scenes_04_05_06_auto_close_keep_open_and_reopen(w):
    bot = Bot(w)
    d = bot.start(report("first"), "--name", "wk-one")
    wait_for(lambda: dispatch(w, d["id"])["auto_close_at"], what="the close clock")
    wait_for(lambda: dispatch(w, d["id"])["closed_at"], timeout=20, what="the auto close")
    path = w.rows("SELECT path FROM worktrees WHERE id=?", d["worktree_id"])[0]["path"]
    assert os.path.isdir(path), "the worktree stays"

    # a person's terminal agent starting in a NEW worktree: kept open
    _prj, _wt, coord = coordinator(w)
    env = as_agent(w, coord)
    args = ("orchestration", "worker-start", "--worktree", "new-child", "--agent", "fake", "--json")
    w.cli(*args, "--spec", report("kept"), "--name", "wk-two", env=env)
    kept = dispatches(w)[-1]
    wait_for(lambda: dispatch(w, kept["id"])["status"] == "completed", what="the kept worker")
    assert dispatch(w, kept["id"])["keep_open"] == 1
    assert dispatch(w, kept["id"])["auto_close_at"] is None

    # the same agent in its own worktree: closes; then send reopens it in its conversation
    w.cli(*args, "--spec", report("closes"), "--worktree", "current", env=env)
    c = dispatches(w)[-1]
    wait_for(lambda: dispatch(w, c["id"])["closed_at"], timeout=20, what="the terminal's close")
    old_terminal = dispatch(w, c["id"])["terminal_id"]
    (w.root / "again.md").write_text(report("again"))
    send = ("orchestration", "send", "--to", f"dispatch:{c['id']}", "--subject", "One more")
    w.cli(*send, "--body-file", str(w.root / "again.md"), env=env)
    f = dispatches(w)[-1]
    assert f["follow_up_of"] == c["id"] and f["task_id"] != c["task_id"]
    assert f["terminal_id"] != old_terminal
    wait_for(lambda: dispatch(w, f["id"])["status"] == "completed", what="the follow-up")
    starts = w.rows(
        "SELECT payload FROM hook_events WHERE event_name='SessionStart' AND terminal_id=?",
        f["terminal_id"],
    )
    assert json.loads(starts[0]["payload"])["source"] == "resume"
    assert task(w, c["task_id"])["status"] == "completed"


# ------------------------------------------------------------------ scene 8


def test_scene_08_interrupt_keeps_the_mail_of_a_busy_chat_worker(w):
    bot = Bot(w)
    d = bot.start("!sleep 30\n!say never", "--name", "wk-busy")
    chat = dispatch(w, d["id"])["chat_session_id"]
    wait_for(
        lambda: w.call("chat.history", {"chat_id": chat})["chat"]["status"] == "working",
        what="the worker to be busy",
    )
    to = f"dispatch:{d['id']}"
    bot.say(
        f"!bash pepo orchestration send --to {to} --subject one --body first",
        f"!bash pepo orchestration send --to {to} --subject two --body second",
        f"!bash pepo orchestration send --to {to} --interrupt --subject three --body third",
    )

    def seen():
        ev = w.call("chat.history", {"chat_id": chat})["events"]
        replies = " ".join(e["data"].get("text", "") for e in ev if e["kind"] == "assistant_text")
        return all(f"Subject: {s}" in replies for s in ("one", "two", "three"))

    wait_for(seen, timeout=15, what="three echoed messages")
    ev = w.call("chat.history", {"chat_id": chat})["events"]
    finished = [e["data"]["outcome"] for e in ev if e["kind"] == "turn_finished"]
    assert finished[0] == "cancellation" and finished[1:4] == ["success"] * 3
    assert not any(e["kind"] == "system" and e["data"].get("dropped") for e in ev)


# ------------------------------------------------------------------ scenes 10, 12, 19


def test_scene_10_approve_is_off_also_without_a_token(w):
    bot = Bot(w)
    d = bot.start("!bash touch made-by-worker\n" + report("made it"), "--name", "wk-ask")
    chat = dispatch(w, d["id"])["chat_session_id"]
    wait_for(lambda: permission_cards(w, chat), what="the worker's card")
    apr = wait_for(lambda: w.rows("SELECT * FROM worker_approvals"), what="the approval row")[0]
    told = wait_for(
        lambda: [m for m in mail_to(w, f"bot-chat:{bot.bc}") if apr["id"] in (m["body"] or "")],
        what="the coordinator's mail",
    )[0]
    assert "orchestration deny" in told["body"] and "orchestration approve" not in told["body"]
    answer = ("--dispatch", d["id"], "--prompt", apr["id"], "--reason", "only build files")
    r = w.cli("orchestration", "approve", *answer, check=False)  # no caller, no token
    assert r.returncode != 0 and permission_cards(w, chat)[0]["status"] == "open"
    token = w.rows("SELECT caller_token FROM chat_sessions WHERE id=?", bot.chat)[0]
    as_bot = {"PEPO_CALLER": f"bot-chat:{bot.bc}", "PEPO_CALLER_TOKEN": token["caller_token"]}
    r = w.cli("orchestration", "approve", *answer, env=as_bot, check=False)
    assert r.returncode != 0 and permission_cards(w, chat)[0]["status"] == "open"
    w.cli("orchestration", "deny", *answer, env=as_bot)
    wait_for(lambda: permission_cards(w, chat)[0]["status"] != "open", what="the card to close")
    row = w.rows("SELECT * FROM worker_approvals WHERE id=?", apr["id"])[0]
    assert (row["state"], row["closed_by"], row["decision"]) == ("answered", "coordinator", "deny")
    # the worker carries on after a deny and still reports
    wait_for(lambda: dispatch(w, d["id"])["status"] == "completed", what="the worker's report")
    path = w.rows("SELECT path FROM worktrees WHERE id=?", d["worktree_id"])[0]["path"]
    assert not os.path.exists(os.path.join(path, "made-by-worker"))


def test_scene_12_which_pepo_commands_ask(w):
    bot = Bot(w)
    bot.say("!bash pepo orchestration worker-list")
    assert permission_cards(w, bot.chat) == []
    for n, cmd in enumerate(
        (
            "pepo terminal send term_x --text y",
            "pepo orchestration reset --all",
            "pepo orchestration --help; pepo orchestration approve",
            "pepo agent stop ag_x",
            "pepo orchestration approve --dispatch d --prompt p --reason r",
            "pepo chat respond c r allow_once",
            "pepo rpc system.status",
        ),
        start=1,
    ):
        bot.say(f"!bash {cmd}", wait=False)
        card = wait_for(
            lambda n=n: permission_cards(w, bot.chat)[n - 1 : n], what=f"a card for {cmd}"
        )[0]
        w.call(
            "chat.permission.respond",
            {
                "chat_id": bot.chat,
                "request_id": card["request_id"],
                "decision": {"decision": "deny"},
            },
        )
        wait_for(lambda n=n: bot._finished() >= n + 1, what="the turn to end")


def test_scene_19_whose_permission_a_worker_gets(w):
    modes = {}
    for name, mode in (("asker", "default"), ("boss", "bypassPermissions")):
        d = Bot(w, name, mode).start("!say hi", "--name", f"wk-{name}")
        chat = dispatch(w, d["id"])["chat_session_id"]
        assert chat, f"{name}'s worker is a chat"
        modes[name] = w.rows("SELECT * FROM chat_sessions WHERE id=?", chat)[0]["permission_mode"]
    assert modes == {"asker": "default", "boss": "bypassPermissions"}
    _prj, _wt, coord = coordinator(w)
    args = ("orchestration", "worker-start", "--worktree", "new-child", "--agent", "fake")
    args += ("--spec", "hi", "--json")
    for setting, want in ((None, "bypassPermissions"), ("accept-edits", "acceptEdits")):
        if setting:
            w.write_settings(worker_permission=setting)
        w.cli(*args, env=as_agent(w, coord))
        argv = json.loads(
            w.rows("SELECT argv FROM terminals WHERE id=?", dispatches(w)[-1]["terminal_id"])[0][
                "argv"
            ]
        )
        assert argv[argv.index("--permission-mode") + 1] == want


# ------------------------------------------------------------------ scene 13


def test_scene_13_a_chat_worker_cut_by_a_restart_goes_on(w):
    bot = Bot(w)
    d = bot.start("!sleep 60", "--name", "wk-cut")
    chat = dispatch(w, d["id"])["chat_session_id"]
    wait_for(
        lambda: w.call("chat.history", {"chat_id": chat})["chat"]["status"] == "working",
        what="the worker to be busy",
    )
    w.stop_daemon(keep_terminals=True)
    w.start_daemon()

    def told():
        ev = w.call("chat.history", {"chat_id": chat})["events"]
        cut = next(i for i, e in enumerate(ev) if e["kind"] == "turn_finished")
        resumed = any(e["kind"] == "user_message" for e in ev[cut:])
        mailed = any(
            m["payload"].get("dispatch_id") == d["id"] for m in mail_to(w, f"bot-chat:{bot.bc}")
        )
        return resumed or mailed

    wait_for(told, timeout=20, what="the worker to go on, or its coordinator to be told")


# ------------------------------------------------------------------ scene 17


def test_scene_17_a_worker_without_status_hooks_warns_and_is_never_closed(w):
    """Until v2.12 this was Codex. Codex now reports through its app-server (a chat worker) and
    through per-run hooks (a terminal); the scene holds for an agent with neither, here Aider."""
    bin_dir = w.root / "bin"
    bin_dir.mkdir(exist_ok=True)
    codex = bin_dir / "aider"
    codex.write_text("#!/bin/sh\necho 'codex screen'\nexec sleep 600\n")
    codex.chmod(0o755)
    w.stop_daemon()
    w.env["PATH"] = str(bin_dir) + os.pathsep + w.env["PATH"]
    w.start_daemon()
    _prj, _wt, coord = coordinator(w)
    env = as_agent(w, coord)
    args = ("orchestration", "worker-start", "--agent", "aider", "--worktree", "current")
    out = w.cli(*args, "--spec", "review it", env=env).stdout
    assert "worker-read" in out, out
    d = dispatches(w)[-1]
    shown = w.cli("orchestration", "worker-show", "--dispatch", d["id"], env=env).stdout
    assert "worker-read" in shown, shown
    read = wait_for(
        lambda: (
            (r := w.cli("orchestration", "worker-read", "--dispatch", d["id"], env=env).stdout)
            and "codex screen" in r
            and r
        ),
        what="the codex screen",
    )
    assert read
    # its own report settles the Task; pepo still leaves the process alone
    done = ("--type", "worker_done", "--subject", "ok", "--body", "Read it. Fine. Nothing left.")
    row = w.rows("SELECT * FROM agent_sessions WHERE id=?", d["agent_session_id"])[0]
    as_codex = {
        "PEPO_CALLER": f"terminal:{row['terminal_id']}",
        "PEPO_CALLER_TOKEN": row["caller_token"],
    }
    w.cli("orchestration", "send", *done, "--outcome", "succeeded", env=as_codex)
    d = dispatch(w, d["id"])
    assert d["status"] == "completed" and d["auto_close_at"] is None and d["closed_at"] is None
