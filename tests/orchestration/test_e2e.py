"""Acceptance (docs/06 "쓸 만함" 4, token-free): a real daemon, real git worktrees, fake agents on
real PTYs whose Bash tool runs the real `pepo` CLI.

  coordinator (fake agent in worktree A) runs `pepo orchestration worker-start`
  -> a worker (fake agent) starts in a new worktree, nested under the coordinator
  -> the worker runs `pepo orchestration send --type worker_done ...`
  -> the coordinator's PTY gets the mail pointer, and its `check` shows the mail.
The same through a chat coordinator using a fake ChatService.
"""

from __future__ import annotations

import asyncio
import shlex
from typing import Any

import pytest

from pepo.client import AsyncClient
from pepo.contracts.rpc import WorkerStartParams
from pepo.contracts.runtime import CallContext, registered_handlers
from pepo.daemon.testing import running_daemon
from tests.git.helpers import isolate_git, make_repo

TIMEOUT = 40.0


async def wait_for(pred, timeout: float = TIMEOUT, step: float = 0.1, what: str = ""):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        v = pred()
        if v:
            return v
        await asyncio.sleep(step)
    raise AssertionError(f"timed out waiting for {what or pred}")


@pytest.fixture
def fast_fake(tmp_path, monkeypatch):
    isolate_git(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_AGENT_SCENARIO", "run")
    monkeypatch.setenv("FAKE_AGENT_STEP_MS", "20")
    monkeypatch.setenv("PEPO_AGENT_BLOCKED_AFTER_S", "-1")
    for k in ("TMUX", "TMUX_PANE"):
        monkeypatch.delenv(k, raising=False)


def screen(daemon, terminal_id: str) -> str:
    return "\n".join(daemon.service("pty").snapshot(terminal_id).lines)


def rows(daemon, sql: str, *args: Any) -> list[dict[str, Any]]:
    return [dict(r) for r in daemon.store.conn.execute(sql, args).fetchall()]


WORKER_SPEC = (
    "!bash pepo orchestration send --type worker_done --subject 'tests pass'"
    " --body 'Ran the suite. All green. Nothing left.' --outcome succeeded"
)


async def setup_project(client: AsyncClient, tmp_path) -> dict[str, Any]:
    repo = make_repo(tmp_path / "repo")
    prj = await client.call("project.add", {"path": str(repo)})
    return await client.call("worktree.create", {"project_id": prj["id"], "name": "alpha"})


async def test_terminal_coordinator_gets_worker_done(tmp_path, fast_fake):
    async with running_daemon(tmp_path) as (daemon, sock):
        client = await AsyncClient(socket_path=sock, client="test").connect()
        try:
            wt_a = await setup_project(client, tmp_path)
            cmd = (
                "!bash pepo orchestration worker-start --worktree new-child --agent fake --name lobster --spec "
                + shlex.quote(WORKER_SPEC)
            )
            coord = await client.call(
                "agent.launch", {"worktree_id": wt_a["id"], "agent": "fake", "prompt": cmd}
            )
            orch = daemon.service("orchestration")

            disp = await wait_for(
                lambda: rows(daemon, "SELECT * FROM dispatch_contexts"), what="a dispatch"
            )
            d = disp[0]
            assert d["creator_handle"] == f"terminal:{coord['terminal_id']}"
            worker = await wait_for(
                lambda: rows(
                    daemon, "SELECT * FROM agent_sessions WHERE parent_session_id=?", coord["id"]
                ),
                what="the worker agent",
            )
            w = worker[0]
            assert w["worktree_id"] != wt_a["id"]
            wt_w = daemon.service("workspace").get_worktree(w["worktree_id"])
            assert wt_w.name == "lobster" and wt_w.project_id == wt_a["project_id"]
            assert wt_w.comment.startswith("worker: ")

            await wait_for(
                lambda: orch.get_dispatch(d["id"]).status == "completed", what="worker_done"
            )
            task = orch.get_task(d["task_id"])
            assert task.status == "completed" and task.result.startswith("tests pass")
            done = rows(daemon, "SELECT * FROM messages WHERE type='worker_done'")[0]
            assert done["from_handle"] == f"terminal:{w['terminal_id']}"
            assert done["to_handle"] == f"terminal:{coord['terminal_id']}"

            # the coordinator's PTY got the pointer line, and its Bash tool ran the check
            await wait_for(
                lambda: "Subject: tests pass" in screen(daemon, coord["terminal_id"]),
                what="the mail on the coordinator's screen",
            )
            text = screen(daemon, coord["terminal_id"])
            assert f"mail: You have 1 orchestration message ({done['id']})" in text
            assert "Run `pepo orchestration check`" in text
            await wait_for(
                lambda: (
                    rows(daemon, "SELECT read FROM messages WHERE id=?", done["id"])[0]["read"] == 1
                ),
                what="the check to consume the mail",
            )
            assert rows(daemon, "SELECT * FROM deliveries")[0]["mailbox_handle"] == (
                f"terminal:{coord['terminal_id']}"
            )
            # no escalation: the worker reported before its turn ended
            await asyncio.sleep(0.5)
            assert not rows(daemon, "SELECT * FROM messages WHERE type='escalation'")
            events = daemon.events_of("orchestration.dispatch")
            assert events[-1]["dispatch"]["status"] == "completed"
        finally:
            await client.close()


async def test_chat_coordinator_gets_worker_done(tmp_path, fast_fake):
    class FakeChat:
        def __init__(self) -> None:
            self.sent: list[tuple[str, str]] = []

        async def send(
            self, chat_id: str, text: str, author: str | None = None, *, display: Any = None
        ) -> None:
            self.sent.append((chat_id, text))

        def on_turn_end(self, cb: Any) -> None:
            pass

    async with running_daemon(tmp_path) as (daemon, sock):
        client = await AsyncClient(socket_path=sock, client="test").connect()
        try:
            wt_a = await setup_project(client, tmp_path)
            chat = FakeChat()
            daemon.replace_service("chat", chat)
            with daemon.store.tx() as c:
                c.execute(
                    "INSERT INTO chat_sessions(id, cwd, created_at, updated_at) VALUES (?,?,1,1)",
                    ("chat_c1", wt_a["path"]),
                )
            handler = registered_handlers()["orchestration.worker-start"]
            res = await handler(
                CallContext(daemon=daemon, caller="chat:chat_c1"),
                WorkerStartParams(spec=WORKER_SPEC, agent="fake"),
            )
            assert res.dispatch.assignee_handle.startswith("terminal:")
            await wait_for(lambda: chat.sent, what="mail in the chat")
            chat_id, body = chat.sent[0]
            assert chat_id == "chat_c1"
            assert "Subject: tests pass" in body and "(worker_done)" in body
            assert "Ran the suite. All green." in body
            orch = daemon.service("orchestration")
            assert orch.get_dispatch(res.dispatch.id).status == "completed"
        finally:
            await client.close()


async def test_cli_round_trip_from_owner(tmp_path, fast_fake):
    """The CLI as the owner: run-create, task-create, task-list, worker-list, inbox."""
    from pepo.cli.main import main

    async with running_daemon(tmp_path) as (daemon, sock):
        client = await AsyncClient(socket_path=sock, client="test").connect()
        try:
            await setup_project(client, tmp_path)

            def cli(*args: str) -> int:
                return main(list(args))

            # the CLI is blocking: run it in a thread while the daemon serves on this loop
            code = await asyncio.to_thread(cli, "orchestration", "run-create", "--objective", "x")
            assert code == 0
            run = rows(daemon, "SELECT * FROM runs")[0]
            assert run["coordinator_handle"] == "owner"
            code = await asyncio.to_thread(
                cli, "orchestration", "task-create", "--spec", "do A", "--task-title", "A"
            )
            assert code == 0
            task = rows(daemon, "SELECT * FROM tasks")[0]
            assert task["run_id"] == run["id"] and task["title"] == "A"
            assert task["status"] == "ready"
            assert await asyncio.to_thread(cli, "orchestration", "task-list", "--ready") == 0
            assert await asyncio.to_thread(cli, "orchestration", "worker-list") == 0
            assert (
                await asyncio.to_thread(
                    cli, "orchestration", "send", "--to", "owner", "--subject", "note"
                )
                == 0
            )
            assert await asyncio.to_thread(cli, "orchestration", "inbox", "--full") == 0
            assert rows(daemon, "SELECT to_handle FROM messages")[0]["to_handle"] == "owner"
        finally:
            await client.close()
