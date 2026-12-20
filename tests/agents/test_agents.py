"""Terminal agents end to end: fake-agent on a real PTY, its hooks run the real
`python -m pepo.cli.hook claude`, which talks to a socket server dispatching hook.ingest."""

from __future__ import annotations

import asyncio
import json

import pytest

from pepo.agents.catalog import CATALOG, build_argv
from pepo.agents.hooks import HOOK_EVENTS, claude_settings
from pepo.contracts.rpc import ErrorCode, HookIngestParams, RpcError
from tests.pty.conftest import wait_for

FAST = {"FAKE_AGENT_STEP_MS": "30"}


def statuses(d, sid):
    """list_status after each agent.status push, consecutive duplicates removed."""
    out: list[str] = []
    for e in d.events_of("agent.status"):
        if e["agent"]["id"] == sid and (not out or out[-1] != e["agent"]["list_status"]):
            out.append(e["agent"]["list_status"])
    return out


def row(mgr, sid):
    return mgr.get(sid)


async def launch(mgr, scenario, prompt="run the tests", **kw):
    return await mgr.launch(
        worktree_id="wt_main",
        agent="fake",
        prompt=prompt,
        extra_env={**FAST, "FAKE_AGENT_SCENARIO": scenario},
        **kw,
    )


async def test_basic_permission_flow(env):
    d, mgr, att, _ = env
    a = await launch(mgr, "basic")
    assert a.terminal_id and a.provider_session_id and a.list_status == "idle"
    term = d.service("pty").get(a.terminal_id)
    assert term.kind == "agent" and term.worktree_id == "wt_main"
    argv = term.argv
    assert argv[argv.index("--session-id") + 1] == a.provider_session_id
    assert argv[-2:] == ["--", "run the tests"]
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert set(settings["hooks"]) == set(HOOK_EVENTS) and len(HOOK_EVENTS) == 12

    await wait_for(lambda: row(mgr, a.id).list_status == "permission", timeout=10)
    r = row(mgr, a.id)
    assert r.state == "waiting" and r.last_tool == "Bash"
    assert "echo fake test run" in (r.last_text or "")
    entries = att.entries()
    assert [(e.kind, e.ref, e.agent_session_id) for e in entries] == [("agent", a.id, a.id)]
    assert entries[0].title == "Fake Agent needs permission for Bash"
    assert entries[0].source == "wk-main (fake)"
    assert att.records[-1]["kind"] == "needs_you"

    loop = asyncio.get_running_loop()
    t0 = loop.time()
    await d.service("pty").send(a.terminal_id, b"y\r")
    await wait_for(lambda: row(mgr, a.id).list_status == "done", timeout=5)
    assert loop.time() - t0 < 2.0  # working -> done within 2 s of the answer
    assert statuses(d, a.id) == ["idle", "working", "permission", "working", "done"]
    assert [r["kind"] for r in att.records] == ["needs_you", "done"]
    assert att.records[-1]["subject"] == f"agent:{a.id}"
    assert att.entries() == []
    # the raw events are kept, matched to the session, with Claude's session id
    ev = d.store.conn.execute(
        "SELECT event_name, payload FROM hook_events WHERE agent_session_id=? ORDER BY id",
        (a.id,),
    ).fetchall()
    names = [e["event_name"] for e in ev]
    assert names[:2] == ["SessionStart", "UserPromptSubmit"] and names[-1] == "Stop"
    assert json.loads(ev[0]["payload"])["session_id"] == a.provider_session_id
    transitions = [e["transition"] for e in d.events_of("agent.status") if e["agent"]["id"] == a.id]
    assert [t for t in transitions if t] == ["prompt-submitted", "needs-input", "turn-finished"]


async def test_ask_is_a_question_not_a_permission(env):
    d, mgr, att, _ = env
    a = await launch(mgr, "ask")
    await wait_for(lambda: row(mgr, a.id).state == "waiting", timeout=10)
    await asyncio.sleep(0.3)  # PermissionRequest(AskUserQuestion) follows PreToolUse
    r = row(mgr, a.id)
    assert r.list_status == "waiting" and r.last_text == "Which branch?"
    assert att.entries()[0].title == "Fake Agent has a question"
    await d.service("pty").send(a.terminal_id, b"1\r")
    await wait_for(lambda: row(mgr, a.id).list_status == "done", timeout=5)
    assert statuses(d, a.id) == ["idle", "working", "waiting", "working", "done"]


