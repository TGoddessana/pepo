"""Criterion 5: close pepo and open it again. With bots, items, a group, a chat with history,
worktrees and a running terminal agent, `pepo daemon stop` then `pepo daemon start`: everything
durable is still there, the Home Chat continues on the next send (the fake transport resumes the
same provider session), and the terminal agent keeps running in the pty host (pepo.pty.host):
same process, still live, still in Needs you. `pepo daemon stop --all` is the way to end terminals
(tests/e2e/test_terminal_restart.py).
"""

from __future__ import annotations

import os

import pytest

from .harness import PepoE2E, wait_for
from .test_bot_flow import make_bot, say, turns_done


@pytest.fixture
def seeded(make_world) -> dict:
    w = make_world(FAKE_AGENT_SCENARIO="basic")
    repo = w.make_repo()
    prj = w.cli_json("project", "add", str(repo))
    wts = [
        w.cli_json("worktree", "create", "--project", prj["id"], "--name", n, "--json")
        for n in ("alpha", "beta")
    ]
    agent = w.cli_json(
        "agent", "launch", "--worktree", wts[0]["id"], "--agent", "fake", "--json", "go"
    )
    wait_for(
        lambda: any(e["kind"] == "agent" for e in w.call("needs_you.list")["entries"]),
        what="the agent at its permission prompt",
    )
    bot, bc, chat = make_bot(w)
    make_bot(w, "nova")
    say(
        w,
        bc,
        "!bash pepo bot item add --title 'Ship it'",
        "!bash pepo bot item set 1 --status needs-you --ask 'Ship today?' --option yes --option no",
        "!say Asked.",
    )
    turns_done(w, chat, 1)
    g = w.cli_json("bot", "group", "create", "--name", "crew", "--bot", "scout,nova", "--json")
    return {
        "w": w,
        "prj": prj,
        "wts": wts,
        "agent": agent,
        "bot": bot,
        "bc": bc,
        "chat": chat,
        "group": g,
    }


def snapshot(w: PepoE2E, chat: str) -> dict:
    return {
        "projects": [p["id"] for p in w.call("project.list")["projects"]],
        "worktrees": sorted(x["id"] for x in w.call("worktree.list", {})["worktrees"]),
        "bots": sorted(b["name"] for b in w.call("bot.list")["bots"]),
        "items": [
            (i["number"], i["status"], i["title"])
            for i in w.call("bot.item.list", {"bot": "scout"})["items"]
        ],
        "groups": [x["name"] for x in w.call("bot.group.list")["groups"]],
        "history": [
            (e["seq"], e["kind"]) for e in w.call("chat.history", {"chat_id": chat})["events"]
        ],
        "provider": w.call("chat.history", {"chat_id": chat})["chat"]["provider_session_id"],
    }


def test_restart_keeps_state_and_continues_the_chat(seeded):
    w: PepoE2E = seeded["w"]
    chat = seeded["chat"]
    before = snapshot(w, chat)
    assert before["items"] == [(1, "needs_you", "Ship it")]
    assert before["provider"], "the fake transport reported no session id"
    old_tid = seeded["agent"]["terminal_id"]
    old_pid = w.rows("SELECT pid FROM terminals WHERE id=?", old_tid)[0]["pid"]

    w.stop_daemon(keep_terminals=True)
    assert not w.socket.exists() or w.cli("daemon", "status", check=False).returncode == 3
    os.kill(old_pid, 0)  # the agent outlives the daemon (raises if it died)
    w.start_daemon()

    after = snapshot(w, chat)
    assert after == before
    for wt in seeded["wts"]:
        assert (w.root / "workspaces" / "repo" / wt["name"]).is_dir()

    # the terminal of the old daemon is adopted: same process, still running
    terms = {t["id"]: t for t in w.call("terminal.list", {"include_exited": True})["terminals"]}
    assert terms[old_tid]["status"] == "running"
    assert terms[old_tid]["pid"] == old_pid
    assert "Allow Bash" in w.screen(old_tid)

    # the agent session is still live and still needs you, next to the item
    ag = {a["id"]: a for a in w.call("agent.list", {"include_ended": True})["agents"]}
    assert ag[seeded["agent"]["id"]]["ended_at"] is None
    kinds = sorted(e["kind"] for e in w.call("needs_you.list")["entries"])
    assert kinds == ["agent", "item"], kinds

    # the Home Chat continues: same chat, a new turn, same provider session
    detail = w.call("bot.get", {"bot": "scout"})
    assert [c["id"] for c in detail["chats"]] == [seeded["bc"]]
    say(w, seeded["bc"], "!say Back after the restart.")
    ev = turns_done(w, chat, 2)
    texts = [e["data"].get("text") for e in ev if e["kind"] == "assistant_text"]
    assert texts[-1] == "Back after the restart."
    hist = w.call("chat.history", {"chat_id": chat})
    assert hist["chat"]["provider_session_id"] == before["provider"]
    assert [(e["seq"], e["kind"]) for e in hist["events"]][: len(before["history"])] == before[
        "history"
    ]

    # the group still routes
    res = w.cli_json("bot", "group", "post", "--group", "crew", "--text", "@nova hello", "--json")
    nova = next(b for b in w.call("bot.list")["bots"] if b["name"] == "nova")
    assert res["woke"] == [nova["id"]]
