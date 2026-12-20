"""worker-list, worker-show, worker-read (docs/07 section 3), and the prompt reader."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import RpcError
from pepo.orchestration.backends.composer import read_prompt_screen
from pepo.pty.vt import VtState

RULE = "─" * 60


async def start(env, **params):
    params.setdefault("spec", "do it")
    params.setdefault("agent", "fake")
    params.setdefault("keep_open", False)  # a new worktree would keep it open
    return await env.call("orchestration.worker-start", params, caller=env.coord_handle)


def column(env, did, **cols):
    with env.d.store.tx() as c:
        for k, v in cols.items():
            c.execute(f"UPDATE worker_dispatches SET {k}=? WHERE dispatch_id=?", (v, did))


@pytest.mark.parametrize(
    ("inner", "kind", "draft"),
    [
        ("❯ ", "composer", ""),
        ("❯ fix it", "composer", "fix it"),
        ('❯ \x1b[2mTry "fix"\x1b[0m', "composer", ""),
        ("❯ \x1b[7mT\x1b[0;2mry x\x1b[0m", "composer", ""),
        ("❯ one\n  two", "composer", "one\ntwo"),
    ],
)
def test_what_the_user_typed(inner, kind, draft):
    vt = VtState(60, 14, lambda b: None)
    vt.feed(f"● hi\n{RULE}\n{inner}\n{RULE}\n  ? for shortcuts".replace("\n", "\r\n").encode())
    snap = SimpleNamespace(cols=60, rows=14, lines=vt.lines(), ansi=vt.render())
    got = read_prompt_screen(snap)
    assert (got.kind, got.draft) == (kind, draft)


def test_real_claude_screens():
    from tests.orchestration import test_v28_claude_screens as real

    def read(text):
        return read_prompt_screen(SimpleNamespace(lines=text.splitlines()))

    assert read(real.PERMISSION).kind == read(real.FULL_ACCESS_WARNING).kind == "dialog"
    for text in (real.RUNNING, real.FULL_ACCESS_IDLE):
        got = read(text)
        assert (got.kind, got.draft) == ("composer", "")
    trust = [
        "Do you trust the files in this folder?",
        "❯ Yes, proceed",
        "Enter to confirm · Esc to exit",
    ]
    assert read("\n".join(trust)).kind == "dialog"


async def test_terminal_states_and_next(env):
    res = await start(env)
    did = res.dispatch.id
    env.agents.set_state(res.agent_session_id, "working")

    async def show():
        return await env.call("orchestration.worker-show", {"dispatch_id": did})

    v = await show()
    assert (v.terminal_state, v.liveness, v.phase, v.next) == ("active", "live", "working", None)
    env.agents.set_state(res.agent_session_id, "waiting")
    v = await show()
    assert v.waiting.kind == "question" and v.next is None
    lst = await env.call("orchestration.worker-list", {}, caller=env.coord_handle)
    assert lst.workers[0].next == f"pepo orchestration worker-show --dispatch {did}"
    column(env, did, state="succeeded")
    v = await show()
    assert v.terminal_state == "reclaimable"
    column(env, did, auto_close_at=now_ms() + 1000)
    assert (await show()).next is None
    column(env, did, auto_close_at=None, keep_open=1)
    assert (await show()).terminal_state == "retained"
    for state, want in (("pending", "release_pending"), ("unknown", "release_unknown")):
        column(env, did, release_state=state)
        assert (await show()).terminal_state == want


async def test_worker_list_pages_and_the_old_form(env):
    ids = [(await start(env)).dispatch.id for _ in range(5)]
    with env.d.store.tx() as c:
        for n, did in enumerate(ids):
            c.execute("UPDATE dispatch_contexts SET created_at=? WHERE id=?", (1000 + n, did))
    old = await env.call("orchestration.worker-list", {}, caller=env.coord_handle)
    assert [d.id for d in old.dispatches] == ids and old.next_cursor is None
    assert [w.dispatch.id for w in old.workers] == ids and old.scope == "bound"
    seen, cursor = [], None
    while True:
        p = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        page = await env.call("orchestration.worker-list", p, caller=env.coord_handle)
        seen += [d.id for d in page.dispatches]
        cursor = page.next_cursor
        if cursor is None:
            break
    assert seen == ids[::-1]
    column(env, ids[0], keep_open=1)
    r = await env.call(
        "orchestration.worker-list", {"terminal_state": "retained"}, caller=env.coord_handle
    )
    assert [d.id for d in r.dispatches] == [ids[0]]


def record(role, content, **kw):
    return json.dumps({"type": role, "message": {"role": role, "content": content}, **kw}) + "\n"


async def test_transcript_pages_are_pinned_and_readable_after_close(env, tmp_path):
    res = await start(env)
    did, sid = res.dispatch.id, res.agent_session_id
    f = tmp_path / "ses-1.jsonl"
    f.write_text(
        record("user", "go")
        + record("assistant", "side", isSidechain=True)
        + record("assistant", [{"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}])
        + record("user", [{"type": "tool_result", "content": [{"type": "text", "text": "a.py"}]}])
        + record("assistant", [{"type": "text", "text": "token tok-123 printed"}])
    )
    with env.d.store.tx() as c:
        c.execute(
            "UPDATE agent_sessions SET provider_session_id='ses-1', caller_token='tok-123'"
            " WHERE id=?",
            (sid,),
        )
        c.execute(
            "INSERT INTO hook_events(agent_session_id, source, event_name, payload, at)"
            " VALUES (?,'claude','Stop',?,1)",
            (sid, json.dumps({"session_id": "ses-1", "transcript_path": str(f)})),
        )

    async def read(**p):
        return await env.call("orchestration.worker-read", {"dispatch_id": did, **p})

    out = await read(limit=3)
    assert [(e.role, e.tool) for e in out.entries] == [
        ("tool", "Bash"),
        ("tool_result", None),
        ("assistant", None),
    ]
    assert out.limited and out.entries[-1].text == "token [redacted] printed"
    with f.open("a") as fh:
        fh.write(record("assistant", "later") + '{"half')
    env.agents.set_state(sid, "done", ended=True)
    more = await read(cursor=out.cursor)
    assert [e.text for e in more.entries] == ["later"] and more.archived
    assert (await read(cursor=more.cursor)).entries == []
    with pytest.raises(RpcError) as e:
        await read(cursor=out.cursor, source="terminal")
    assert "pinned to transcript" in e.value.message
    f.write_text(record("user", "another file entirely"))
    with pytest.raises(RpcError) as e:
        await read(cursor=more.cursor)
    assert e.value.data["code"] == "source_changed"


async def test_no_transcript_falls_back_to_the_screen(env):
    res = await start(env)
    env.pty.screens[res.dispatch.terminal_id] = ["hello", ""]
    p = {"dispatch_id": res.dispatch.id}
    out = await env.call("orchestration.worker-read", p)
    assert (out.source, out.lines) == ("terminal", ["hello"])
    assert out.fallback_reason == "session_not_reported"
    with pytest.raises(RpcError) as e:
        await env.call("orchestration.worker-read", {**p, "source": "transcript"})
    assert e.value.data["code"] == "transcript_required"


async def test_a_transcript_path_of_another_file_is_never_opened(env, tmp_path):
    res = await start(env)
    secret = tmp_path / "secret.txt"
    secret.write_text("no")
    with env.d.store.tx() as c:
        c.execute(
            "INSERT INTO hook_events(agent_session_id, source, event_name, payload, at)"
            " VALUES (?,'claude','Stop',?,1)",
            (res.agent_session_id, json.dumps({"transcript_path": str(secret)})),
        )
    out = await env.call("orchestration.worker-read", {"dispatch_id": res.dispatch.id})
    assert out.fallback_reason == "session_not_reported"


async def test_chat_worker_is_read_from_its_events(env):
    res = await start(env, mode="chat")
    cid = res.dispatch.chat_session_id
    with env.d.store.tx() as c:
        for n, (kind, data) in enumerate(
            [("user_message", {"text": "go"}), ("assistant_text", {"text": "done"})], 1
        ):
            c.execute(
                "INSERT INTO chat_events(chat_id, seq, kind, data, at) VALUES (?,?,?,?,1)",
                (cid, n, kind, json.dumps(data)),
            )
    out = await env.call("orchestration.worker-read", {"dispatch_id": res.dispatch.id})
    assert [(e.role, e.text) for e in out.entries] == [("user", "go"), ("assistant", "done")]
