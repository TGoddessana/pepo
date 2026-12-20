"""Where a worker runs and with whose permission (docs/07 scene 19), the settings, and a worker
that stands at a startup dialog."""

from __future__ import annotations

import pytest

from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import OrchestrationSettings, RpcError
from pepo.settings import update_settings


def chat(env, cid: str, mode: str, bot_chat: str | None = None) -> str:
    """A chat session, behind bot chat `bot_chat` when given; returns its caller handle."""
    at = now_ms()
    with env.d.store.tx() as c:
        c.execute(
            "INSERT INTO chat_sessions(id, cwd, permission_mode, created_at, updated_at)"
            " VALUES (?,?,?,?,?)",
            (cid, "/", mode, at, at),
        )
        if bot_chat:
            c.execute(
                "INSERT INTO bot_chats(id, bot_id, chat_session_id, kind, created_at)"
                " VALUES (?,?,?,?,?)",
                (bot_chat, "bot_1", cid, "home", at),
            )
    return f"bot-chat:{bot_chat}" if bot_chat else f"chat:{cid}"


async def start(env, caller: str, **kw) -> dict:
    params = {"spec": "x", "agent": "fake", "worktree_id": "wt_a", **kw}
    res = await env.call("orchestration.worker-start", params, caller)
    return env.agents.launched[-1] | {"dispatch": res.dispatch}


@pytest.mark.parametrize("mode", ["default", "bypassPermissions", "acceptEdits", "auto"])
async def test_a_bots_worker_is_a_chat_with_the_bots_permission(env, mode):
    bot = chat(env, "chat_b", mode, "bc_1")
    for asked in (None, "terminal", "chat"):  # "a bot's workers always start as chats"
        w = await start(env, bot, mode=asked)
        assert (w["mode"], w["permission_mode"], w["chat_owner"]) == ("chat", mode, "worker")
    # and so does a worker of that worker, with the same permission
    with env.d.store.tx() as c:
        c.execute("UPDATE chat_sessions SET permission_mode=? WHERE id NOT IN ('chat_b')", (mode,))
    child = await start(env, w["dispatch"].assignee_handle)
    assert (child["mode"], child["permission_mode"]) == ("chat", mode)


async def test_a_terminal_agents_worker_follows_the_setting(env):
    w = await start(env, env.coord_handle)
    assert (w["mode"], w["permission_mode"]) == ("terminal", "bypassPermissions")
    for setting, mode in (
        ("ask", "default"),
        ("accept-edits", "acceptEdits"),
        ("auto", "auto"),
        ("full-access", "bypassPermissions"),
    ):
        update_settings(env.d.paths, {"worker_permission": setting})
        assert (await start(env, env.coord_handle))["permission_mode"] == mode
        assert (await start(env, env.coord_handle, mode="chat"))["permission_mode"] == mode
    update_settings(env.d.paths, {"worker_permission": "own"})
    w = await start(env, env.coord_handle)
    assert "permission_mode" not in w  # no flag: the agent's own configuration
    assert (await start(env, env.coord_handle, mode="chat"))["permission_mode"] == "default"


async def test_a_users_chat(env):
    """Its chat worker inherits; its terminal worker has no chat to inherit from."""
    mine = chat(env, "chat_u", "default")
    assert (await start(env, mine))["permission_mode"] == "bypassPermissions"
    assert (await start(env, mine, mode="chat"))["permission_mode"] == "default"
    for odd in ("plan", "dontAsk"):  # not a mode to hand on
        with env.d.store.tx() as c:
            c.execute("UPDATE chat_sessions SET permission_mode=? WHERE id='chat_u'", (odd,))
        assert (await start(env, mine, mode="chat"))["permission_mode"] == "default"


