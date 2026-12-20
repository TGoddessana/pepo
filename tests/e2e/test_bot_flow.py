"""Criterion 3: a bot made with `pepo bot create`, talked to in its Home Chat, tracks an item, asks
its owner (Needs you), gets the answer as a new turn, and finishes the item; it also starts a
worker in a new worktree from its chat and gets the worker's report as mail.

The bot runs on the fake structured-session transport (agent "fake", src/pepo/chat/fake.py): each
Home Chat message is a script of !bash / !say directives, and !bash really runs the `pepo` CLI with
the bot chat's caller identity, the way a Claude bot runs it. The worker is the fake terminal agent
(tools/fake-agent, scenario "run"). No tokens, no network.
"""

from __future__ import annotations

import shlex

import pytest

from .harness import PepoE2E, wait_for

WORKER_SPEC = (
    "!bash pepo orchestration send --type worker_done --subject 'rounding fixed'"
    " --body 'Rounded half-even in checkout. Tests green.' --outcome succeeded"
)


@pytest.fixture
def bot_world(make_world) -> PepoE2E:
    return make_world(FAKE_AGENT_SCENARIO="run")


def make_bot(w: PepoE2E, name: str = "scout") -> tuple[dict, str, str]:
    """`pepo bot create` + Home Chat; returns (bot, bot_chat_id, chat_session_id)."""
    bot = w.cli_json(
        "bot",
        "create",
        name,
        "--agent",
        "fake",
        "--permission-mode",
        "bypassPermissions",
        "--purpose",
        "Fix checkout bugs in acme/web.",
    )
    opened = w.cli_json("bot", "chat", "open", "--bot", name)
    assert opened["bot_chat"]["kind"] == "home"
    return bot, opened["bot_chat"]["id"], opened["chat"]["id"]


def say(w: PepoE2E, bot_chat_id: str, *lines: str) -> None:
    w.cli("bot", "chat", "send", bot_chat_id, "--text", "\n".join(lines))


def turns_done(w: PepoE2E, chat_id: str, n: int, timeout: float = 15) -> list[dict]:
    """Wait until the chat has finished n turns; fail with the chat log otherwise."""

    def ok():
        ev = w.call("chat.history", {"chat_id": chat_id})["events"]
        return ev if sum(e["kind"] == "turn_finished" for e in ev) >= n else None

    try:
        return wait_for(ok, timeout=timeout, what=f"{n} finished turns")
    except AssertionError as e:
        raise AssertionError(f"{e}\n--- chat log ---\n{w.chat_dump(chat_id)}") from None


def tool_results(events: list[dict]) -> list[dict]:
    return [e["data"] for e in events if e["kind"] == "tool_result"]


def item(w: PepoE2E, n: int = 1, bot: str = "scout") -> dict:
    return w.call("bot.item.show", {"number": n, "bot": bot})["item"]