async def test_interrupt_is_done_without_notification(env):
    d, mgr, att, _ = env
    a = await launch(mgr, "interrupt")
    await wait_for(lambda: row(mgr, a.id).list_status == "interrupted", timeout=10)
    r = row(mgr, a.id)
    assert r.state == "done" and r.last_text == "stopped"
    assert att.records == []
    assert statuses(d, a.id) == ["idle", "working", "interrupted"]


async def test_permission_denied_interrupts(env):
    d, mgr, att, _ = env
    a = await launch(mgr, "basic")
    await wait_for(lambda: row(mgr, a.id).list_status == "permission", timeout=10)
    await d.service("pty").send(a.terminal_id, b"n\r")
    await wait_for(lambda: row(mgr, a.id).list_status == "interrupted", timeout=5)
    assert [r["kind"] for r in att.records] == ["needs_you"]


async def test_stop_failure_is_failed(env):
    d, mgr, att, _ = env
    a = await launch(mgr, "fail")
    await wait_for(lambda: row(mgr, a.id).list_status == "failed", timeout=10)
    assert [r["kind"] for r in att.records] == ["failed"]
    assert "529" in (row(mgr, a.id).last_text or "")


async def test_quick_turn_and_exit(env):
    d, mgr, att, _ = env
    a = await mgr.launch(worktree_id="wt_main", agent="fake", prompt="hi", extra_env={**FAST})
    # agent.stop on a session waiting at its prompt: ended, terminal gone
    await mgr.stop(a.id)
    r = row(mgr, a.id)
    assert r.ended_at is not None
    assert d.service("pty").get(a.terminal_id).status == "exited"
    b = await launch(mgr, "quick")
    await wait_for(lambda: row(mgr, b.id).list_status == "done", timeout=10)
    assert att.records[-1]["kind"] == "done"
    res = await d.invoke("agent.list", {})
    assert [x.id for x in res.agents] == [b.id]
    res = await d.invoke("agent.list", {"include_ended": True})
    assert {x.id for x in res.agents} == {a.id, b.id}


async def test_blocked_trust_prompt(env):
    d, mgr, att, _ = env
    mgr.blocked_after_s = 0.5
    a = await launch(mgr, "trust", prompt="hello")
    await wait_for(lambda: row(mgr, a.id).list_status == "blocked", timeout=5)
    r = row(mgr, a.id)
    assert r.state == "blocked" and "trust" in (r.last_text or "")
    assert att.entries()[0].title == "Fake Agent is blocked"
    assert att.records[-1]["kind"] == "needs_you"
    await d.service("pty").send(a.terminal_id, b"\r")  # trust it
    await wait_for(lambda: row(mgr, a.id).list_status == "done", timeout=10)
    assert statuses(d, a.id) == ["idle", "blocked", "idle", "working", "done"]


async def test_no_blocked_when_session_starts(env):
    d, mgr, att, _ = env
    mgr.blocked_after_s = 0.3
    a = await launch(mgr, "quick")
    await wait_for(lambda: row(mgr, a.id).list_status == "done", timeout=10)
    await asyncio.sleep(0.5)
    assert "blocked" not in statuses(d, a.id)


async def test_done_waits_out_the_quiet_window(env):
    d, mgr, att, _ = env
    mgr.done_quiet_ms = 400
    a = await launch(mgr, "quick")
    await wait_for(lambda: row(mgr, a.id).list_status == "done", timeout=10)
    assert att.records == []
    await wait_for(lambda: att.records, timeout=2)
    assert att.records[0]["kind"] == "done"


async def test_ingest_rules(env):
    d, mgr, att, _ = env
    # unknown session: stored, no state
    res = await d.invoke("hook.ingest", {"source": "claude", "event": {"hook_event_name": "Stop"}})
    assert res.ok and res.state is None
    assert d.store.conn.execute("SELECT count(*) FROM hook_events").fetchone()[0] == 1
    with pytest.raises(RpcError) as e:
        await d.invoke("hook.ingest", {"source": "claude", "event": {}})
    assert e.value.code == ErrorCode.INVALID_PARAMS
    a = await launch(mgr, "basic")
    await wait_for(lambda: row(mgr, a.id).state is not None, timeout=10)
    # found by provider session id alone; another terminal may not report on it
    p = HookIngestParams(
        source="claude",
        event={
            "hook_event_name": "Notification",
            "session_id": a.provider_session_id,
            "notification_type": "idle_prompt",
        },
    )
    with pytest.raises(RpcError) as e:
        mgr.ingest(p, caller="terminal:term_other")
    assert e.value.code == ErrorCode.REFUSED
    mgr.ingest(p, caller=f"terminal:{a.terminal_id}")