async def test_lineage_of_retries_follow_ups_and_borrowed_terminals(env):
    bot = chat(env, "chat_b", "default", "bc_1")
    orch = env.orch
    w = await start(env, bot)
    did = w["dispatch"].id
    # whoever retries or follows up a bot's worker
    assert orch.start_mode("owner", None, earlier=did) == "chat"
    assert orch.start_mode("owner", None) == "terminal"
    assert orch.start_mode(env.coord_handle, "terminal", earlier=did) == "chat"
    # a user's terminal that the bot borrowed is in the lineage only while it works for the bot
    with env.d.store.tx() as c:
        c.execute(
            "INSERT INTO dispatch_contexts(id, run_id, task_id, status, creator_handle,"
            " assignee_handle, failure_count, created_at, updated_at)"
            " SELECT 'dsp_t', run_id, task_id, 'dispatched', creator_handle, ?, 0, ?, ?"
            " FROM dispatch_contexts WHERE id=?",
            (env.coord_handle, now_ms(), now_ms(), did),
        )
    assert orch.start_mode(env.coord_handle, None) == "chat"
    with env.d.store.tx() as c:
        c.execute("UPDATE dispatch_contexts SET status='completed'")
    assert orch.start_mode(env.coord_handle, None) == "terminal"
    # a bot's chat worker stays one after it reported
    assert orch.start_mode(w["dispatch"].assignee_handle, None) == "chat"


async def test_an_agent_without_a_chat(env):
    bot = chat(env, "chat_b", "default", "bc_1")
    orch = env.orch
    assert orch.start_mode(bot, None, agent="aider") == "terminal"
    assert "Aider has no structured session" in orch.start_mode_warning(bot, None, agent="aider")
    assert "started a chat instead" in orch.start_mode_warning(bot, "terminal", agent="claude")
    assert orch.start_mode_warning(bot, None, agent="claude") is None
    assert orch.start_mode_warning(env.coord_handle, "terminal", agent="aider") is None
    with pytest.raises(RpcError, match="can't open as a chat"):
        orch.start_mode(env.coord_handle, "chat", agent="aider")


async def test_settings_only_a_person_changes_them(env):
    got = await env.call("settings.get")
    orchestration = {
        k: v for k, v in got.model_dump().items() if k in OrchestrationSettings.model_fields
    }
    assert orchestration == {  # v2.9: settings.get returns every setting; these four are docs/07's
        "worker_permission": "full-access",
        "coordinator_approvals": False,
        "worker_auto_close": True,
        "resume_work_on_restart": True,
    }
    env.d.paths.settings.write_text('{"theme": "x"}')
    for caller, client in (("owner", "cli"), (env.coord_handle, "tui"), ("owner", "test")):
        with pytest.raises(RpcError, match="only a person"):
            await env.call(
                "settings.update", {"coordinator_approvals": True}, caller=caller, client=client
            )
    res = await env.call("settings.update", {"worker_permission": "ask"}, client="tui")
    assert res.worker_permission == "ask" and not res.coordinator_approvals
    assert env.d.events_of("settings.changed")[-1]["settings"]["worker_permission"] == "ask"
    assert '"theme": "x"' in env.d.paths.settings.read_text()
    # a value pepo does not know asks; a broken file is not overwritten
    env.d.paths.settings.write_text('{"worker_permission": "yolo", "coordinator_approvals": 1}')
    got = await env.call("settings.get")
    assert got.worker_permission == "ask" and got.coordinator_approvals is False
    env.d.paths.settings.write_text("{broken")
    with pytest.raises(RpcError, match="was not changed"):
        await env.call("settings.update", {"worker_permission": "ask"}, client="tui")
    assert env.d.paths.settings.read_text() == "{broken"


@pytest.mark.parametrize(
    ("shown", "says"),
    [
        (
            "waiting for you to read Claude's full-access warning: open it once, read it and"
            " accept it",
            "pressing Enter on it would quit the agent",
        ),
        ("waiting for you to trust this folder", "read the question and answer it there"),
        ("waiting on a startup dialog", "open that worker and answer it there"),
    ],
)
async def test_a_worker_at_a_startup_dialog_is_reported_once(env, shown, says):
    w = await start(env, env.coord_handle)
    agent = {"id": "ag_1", "list_status": "blocked", "last_text": shown, "ended_at": None}
    for _ in range(3):
        await env.orch.on_worker_blocked(w["dispatch"].id, agent)
    mail = [m for m in env.messages(env.coord_handle) if m["type"] == "escalation"]
    assert len(mail) == 1
    assert mail[0]["subject"] == "Worker needs a person before it can start"
    assert shown in mail[0]["body"] and says in mail[0]["body"]
    assert env.pty.typed(w["dispatch"].assignee_handle.split(":")[1]) == ""
