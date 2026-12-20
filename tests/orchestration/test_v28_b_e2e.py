"""The life of a worker on real PTYs: a real daemon and fake agents whose Bash tool runs the real
`pepo` CLI. Reports, closes by itself, reopens in its conversation on the next send, takes a third
Task in place, and survives a lost terminal across a daemon restart."""

from __future__ import annotations

import asyncio

from pepo.client import AsyncClient
from pepo.daemon.testing import running_daemon

from .test_e2e import fast_fake, rows, screen, setup_project, wait_for  # noqa: F401

DONE = (
    "!bash pepo orchestration send --type worker_done --subject '{}'"
    " --body 'Did it. Found nothing. Nothing left.' --outcome succeeded"
)


async def follow_up(orch, dispatch_id: str, subject: str):
    plan = orch.plan_follow_up(dispatch_id)
    assert plan is not None and plan.kind == "start"
    return await orch.start_follow_up("owner", plan, subject=subject, body=DONE.format(subject))


async def test_close_send_reopen_and_in_place(tmp_path, fast_fake, monkeypatch):  # noqa: F811
    monkeypatch.setenv("PEPO_WORKER_AUTO_CLOSE_S", "0.3")
    async with running_daemon(tmp_path) as (daemon, sock):
        client = await AsyncClient(socket_path=sock, client="test").connect()
        try:
            wt = await setup_project(client, tmp_path)
            orch = daemon.service("orchestration")
            res = await client.call(
                "orchestration.worker-start",
                {"spec": DONE.format("first"), "agent": "fake", "worktree_id": wt["id"]},
            )
            first = res["dispatch"]["id"]

            def d(did: str):
                return orch.get_dispatch(did)

            await wait_for(lambda: d(first).status == "completed", what="the first report")
            await wait_for(lambda: d(first).release_state == "released", what="the auto close")
            t1 = d(first).terminal_id
            assert rows(daemon, "SELECT status FROM terminals WHERE id=?", t1)[0]["status"] == (
                "exited"
            )
            a1 = rows(daemon, "SELECT * FROM agent_sessions WHERE terminal_id=?", t1)[0]

            orch.auto_close_s = 60.0  # the next one stays to take a third Task in place
            out = await follow_up(orch, first, "second")
            second = out.dispatch.id
            assert out.delivery == "reopened" and out.dispatch.terminal_id != t1
            await wait_for(lambda: d(second).status == "completed", what="the second report")
            a2 = rows(
                daemon, "SELECT * FROM agent_sessions WHERE terminal_id=?", d(second).terminal_id
            )[0]
            assert a2["provider_session_id"] == a1["provider_session_id"]
            start_hook = rows(
                daemon,
                "SELECT payload FROM hook_events WHERE agent_session_id=?"
                " AND event_name='SessionStart'",
                a2["id"],
            )[0]
            assert '"source": "resume"' in start_hook["payload"]
            await wait_for(lambda: d(second).auto_close_at, what="the clock")

            out = await follow_up(orch, second, "third")
            third = out.dispatch.id
            assert out.delivery == "follow_up" and out.dispatch.terminal_id == d(second).terminal_id
            await wait_for(lambda: d(third).status == "completed", what="the third report")
            assert "pepo orchestration send --type worker_done --subject 'third'" in screen(
                daemon, d(third).terminal_id
            )
            assert d(second).auto_close_at is None
            assert [orch.get_task(d(x).task_id).result.split("\n")[0] for x in (first, second)] == [
                "first",
                "second",
            ]
            assert not rows(daemon, "SELECT * FROM messages WHERE type='escalation'")
            assert len(rows(daemon, "SELECT * FROM terminals WHERE status='running'")) == 1
            stopped = await client.call("orchestration.worker-stop", {"dispatch_id": third})
            assert stopped["process_action"] == "none" and "worker-release" in stopped["next"]
            closed = await client.call("orchestration.worker-release", {"dispatch_id": third})
            assert closed["process_action"] == "closed_agent_terminal"
            assert not rows(daemon, "SELECT * FROM terminals WHERE status='running'")
            assert d(third).status == "completed"
        finally:
            await client.close()


