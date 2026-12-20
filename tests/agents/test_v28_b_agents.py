"""Agents as orchestration workers: closing and bringing back, the conversation to reopen, launch
flags, and startup dialogs that follow each other."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from pepo.agents.blocked import REASON_TEXT
from pepo.agents.catalog import CATALOG, build_argv
from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import HookIngestParams, RpcError
from pepo.contracts.testing import FakeDaemon


class Pty:
    def __init__(self, d: FakeDaemon) -> None:
        self.d, self.ends, self.lines = d, True, []

    def add_exit_listener(self, fn) -> None:
        self.exited = fn

    async def create(self, *, terminal_id, before_spawn, argv, **kw):
        with self.d.store.tx() as c:
            c.execute(
                "INSERT INTO terminals(id, kind, title, cwd, argv, created_at)"
                " VALUES (?,'agent','t','/','[]',1)",
                (terminal_id,),
            )
            before_spawn(terminal_id)
        self.argv = argv

    async def close(self, terminal_id: str) -> None:
        if self.ends:
            self.exited(terminal_id, 129)

    def snapshot(self, terminal_id: str):
        return SimpleNamespace(lines=self.lines)


@pytest.fixture
async def agents(tmp_path):
    d = FakeDaemon.open(tmp_path)
    d.store.conn.execute("PRAGMA foreign_keys=OFF")
    pty = Pty(d)
    d.register_service("pty", pty)
    where = SimpleNamespace(id="wt", name="w", path=str(tmp_path), is_main=True, archived_at=None)
    d.register_service("workspace", SimpleNamespace(get_worktree=lambda _: where))
    with d.store.tx() as c:
        c.execute("INSERT INTO projects(id, name, path, created_at) VALUES ('p','p','/',1)")
        c.execute(
            "INSERT INTO worktrees(id, project_id, name, path, branch, created_at)"
            " VALUES ('wt','p','w',?,'b',1)",
            (str(tmp_path),),
        )
    await d.setup_modules("agents")
    mgr = d.service("agents")
    mgr.blocked_after_s = -1
    yield mgr, pty, d
    mgr.shutdown()


def hook(mgr, a, name: str, **ev) -> None:
    mgr.ingest(
        HookIngestParams(
            agent_session_id=a.id, source="claude", event={"hook_event_name": name, **ev}
        )
    )


async def test_stop_never_claims_an_exit_it_did_not_see(agents):
    mgr, pty, _ = agents
    a = await mgr.launch(worktree_id="wt", agent="fake", prompt="x")
    pty.ends = False
    with pytest.raises(RpcError, match="did not exit"):
        await mgr.stop(a.id)
    assert mgr.get(a.id).ended_at is None
    pty.ends = True
    hook(mgr, a, "UserPromptSubmit", prompt="x")
    await mgr.stop(a.id)
    row = mgr.get(a.id)
    assert row.ended_at == row.state_at  # its turn was cut


async def test_the_newest_conversation_is_the_one_to_reopen(agents):
    mgr, pty, _ = agents
    a = await mgr.launch(worktree_id="wt", agent="fake", prompt="x")
    first = a.provider_session_id
    hook(mgr, a, "Stop", session_id="side-agent")  # only SessionStart moves it
    assert mgr.get(a.id).provider_session_id == first
    hook(mgr, a, "SessionStart", source="clear", session_id="conv-2")
    assert mgr.get(a.id).provider_session_id == "conv-2"
    await mgr.launch(worktree_id="wt", agent="fake", prompt="go on", resume="conv-2")
    assert pty.argv[pty.argv.index("--resume") + 1] == "conv-2" and "--session-id" not in pty.argv


async def test_a_closed_chat_row_comes_back_with_its_next_turn(agents):
    mgr, _, d = agents
    with d.store.tx() as c:
        c.execute("INSERT INTO chat_sessions(id, cwd, created_at, updated_at) VALUES ('c','/',1,1)")
        c.execute(
            "INSERT INTO agent_sessions(id, agent, mode, worktree_id, chat_session_id, created_at)"
            " VALUES ('a','fake','chat','wt','c',1)"
        )
    mgr.end_chat("a")
    assert mgr.get("a").ended_at and mgr.list() == []

    def event(kind, data):
        d.publish("chat.event", {"event": {"chat_id": "c", "kind": kind, "data": data, "at": 5}})

    event("assistant_text", {"text": "late words"})
    assert mgr.get("a").ended_at
    event("status", {"status": "working"})
    assert mgr.get("a").ended_at is None and mgr.get("a").state == "working"
    mgr.end_chat("a")
    mgr.revive_chat("a")
    assert mgr.get("a").ended_at is None


async def test_a_second_startup_dialog_is_seen_too(agents):
    mgr, pty, _ = agents
    a = await mgr.launch(worktree_id="wt", agent="fake", prompt="x")
    mgr.blocked_recheck_s = 60.0
    pty.lines = ["Do you trust the files in this folder?", "> 1. Yes, proceed"]
    mgr._check_blocked(a.id, now_ms())
    assert mgr.get(a.id).last_text == REASON_TEXT["agent-trust-workspace"]
    assert a.id in mgr._blocked_timers  # it keeps looking until SessionStart
    pty.lines = [
        "WARNING: Claude Code running in Bypass Permissions mode",
        "> 1. No, exit",
        "  2. Yes, I accept",
    ]
    mgr._check_blocked(a.id, 0)
    assert mgr.get(a.id).last_text == REASON_TEXT["agent-bypass-warning"]
    hook(mgr, a, "SessionStart", source="startup")
    assert a.id not in mgr._blocked_timers and mgr.get(a.id).list_status == "idle"


@pytest.mark.parametrize(
    ("mode", "flags"),
    [
        (None, []),
        ("acceptEdits", []),
        ("default", ["-a", "on-request", "-s", "read-only", "-c", "approvals_reviewer=user"]),
        ("auto", ["--approve-for-me"]),
        ("bypassPermissions", ["--dangerously-bypass-approvals-and-sandbox"]),
    ],
)
def test_codex_flags(mode, flags):
    argv = build_argv(
        CATALOG["codex"], ["codex"], prompt="- x", model="m", effort="high", permission_mode=mode
    )
    assert argv == [
        "codex",
        "--model",
        "m",
        "-c",
        "model_reasoning_effort=high",
        *flags,
        "--",
        "- x",
    ]
