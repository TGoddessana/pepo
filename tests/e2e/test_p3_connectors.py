"""P3 end to end: a real `pepo daemon` talks to a fake Slack (tests/fakes/slack.py) over HTTP and a
Socket Mode WebSocket. Bots run on the fake structured-session transport (agent "fake": each
message is a script of !bash / !say lines); the worker is tools/fake-agent. No tokens, no network
beyond 127.0.0.1.

1. A member mentions the bot: a thread bot chat, an item, a worker, `pepo bot reply` and the turn's
   answer land in that Slack thread; a later reply in the thread (no mention) reaches the same chat.
2. Automations: a wait runs at its deadline and posts its result to a Slack channel; after the
   daemon was down, a slot inside the grace runs once and an older one is recorded as missed.
3. Someone not in the bot's people: told to ask the owner, an access request in Needs you, the
   owner approves, the held message reaches the bot and its answer goes to the thread.
4. Restart: an answer Slack refused to take waits in the outbox, survives `pepo daemon stop`, and
   is posted after the daemon starts again.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import shlex
import sqlite3
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from tests.fakes.slack import FakeSlack

from .harness import PepoE2E, wait_for

ACCESS_NOTICE_START = "I only take requests from people my owner added."
WORKER_SPEC = (
    "!bash pepo orchestration send --type worker_done --subject 'rounding fixed'"
    " --body 'Rounded half-even in checkout. Tests green.' --outcome succeeded"
)


class ThreadedSlack:
    """FakeSlack on its own event loop thread, so the synchronous e2e test can drive it."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.fake = FakeSlack()
        self.run(self.fake.start())

    def run(self, coro: Any, timeout: float = 20) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def call(self, fn: Any, *a: Any) -> Any:
        async def go() -> Any:
            return fn(*a)

        return self.run(go())

    def posts(self) -> list[dict[str, Any]]:
        return self.call(lambda: [dict(p) for p in self.fake.posts])

    def wait_post(self, pred: Any, timeout: float = 20) -> dict[str, Any]:
        return self.run(self.fake.wait_post(pred, timeout=timeout), timeout + 5)

    def close(self) -> None:
        self.run(self.fake.stop())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)


@pytest.fixture
def slack() -> Iterator[ThreadedSlack]:
    s = ThreadedSlack()
    yield s
    s.close()


@pytest.fixture
def world(make_world, slack) -> PepoE2E:
    return make_world(
        PEPO_SLACK_API_URL=slack.fake.api_url,
        PEPO_AUTOMATION_TICK_MS="200",
        FAKE_AGENT_SCENARIO="run",
    )


def make_bot(w: PepoE2E, name: str = "scout", members: tuple[str, ...] = ()) -> dict:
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
    for m in members:
        w.cli("bot", "members", "add", m, "--bot", name)
    return bot


def connect_slack(w: PepoE2E, slack: ThreadedSlack, bot: str = "scout") -> str:
    conn = w.cli_json("connectors", "add", "--bot", bot, "--kind", "slack", "--owner-id", "UOWN")
    cid = conn["id"]
    # the RPC the hidden prompt of `pepo connectors set-token` sends
    w.call(
        "connectors.set-token",
        {"connector_id": cid, "key": "bot_token", "value": slack.fake.bot_token},
    )
    w.call(
        "connectors.set-token",
        {"connector_id": cid, "key": "app_token", "value": slack.fake.app_token},
    )
    wait_for(lambda: state(w, cid) == "connected", timeout=20, what="slack connected")
    return cid


def state(w: PepoE2E, cid: str) -> str | None:
    for st in w.call("connectors.list", {})["statuses"]:
        if st["connector_id"] == cid:
            return st["state"]
    return None