async def test_a_worker_whose_terminal_died_with_the_daemon_goes_on(
    tmp_path,
    fast_fake,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setenv("PEPO_PTY_HOST", "0")  # its terminals die with it, as with a reboot
    async with running_daemon(tmp_path) as (daemon, sock):
        client = await AsyncClient(socket_path=sock, client="test").connect()
        wt = await setup_project(client, tmp_path)
        res = await client.call(
            "orchestration.worker-start",
            {"spec": "!bash sleep 30", "agent": "fake", "worktree_id": wt["id"]},
        )
        did, tid = res["dispatch"]["id"], res["dispatch"]["terminal_id"]
        await wait_for(
            lambda: rows(daemon, "SELECT 1 FROM hook_events WHERE event_name='PreToolUse'"),
            what="its turn",
        )
        await client.close()
    async with running_daemon(tmp_path) as (daemon, sock):
        orch = daemon.service("orchestration")
        await wait_for(
            lambda: orch.get_dispatch(did).terminal_id != tid, what="the worker to come back"
        )
        d = orch.get_dispatch(did)
        assert d.status == "dispatched" and d.failure_count == 0
        await wait_for(
            lambda: "pepo restarted, so your previous reply" in screen(daemon, d.terminal_id),
            what="the continue prompt",
        )
        live = rows(daemon, "SELECT * FROM agent_sessions WHERE ended_at IS NULL")
        assert [a["terminal_id"] for a in live] == [d.terminal_id]
        # that turn does nothing here, so the coordinator hears of the silence, once
        await wait_for(
            lambda: rows(daemon, "SELECT * FROM messages WHERE type='escalation'"), what="its stop"
        )
        await asyncio.sleep(0.3)
        stops = rows(daemon, "SELECT subject FROM messages WHERE type='escalation'")
        assert [m["subject"] for m in stops] == ["Worker stopped without reporting"]


async def test_a_chat_worker_cut_by_the_daemon_goes_on(tmp_path, fast_fake):  # noqa: F811
    """docs/07 scene 13, with the real ChatService over the fake Claude transport."""
    async with running_daemon(tmp_path) as (daemon, sock):
        client = await AsyncClient(socket_path=sock, client="test").connect()
        wt = await setup_project(client, tmp_path)
        res = await client.call(
            "orchestration.worker-start",
            {"spec": "!sleep 30", "agent": "fake", "mode": "chat", "worktree_id": wt["id"]},
        )
        did, cid = res["dispatch"]["id"], res["dispatch"]["chat_session_id"]
        await wait_for(
            lambda: rows(
                daemon,
                "SELECT 1 FROM chat_sessions WHERE id=? AND provider_session_id IS NOT NULL",
                cid,
            ),
            what="its session",
        )
        await daemon.service("orchestration").send(
            frm="owner", to=f"dispatch:{did}", subject="also use email login"
        )
        await client.close()
    async with running_daemon(tmp_path) as (daemon, sock):
        orch = daemon.service("orchestration")

        def said() -> str:
            return " ".join(
                r["data"]
                for r in rows(
                    daemon,
                    "SELECT data FROM chat_events WHERE chat_id=? AND kind='assistant_text'",
                    cid,
                )
            )

        await wait_for(lambda: "echo: pepo restarted" in said(), what="the continued turn")
        await wait_for(lambda: "also use email login" in said(), what="the mail it had queued")
        assert orch.get_dispatch(did).status == "dispatched"
        # it closes and goes on in the same chat
        with_task = {"dispatch_id": did, "task_id": orch.get_dispatch(did).task_id}
        await orch.send(
            frm=f"chat:{cid}",
            to="coordinator",
            subject="done",
            type="worker_done",
            payload=with_task,
        )
        await wait_for(lambda: orch.get_dispatch(did).auto_close_at, what="the clock")
        out = await orch.worker_release("owner", did)
        assert (out.state, out.process_action) == ("released", "released_chat")
        sid = orch.get_dispatch(did).agent_session_id
        ended = "SELECT ended_at FROM agent_sessions WHERE id=?"
        assert rows(daemon, ended, sid)[0]["ended_at"]
        again = await follow_up(orch, did, "more")
        assert again.delivery == "reopened" and again.dispatch.chat_session_id == cid
        assert rows(daemon, ended, sid)[0]["ended_at"] is None
        await orch.worker_stop("owner", again.dispatch.id)