def test_bot_item_ask_answer_done(bot_world):
    w = bot_world
    bot, bc, chat = make_bot(w)
    home = w.home / "bots" / bot["folder"]
    assert (home / "SOUL.md").read_text().startswith("Fix checkout bugs")

    say(
        w,
        bc,
        "!bash pepo bot item add --title 'Fix checkout rounding' --done-means 'tests pass'",
        "!bash pepo bot item set 1 --status needs-you --ask 'Which currency first?'"
        " --option USD --option 'EUR | most orders' --recommended 2",
        "!bash pepo bot reply --text 'I asked you which currency to fix first.'",
        "!say Waiting on you.",
    )
    ev = turns_done(w, chat, 1)
    results = tool_results(ev)
    assert [r["is_error"] for r in results] == [False, False, False], w.chat_dump(chat)
    assert results[0]["text"] == "item 1 · In progress · Fix checkout rounding · Home Chat"
    assert results[1]["text"] == "item 1 · Needs you · Fix checkout rounding · Home Chat"
    notes = [e["data"] for e in ev if e["kind"] == "assistant_text"]
    assert {"text": "I asked you which currency to fix first.", "via": "bot.reply"} in notes

    it = item(w)
    assert it["status"] == "needs_you"
    assert [o["label"] for o in it["ask"]["questions"][0]["options"]] == ["USD", "EUR"]
    entries = w.call("needs_you.list")["entries"]
    mine = [e for e in entries if e["kind"] == "item" and e["ref"] == it["uid"]]
    assert mine and mine[0]["bot_id"] == bot["id"] and mine[0]["chat_id"] == bc
    assert mine[0]["title"] == "#1 Which currency first?"
    assert w.call("bot.get", {"bot": "scout"})["needs_you"] == 1

    # the owner answers from the CLI; the bot gets a new turn carrying the answer
    out = w.cli("bot", "item", "answer", "1", "--bot", "scout", "--answer", "EUR").stdout
    assert out.strip() == "item 1 · In progress · Fix checkout rounding · Home Chat"
    ev = turns_done(w, chat, 2)
    mail = [e["data"]["text"] for e in ev if e["kind"] == "user_message"][-1]
    assert "Which currency first?" in mail or "answered your question" in mail
    assert "EUR" in mail and "moved it to In progress" in mail
    assert item(w)["status"] == "working"
    assert not [e for e in w.call("needs_you.list")["entries"] if e["kind"] == "item"]

    # the bot closes it from its chat
    say(w, bc, "!bash pepo bot item done 1 --note 'Fixed for EUR.'", "!say Done.")
    ev = turns_done(w, chat, 3)
    assert tool_results(ev)[-1]["is_error"] is False, w.chat_dump(chat)
    it = item(w)
    assert it["status"] == "done"
    listed = w.cli("bot", "item", "list", "--bot", "scout", "--all").stdout
    assert "Done" in listed and "Fix checkout rounding" in listed
    done = w.call("activity.list", {"kind": "done"})["entries"]
    assert any("Fix checkout rounding" in e["title"] for e in done)


def start_worker_from_bot(w: PepoE2E) -> tuple[dict, str, str, dict]:
    repo = w.make_repo()
    prj = w.cli_json("project", "add", str(repo))
    bot, bc, chat = make_bot(w)
    cmd = (
        f"pepo orchestration worker-start --worktree new-child --agent fake --repo {prj['id']} --name lobster"
        f" --item 1 --spec {shlex.quote(WORKER_SPEC)}"
    )
    say(
        w,
        bc,
        "!bash pepo bot item add --title 'Fix checkout rounding'",
        "!bash " + cmd,
        "!say Started a worker.",
    )
    ev = turns_done(w, chat, 1)
    assert [r["is_error"] for r in tool_results(ev)] == [False, False], w.chat_dump(chat)
    return bot, bc, chat, prj


def test_bot_starts_worker_and_gets_its_report(bot_world):
    w = bot_world
    bot, bc, chat, prj = start_worker_from_bot(w)

    disp = wait_for(lambda: w.rows("SELECT * FROM dispatch_contexts"), what="a dispatch")[0]
    assert disp["creator_handle"] == f"bot-chat:{bc}"
    work = w.rows("SELECT * FROM bot_work")
    assert len(work) == 1
    assert work[0]["bot_id"] == bot["id"] and work[0]["bot_chat_id"] == bc
    assert work[0]["dispatch_id"] == disp["id"]
    wts = {x["name"]: x for x in w.call("worktree.list", {})["worktrees"]}
    assert "lobster" in wts and wts["lobster"]["project_id"] == prj["id"]
    assert work[0]["worktree_id"] == wts["lobster"]["id"]
    agents = w.call("agent.list", {})["agents"]
    worker = [a for a in agents if a["worktree_id"] == wts["lobster"]["id"]]
    assert len(worker) == 1 and worker[0]["agent"] == "fake"
    assert work[0]["item_uid"] == item(w)["uid"]  # --item 1

    # the worker reports; the mail wakes the bot's Home Chat
    wait_for(lambda: w.rows("SELECT * FROM messages WHERE type='worker_done'"), what="worker_done")
    ev = turns_done(w, chat, 2)
    mail = [e["data"]["text"] for e in ev if e["kind"] == "user_message"][-1]
    assert "Subject: rounding fixed" in mail and "(worker_done)" in mail, mail
    assert "Rounded half-even in checkout." in mail
    wait_for(
        lambda: (
            w.rows("SELECT status FROM dispatch_contexts WHERE id=?", disp["id"])[0]["status"]
            == "completed"
        ),
        what="dispatch completed",
    )


