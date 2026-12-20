"""The CLI against a real daemon: runs, tasks, gates, dispatch records, and scene 16 (a start whose
answer is lost makes one worker)."""

from __future__ import annotations

import asyncio
import json
import re
import shlex

import pytest

from pepo.cli.main import main
from pepo.cli.orchestration import transport
from pepo.client import AsyncClient
from pepo.daemon.testing import running_daemon

from .test_e2e import fast_fake, rows, setup_project  # noqa: F401


@pytest.fixture
def cli(capsys):
    """The CLI blocks, so it runs in a thread while the daemon serves on this loop."""

    async def call(*words: str) -> tuple[int, str, str]:
        def go() -> int:
            try:
                return main(["orchestration", *words])
            except SystemExit as e:
                return int(e.code or 0)

        code = await asyncio.to_thread(go)
        got = capsys.readouterr()
        return code, got.out.rstrip("\n"), got.err.rstrip("\n")

    return call


def field(out: str, name: str) -> str:
    m = re.search(rf"(?:^|\s){name}=(\S+)", out)
    assert m, f"no {name}= in {out!r}"
    return m.group(1)


async def test_runs_tasks_gates_and_records(tmp_path, fast_fake, cli):  # noqa: F811
    async def ok(*words: str) -> str:
        code, out, err = await cli(*words)
        assert code == 0, (words, out, err)
        return out

    async with running_daemon(tmp_path):
        run = field(await ok("run-create", "--objective", "Login page"), "run")
        assert field(await ok("run-current"), "run") == run
        assert f"run={run} " in await ok("run-list")
        t1 = field(await ok("task-create", "--spec", "first", "--task-title", "One"), "task")
        t2 = field(await ok("task-create", "--spec", "second", "--deps", f'["{t1}"]'), "task")
        assert await ok("task-list", "--ready", "--run", run) == (
            f"run={run}\ntask={t1} status=ready title=One"
        )
        out = await ok(
            *shlex.split(f"gate-create --task {t1} --question Which? --options '[\"a\"]'")
        )
        assert "taskStatus=blocked" in out and "Next: pepo orchestration gate-resolve" in out
        gate = field(out, "gate")
        assert f"gate={gate} task={t1} status=pending" in await ok("gate-list", "--run", run)
        # a blocked Task cannot start; the refusal carries the daemon's next step
        code, out, err = await cli(
            "worker-start", "--worktree", "new-child", "--task", t1, "--agent", "fake"
        )
        assert code == 2 and err.startswith("error: task_not_startable:") and "Next: " in out
        assert "taskStatus=ready" in await ok("gate-resolve", "--id", gate, "--resolution", "a")
        code, _, err = await cli("gate-resolve", "--id", gate, "--resolution", "b")
        assert code == 2 and err.startswith("error: answer_conflict:")
        assert "a" in await ok("dispatch", "--task", t1, "--dry-run")
        await ok("task-update", "--id", t1, "--status", "completed", "--result", "All green.")
        lines = (await ok("run-show", "--id", run)).splitlines()
        assert lines[1] == f'task={t1} status=completed title=One result="All green."'
        assert lines[2] == f"task={t2} status=ready title=second deps={t1}"
        assert "No dispatch context" in await ok("dispatch-show", "--task", t2)
        assert "reset=tasks removed.tasks=2" in re.sub(
            r"removed\.(?!tasks)\S+ ?", "", await ok("reset", "--tasks")
        )


async def test_scene_16_a_lost_start_makes_one_worker(
    tmp_path,
    fast_fake,  # noqa: F811
    cli,
    monkeypatch,
):
    real = transport.rpc
    lose = {"orchestration.worker-start", "orchestration.request-show"}

    def rpc(method, params, timeout):
        """The daemon does the work; its first answer never arrives."""
        res = real(method, params, timeout)
        if method in lose:
            lose.discard(method)
            raise transport.AnswerLost(True, timeout)
        return res

    async with running_daemon(tmp_path) as (daemon, sock):
        client = await AsyncClient(socket_path=sock, client="test").connect()
        try:
            wt = await setup_project(client, tmp_path)
            monkeypatch.setattr(transport, "rpc", rpc)
            words = [
                "worker-start",
                "--worktree",
                "new-child",
                "--repo",
                wt["project_id"],
                "--agent",
                "fake",
                "--spec",
                "hi",
            ]
            code, out, err = await cli(*words)
            assert code == 1 and "outcome_unknown" in err
            query = re.search(r"Run `pepo orchestration (request-show .*?)`", out)
            again = re.search(
                r"run `pepo orchestration (worker-start --worktree new-child .*?)`", out
            )
            assert query and again
            code, shown, _ = await cli(*shlex.split(query.group(1)))
            assert code == 0 and "state=completed method=orchestration.worker-start" in shown
            code, out, _ = await cli(*shlex.split(again.group(1)))
            (d,) = rows(daemon, "SELECT * FROM dispatch_contexts")
            assert code == 0 and field(out, "dispatch") == d["id"]
            assert len(rows(daemon, "SELECT * FROM agent_sessions")) == 1

            # a lost answer whose outcome is on record is printed as if it had arrived
            lose.add("orchestration.worker-start")
            code, out, err = await cli(*words, "--json")
            assert (code, err) == (0, "") and json.loads(out)["result"]["state"] == "ready"
            assert len(rows(daemon, "SELECT * FROM dispatch_contexts")) == 2
        finally:
            await client.close()