def thread_chat(w: PepoE2E, bot_id: str) -> tuple[str, str]:
    """(bot_chat_id, chat_session_id) of the bot's one thread chat."""
    t = wait_for(
        lambda: w.call("connectors.threads", {"bot": bot_id})["threads"], what="a thread chat"
    )
    assert len(t) == 1, t
    bc = t[0]["bot_chat_id"]
    row = w.rows("SELECT chat_session_id FROM bot_chats WHERE id=?", bc)[0]
    return bc, row["chat_session_id"]


def turns_done(w: PepoE2E, chat_id: str, n: int, timeout: float = 20) -> list[dict]:
    def ok():
        ev = w.call("chat.history", {"chat_id": chat_id})["events"]
        return ev if sum(e["kind"] == "turn_finished" for e in ev) >= n else None

    try:
        return wait_for(ok, timeout=timeout, what=f"{n} finished turns")
    except AssertionError as e:
        raise AssertionError(f"{e}\n--- chat log ---\n{w.chat_dump(chat_id)}") from None


def lines(*parts: str) -> str:
    return "\n".join(parts)


# ---------------------------------------------------------------------------------- 1


def test_slack_mention_thread_item_worker_and_replies(world, slack):
    w = world
    repo = w.make_repo()
    prj = w.cli_json("project", "add", str(repo))
    bot = make_bot(w, members=("slack:U123",))
    connect_slack(w, slack)

    root_ts = slack.call(slack.fake.next_ts)
    start = (
        f"!bash pepo orchestration worker-start --worktree new-child --agent fake --repo {prj['id']} --name lobster"
        f" --item 1 --spec {shlex.quote(WORKER_SPEC)}"
    )
    slack.run(
        slack.fake.mention(
            "U123",
            lines(
                "!bash pepo bot item add --title 'Fix checkout rounding'",
                "!" + start[1:],
                "!bash pepo bot reply --text 'Started a worker on it.'",
                "!say On it, I will post here when the PR is up.",
            ),
            channel="C1",
            ts=root_ts,
        )
    )
    bc, chat = thread_chat(w, bot["id"])
    ev = turns_done(w, chat, 1)
    user = [e["data"] for e in ev if e["kind"] == "user_message"][0]
    assert user["author"] == "Maya via Slack"
    assert "Maya (slack:U123) asked via Slack" in user["text"]
    # v2.6: the screen gets her words and where they came from, not pepo's lines for the agent
    assert "[pepo:" not in user["display_text"] and "Fix checkout rounding" in user["display_text"]
    assert user["source"]["kind"] == "slack" and user["source"]["asker_name"] == "Maya"
    assert user["source"]["place_label"] and user["source"]["is_owner"] is False
    results = [e["data"] for e in ev if e["kind"] == "tool_result"]
    assert [r["is_error"] for r in results] == [False, False, False], w.chat_dump(chat)

    interim = slack.wait_post(lambda p: p.get("text") == "Started a worker on it.")
    final = slack.wait_post(lambda p: "post here when the PR is up" in (p.get("text") or ""))
    assert interim["channel"] == final["channel"] == "C1"
    assert interim["thread_ts"] == final["thread_ts"] == root_ts

    # v2.6: each answer that went out is a "posted" event of the chat, and a line of activity
    def posted():
        evs = w.call("chat.history", {"chat_id": chat})["events"]
        got = [e["data"] for e in evs if e["kind"] == "posted"]
        return got if len(got) >= 2 else None

    got = wait_for(posted, what="two posted events")
    assert all(p["ok"] and p["kind"] == "slack" and p["place_label"] for p in got)
    assert {p["origin"] for p in got} >= {"turn_end", "bot_reply"}
    acts = w.call("bot.activity.list", {"bot": "scout"})["entries"]
    kinds = [x["kind"] for x in acts]
    assert "asked" in kinds and "posted" in kinds
    asked = next(x for x in acts if x["kind"] == "asked")
    assert (
        asked["who"] == "Maya" and asked["bot_chat_id"] == bc and asked["connector_kind"] == "slack"
    )
    ov = w.call("bot.overview", {})["bots"][0]
    assert ov["name"] == "scout" and ov["last"]["kind"] in ("posted", "asked")
    assert ov["purpose"] == "Fix checkout bugs in acme/web."
    assert [x["kind"] for x in ov["listens_on"]] == ["slack"]

    it = w.call("bot.item.show", {"number": 1, "bot": "scout"})["item"]
    assert it["chat_id"] == bc and it["chat_kind"] == "thread"
    assert any(link["kind"] == "dispatch" for link in it["links"])

    # the worker reports back by mail: a new turn in the same thread chat
    ev = turns_done(w, chat, 2, timeout=30)
    mails = [e["data"]["text"] for e in ev if e["kind"] == "user_message"]
    assert any("rounding fixed" in m for m in mails[1:]), w.chat_dump(chat)

    # Maya answers in the thread without a mention: same chat, answer goes back to the thread
    slack.run(
        slack.fake.thread_reply(
            "U123",
            lines("!bash pepo bot item done 1 --note 'PR is up.'", "!say Done, PR is up."),
            channel="C1",
            thread_ts=root_ts,
        )
    )
    turns_done(w, chat, 3)
    done = slack.wait_post(lambda p: p.get("text") == "Done, PR is up.")
    assert done["thread_ts"] == root_ts
    assert w.call("bot.item.show", {"number": 1, "bot": "scout"})["item"]["status"] == "done"
    assert len(w.call("connectors.threads", {"bot": bot["id"]})["threads"]) == 1