def test_bot_worker_nests_under_the_bot(bot_world):
    w = bot_world
    _bot, _bc, chat, _prj = start_worker_from_bot(w)
    lobster = wait_for(
        lambda: [x for x in w.call("worktree.list", {})["worktrees"] if x["name"] == "lobster"],
        what="the worker worktree",
    )[0]
    worker = wait_for(
        lambda: [
            a for a in w.call("agent.list", {})["agents"] if a["worktree_id"] == lobster["id"]
        ],
        what="the worker agent",
    )[0]
    parents = {chat} | {
        a["id"] for a in w.call("agent.list", {})["agents"] if a["chat_session_id"] == chat
    }
    assert worker["parent_session_id"] in parents, worker


def test_bot_worker_start_with_item_links_the_dispatch(bot_world):
    w = bot_world
    start_worker_from_bot(w)
    disp = wait_for(lambda: w.rows("SELECT * FROM dispatch_contexts"), what="a dispatch")[0]
    links = item(w)["links"]
    assert any(disp["id"] in str(ln) for ln in links), links


def test_bot_permission_answered_by_owner(bot_world):
    """A bot in the default permission mode asks before its Bash runs: the ask is in Needs you
    and the owner answers it with `pepo chat respond`. A single plain `pepo ...` command is the
    exception (pepo.chat.auto_allow), so this one chains a second command."""
    w = bot_world
    w.cli("bot", "create", "guard", "--agent", "fake", "--purpose", "Careful bot.")
    opened = w.cli_json("bot", "chat", "open", "--bot", "guard")
    bc, chat = opened["bot_chat"]["id"], opened["chat"]["id"]
    say(w, bc, "!bash pepo bot reply --text 'allowed and ran' && true", "!say ok")

    def asked():
        return [e for e in w.call("needs_you.list")["entries"] if e["kind"] == "permission"]

    entry = wait_for(asked, what="the bot's permission ask in Needs you")[0]
    req = next(
        e
        for e in w.call("chat.history", {"chat_id": chat})["events"]
        if e["kind"] == "permission_request"
    )
    assert entry["ref"] == req["data"]["request_id"] and entry["chat_id"] == chat
    assert entry["bot_id"] == w.call("bot.get", {"bot": "guard"})["bot"]["id"]
    assert entry["title"] == "Permission · Bash"
    w.cli("chat", "respond", chat, req["data"]["request_id"], "allow_once")
    ev = turns_done(w, chat, 1)
    notes = [e["data"] for e in ev if e["kind"] == "assistant_text"]
    assert {"text": "allowed and ran", "via": "bot.reply"} in notes, w.chat_dump(chat)
    wait_for(lambda: not asked(), what="Needs you cleared")

    # a single plain pepo command runs without asking
    say(w, bc, "!bash pepo bot reply --text 'no card needed'", "!say ok")
    ev = turns_done(w, chat, 2)
    notes = [e["data"] for e in ev if e["kind"] == "assistant_text"]
    assert {"text": "no card needed", "via": "bot.reply"} in notes, w.chat_dump(chat)
    assert sum(e["kind"] == "permission_request" for e in ev) == 1