async def test_chat_mode_unavailable_and_unknown_agent(env):
    d, mgr, att, _ = env
    with pytest.raises(RpcError) as e:
        await d.invoke("agent.launch", {"worktree_id": "wt_main", "mode": "chat"})
    assert e.value.code == ErrorCode.UNAVAILABLE
    with pytest.raises(RpcError) as e:
        await d.invoke("agent.launch", {"worktree_id": "wt_main", "agent": "nope"})
    assert e.value.code == ErrorCode.INVALID_PARAMS
    with pytest.raises(RpcError) as e:
        await d.invoke("agent.launch", {"worktree_id": "wt_missing", "agent": "fake"})
    assert e.value.code == ErrorCode.NOT_FOUND


def test_claude_argv():
    spec = CATALOG["claude"]
    argv = build_argv(
        spec,
        ["/bin/claude"],
        prompt="  - [ ] fix it  ",
        settings=claude_settings("/py -m pepo.cli.hook claude"),
        provider_session_id="u-1",
        permission_mode="default",
        append_system_prompt="be brief",
    )
    assert argv[0] == "/bin/claude" and argv[1] == "--settings"
    s = json.loads(argv[2])
    assert s["hooks"]["PreToolUse"][0]["matcher"] == "*"
    assert "matcher" not in s["hooks"]["Stop"][0]
    assert s["hooks"]["Interrupt"][0]["hooks"][0]["command"] == "/py -m pepo.cli.hook claude"
    assert argv[3:] == [
        "--session-id",
        "u-1",
        "--permission-mode",
        "default",
        "--append-system-prompt",
        "be brief",
        "--",
        "- [ ] fix it",
    ]
    # no permission mode unless given, no prompt args without a prompt
    argv = build_argv(spec, ["/bin/claude"], prompt=None, settings=None)
    assert argv == ["/bin/claude"]
    codex = build_argv(CATALOG["codex"], ["/bin/codex"], prompt="go")
    assert codex == ["/bin/codex", "--", "go"]


async def test_worker_is_named_by_its_task_not_the_preamble(env):
    """Hands-on check: a bot's worker showed `claude · You are working inside pepo, a ...` in
    the sidebar and the WORKERS dock. Its line is the task's title, else the TASK block's first
    line, from launch and again when the preamble is submitted."""
    from pepo.contracts.ids import now_ms
    from pepo.orchestration.text import build_dispatch_preamble

    d, mgr, _, _ = env
    with d.store.tx() as c:
        c.execute(
            "INSERT INTO runs(id, objective, created_at, updated_at) VALUES ('run_1','x',?,?)",
            (now_ms(), now_ms()),
        )
        for tid, title in (("task_titled", "Fix add in calc"), ("task_bare", None)):
            c.execute(
                "INSERT INTO tasks(id, run_id, title, spec, created_at) VALUES (?,?,?,?,?)",
                (tid, "run_1", title, "spec", now_ms()),
            )
    spec = "\n  Project: repo (calc). Task: fix `add`.\n\nDetails follow."

    def preamble(task_id: str) -> str:
        return build_dispatch_preamble(task_id=task_id, dispatch_id="dsp_1", task_spec=spec)

    for task_id, want in (
        ("task_titled", "Fix add in calc"),
        ("task_bare", "Project: repo (calc). Task: fix `add`."),
        ("task_missing", "Project: repo (calc). Task: fix `add`."),
    ):
        a = await launch(mgr, "trust", prompt=preamble(task_id))  # waits: no hooks of its own
        assert row(mgr, a.id).last_text == want
        mgr.ingest(
            HookIngestParams(
                source="claude",
                event={
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": a.provider_session_id,
                    "prompt": preamble(task_id),
                },
            ),
            caller=f"terminal:{a.terminal_id}",
        )
        r = row(mgr, a.id)
        assert r.list_status == "working" and r.last_text == want
        await mgr.stop(a.id)

    # any other prompt keeps its first line
    a = await launch(mgr, "trust", prompt="fix the flaky test\nmore")
    assert row(mgr, a.id).last_text is None
    mgr.ingest(
        HookIngestParams(
            source="claude",
            event={
                "hook_event_name": "UserPromptSubmit",
                "session_id": a.provider_session_id,
                "prompt": "fix the flaky test\nmore",
            },
        ),
        caller=f"terminal:{a.terminal_id}",
    )
    assert row(mgr, a.id).last_text == "fix the flaky test"