# ---------------------------------------------------------------------------------- 2


def test_automations_scheduled_wait_and_missed_runs(world, slack):
    w = world
    make_bot(w)
    cid = connect_slack(w, slack)

    # a wait that runs at its deadline, results to a Slack channel
    by = (dt.datetime.now().astimezone() + dt.timedelta(seconds=2)).isoformat(timespec="seconds")
    wait = w.cli_json(
        "automations",
        "create",
        "--bot",
        "scout",
        "--name",
        "Deploy check",
        "--prompt",
        "!say Deploy looks healthy.",
        "--once",
        "--by",
        by,
        "--results-to",
        f"channel:{cid}:C2",
        "--json",
    )
    post = slack.wait_post(lambda p: "Deploy looks healthy." in (p.get("text") or ""), timeout=30)
    assert post["channel"] == "C2"
    # a wait is removed (with its run history, as in orca) once its run finished
    wait_for(
        lambda: all(a["id"] != wait["id"] for a in w.call("automations.list", {})["automations"]),
        what="the wait removed",
    )

    # missed runs: two daily automations whose slot passed while the daemon was down
    now = dt.datetime.now().astimezone().replace(second=0, microsecond=0)
    recent_slot = now - dt.timedelta(minutes=5)  # inside the default 720 min grace: runs once
    old_slot = now - dt.timedelta(hours=3)  # beyond a 30 min grace: recorded as missed
    recent = w.cli_json(
        "automations", "create", "--bot", "scout", "--name", "Morning digest",
        "--prompt", "!say digest", "--trigger", "daily",
        "--time", recent_slot.strftime("%H:%M"), "--json",
    )  # fmt: skip
    old = w.cli_json(
        "automations", "create", "--bot", "scout", "--name", "Weekly sweep",
        "--prompt", "!say sweep", "--trigger", "daily", "--time", old_slot.strftime("%H:%M"),
        "--missed-run-grace-minutes", "30", "--json",
    )  # fmt: skip
    w.stop_daemon()
    now_ms = int(now.timestamp() * 1000)
    day_ago = now_ms - 24 * 3600_000
    db = sqlite3.connect(w.home / "pepo.db")
    with db:
        # as if made yesterday and last scheduled for the slot the daemon slept through
        for a, slot in ((recent, recent_slot), (old, old_slot)):
            db.execute(
                "UPDATE automations SET dtstart=?, created_at=?, next_run_at=? WHERE id=?",
                (day_ago, day_ago, int(slot.timestamp() * 1000), a["id"]),
            )
    db.close()
    w.start_daemon()

    def runs_of(aid: str) -> list[dict]:
        return w.call("automations.runs", {"automation_id": aid})["runs"]

    ran = wait_for(
        lambda: [r for r in runs_of(recent["id"]) if r["status"] == "completed"],
        timeout=30,
        what="the recent missed slot ran",
    )
    assert len(ran) == 1 and ran[0]["result_text"] == "digest"
    missed = wait_for(
        lambda: [r for r in runs_of(old["id"]) if r["status"] == "skipped_missed"],
        timeout=30,
        what="the old slot recorded as missed",
    )
    assert len(missed) == 1
    assert not [r for r in runs_of(old["id"]) if r["status"] == "completed"]
    for a in (recent, old):
        nxt = w.call("automations.show", {"id": a["id"]})["automation"]["next_run_at"]
        assert nxt and nxt > now_ms  # rescheduled to the next 09:00


# ---------------------------------------------------------------------------------- 3


def test_someone_not_listed_asks_owner_approves_and_the_bot_answers(world, slack):
    w = world
    bot = make_bot(w)  # nobody but the owner may ask
    connect_slack(w, slack)

    root_ts = slack.call(slack.fake.next_ts)
    slack.run(slack.fake.mention("U999", "!say Here is the answer.", channel="C1", ts=root_ts))
    notice = slack.wait_post(lambda p: (p.get("text") or "").startswith(ACCESS_NOTICE_START))
    assert notice["user"] == "U999"  # chat.postEphemeral: only they see it
    assert w.call("connectors.threads", {"bot": bot["id"]})["threads"] == []

    req = wait_for(
        lambda: w.call("bot.access.list", {"bot": "scout"})["requests"], what="access request"
    )[0]
    assert req["person"]["id"] == "U999" and req["status"] == "pending"
    entries = w.call("needs_you.list")["entries"]
    assert any(e["kind"] == "access" and e["ref"] == req["id"] for e in entries)

    w.cli("bot", "access", "approve", req["id"])
    members = w.call("bot.get", {"bot": "scout"})["bot"]["members"]
    assert {"kind": "slack", "id": "U999"}.items() <= members[0].items()
    assert not [e for e in w.call("needs_you.list")["entries"] if e["kind"] == "access"]

    answer = slack.wait_post(lambda p: p.get("text") == "Here is the answer.", timeout=30)
    assert answer["thread_ts"] == root_ts and answer["channel"] == "C1"


# ---------------------------------------------------------------------------------- 4


def test_an_answer_waiting_in_the_outbox_is_posted_after_a_restart(world, slack):
    w = world
    bot = make_bot(w, members=("slack:U123",))
    connect_slack(w, slack)
    slack.call(slack.fake.fail, "chat.postMessage", "http_500", 1000)

    root_ts = slack.call(slack.fake.next_ts)
    slack.run(slack.fake.mention("U123", "!say Answer that must not get lost.", ts=root_ts))
    _, chat = thread_chat(w, bot["id"])
    turns_done(w, chat, 1)
    outbox = w.home / "connectors" / "outbox"
    files = wait_for(lambda: list(outbox.glob("*.json")), what="an outbox file")
    assert len(files) == 1
    assert oct(files[0].stat().st_mode & 0o777) == "0o600"
    assert not [p for p in slack.posts() if "must not get lost" in (p.get("text") or "")]

    w.stop_daemon()
    assert files[0].exists()  # still there with the daemon down
    slack.call(lambda: slack.fake._failures.clear())  # Slack takes posts again
    w.start_daemon()

    post = slack.wait_post(lambda p: p.get("text") == "Answer that must not get lost.", timeout=40)
    assert post["thread_ts"] == root_ts
    wait_for(lambda: not list(outbox.glob("*.json")), what="the outbox emptied")
