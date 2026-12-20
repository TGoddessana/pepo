"""bot.item.* handlers on FakeDaemon with real tables, a fake BotService (lane F) and a fake
MailService (lane I): identity, Needs you, Activity, answer delivery and the outbox retry."""

from __future__ import annotations

import asyncio

import pytest

from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.testing import FakeDaemon

from .test_items_support import FakeBots, FakeMail, add_bot, add_chat

SCOUT_HOME = "bot-chat:bc-scout-home"
NOVA_HOME = "bot-chat:bc-nova-home"

ASK = {
    "status": "needs_you",
    "comment": "release/2.3 shipped Tuesday.",
    "ask": {
        "questions": [
            {
                "text": "Which branch should the hotfix target?",
                "options": [
                    {"label": "release/2.3", "recommended": True},
                    {"label": "main", "description": "needs pricing reverted"},
                ],
            },
            {"text": "Tag a patch release?", "options": [{"label": "yes"}, {"label": "no"}]},
        ]
    },
}


@pytest.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setenv("PEPO_NO_NOTIFY", "1")
    d = FakeDaemon.open(tmp_path)
    bots = FakeBots()
    conn = d.store.conn
    scout = add_bot(conn, "scout")
    bots.add(scout, add_chat_model(conn, scout.id))
    nova = add_bot(conn, "nova")
    bots.add(nova, add_chat_model(conn, nova.id))
    side = add_chat(conn, scout.id, "bc-scout-2", "cs-scout-2")
    bots.add(scout, side)
    d.register_service("bots", bots)
    await d.setup_modules("notify", "attention")
    from pepo.bots import items_rpc  # only lane G's part: the fake BotService stays in place

    await items_rpc.setup(d)
    await asyncio.sleep(0)
    yield d, bots
    d.service("items").close()


def add_chat_model(conn, bot_id: str):
    from pepo.contracts.models import BotChat

    row = conn.execute(
        "SELECT * FROM bot_chats WHERE bot_id=? AND kind='home'", (bot_id,)
    ).fetchone()
    return BotChat(
        id=row["id"],
        bot_id=bot_id,
        chat_session_id=row["chat_session_id"],
        kind="home",
        created_at=row["created_at"],
    )


async def needs_you(d: FakeDaemon) -> list[dict]:
    res = await d.invoke("needs_you.list", {})
    return [e.model_dump(mode="json") for e in res.entries]


async def test_bot_adds_asks_and_needs_you_lists_it(env):
    d, bots = env
    item = await d.invoke("bot.item.add", {"title": "Hotfix rounding"}, caller=SCOUT_HOME)
    assert (item.number, item.owner_bot_id, item.chat_id) == (1, "bot-scout", "bc-scout-home")
    assert item.status == "working" and item.owner_name == "scout"
    changed = d.events_of("bot.item.changed")
    assert changed[-1]["item"]["uid"] == item.uid and changed[-1]["event"]["kind"] == "made"
    assert d.events_of("bot.activity")[-1] == {
        "bot_id": "bot-scout",
        "bot_chat_id": "bc-scout-home",
        "status": "working",
        "text": "Hotfix rounding",
    }

    item = await d.invoke("bot.item.set", {"number": 1, **ASK}, caller=SCOUT_HOME)
    assert item.status == "needs_you" and item.ask and len(item.ask.questions) == 2
    (entry,) = await needs_you(d)
    assert entry["kind"] == "item" and entry["ref"] == item.uid and entry["bot_id"] == "bot-scout"
    assert entry["title"] == "#1 Which branch should the hotfix target?"
    assert d.events_of("needs_you.changed")[-1]["count"] == 1
    acts = await d.invoke("activity.list", {"kind": "needs_you"})
    assert [a.subject for a in acts.entries] == [f"item:{item.uid}"]
    assert acts.entries[0].title.startswith("scout needs you · #1 Which branch")
    assert d.events_of("bot.activity")[-1]["status"] == "waiting"
    assert bots.woke == []  # the bot's own chat wrote it: no mail


async def test_owner_answer_delivers_mail_through_wake_and_moves_to_working(env):
    d, bots = env
    await d.invoke("bot.item.add", {"title": "Hotfix rounding"}, caller=SCOUT_HOME)
    asked = await d.invoke("bot.item.set", {"number": 1, **ASK}, caller=SCOUT_HOME)
    item = await d.invoke(
        "bot.item.answer",
        {
            "number": 1,
            "answers": {"Which branch should the hotfix target?": "release/2.3",
                        "Tag a patch release?": ["yes"]},
            "comment": "Ship it today.",
        },
    )  # fmt: skip
    assert item.status == "working" and item.ask is None
    (woke,) = bots.woke
    assert woke["bot_id"] == "bot-scout" and woke["bot_chat_id"] == "bc-scout-home"
    text = woke["text"]
    assert text.startswith('Your owner updated (item 1 "Hotfix rounding")')
    assert f"answered your question e{asked.ask.event_id}" in text
    assert "Which branch should the hotfix target? → release/2.3" in text
    assert "Tag a patch release? → yes" in text and "Ship it today." in text
    assert "carry on with that answer" in text
    owed = d.store.conn.execute("SELECT COUNT(*) FROM bot_item_events WHERE mail='owed'")
    assert owed.fetchone()[0] == 0
    sent = d.store.conn.execute("SELECT COUNT(*) FROM bot_item_events WHERE mail='sent'")
    assert sent.fetchone()[0] == 2  # the answer and its move
    assert await needs_you(d) == []
    show = await d.invoke("bot.item.show", {"number": 1})
    assert [e.kind for e in show.events][-2:] == ["commented", "status"]
    assert show.events[-2].data["picks"]["Tag a patch release?"] == ["yes"]


async def test_answer_goes_through_orchestration_mail_when_present(env):
    d, bots = env
    mail = FakeMail()
    d.register_service("orchestration", mail)
    await d.invoke("bot.item.add", {"title": "Hotfix"}, caller=SCOUT_HOME)
    await d.invoke("bot.item.set", {"number": 1, **ASK}, caller=SCOUT_HOME)
    await d.invoke("bot.item.answer", {"number": 1, "answers": {"Tag a patch release?": "no"}})
    (sent,) = mail.sent
    assert sent["to"] == "bot:scout" and sent["frm"] == "pepo:items" and sent["type"] == "status"
    assert sent["payload"]["bot_chat_id"] == "bc-scout-home"
    assert [b["kind"] for b in sent["payload"]["bot_items"]] == ["commented", "status"]
    assert bots.woke == []


async def test_undelivered_mail_stays_owed_and_is_retried(env):
    d, bots = env
    await d.invoke("bot.item.add", {"title": "Hotfix"}, caller=SCOUT_HOME)
    await d.invoke("bot.item.set", {"number": 1, "status": "needs_you", "comment": "Which?"},
                   caller=SCOUT_HOME)  # fmt: skip
    bots.fail_wake = True  # a paused bot refuses the wake
    item = await d.invoke("bot.item.answer", {"number": 1, "comment": "main"})
    assert item.status == "working"
    q = "SELECT COUNT(*) FROM bot_item_events WHERE mail='owed'"
    assert d.store.conn.execute(q).fetchone()[0] == 2
    bots.fail_wake = False
    assert await d.service("items").deliver_owed() == 1  # what daemon start runs
    assert d.store.conn.execute(q).fetchone()[0] == 0
    assert "answered your question" in bots.woke[0]["text"]


async def test_identity_rules(env):
    d, bots = env
    with pytest.raises(RpcError, match="--bot names the bot"):
        await d.invoke("bot.item.add", {"title": "x"})
    item = await d.invoke("bot.item.add", {"title": "From the owner", "bot": "scout"})
    assert item.chat_id == "bc-scout-home"
    # an item the owner adds is news to the bot
    assert bots.woke[-1]["text"].startswith("New item: From the owner")
    with pytest.raises(RpcError, match="belongs to another bot") as e:
        await d.invoke("bot.item.set", {"number": 1, "title": "mine"}, caller=NOVA_HOME)
    assert e.value.code == ErrorCode.REFUSED and e.value.data == {"item_error": "not_owner"}
    with pytest.raises(RpcError, match="adds items for itself"):
        await d.invoke("bot.item.add", {"title": "x", "bot": "scout"}, caller=NOVA_HOME)
    with pytest.raises(RpcError, match="Only the owner answers"):
        await d.invoke("bot.item.answer", {"number": 1, "comment": "x"}, caller=SCOUT_HOME)
    with pytest.raises(RpcError, match="Only a bot's chat or its owner"):
        await d.invoke("bot.item.add", {"title": "x"}, caller="terminal:t1")
    # a worker links its PR to an open item, and may not edit it
    item = await d.invoke(
        "bot.item.link", {"number": 1, "kind": "pr", "ref": "acme/web#881"}, caller="terminal:t1"
    )
    assert [(ln.kind, ln.ref) for ln in item.links] == [("pr", "acme/web#881")]
    with pytest.raises(RpcError, match="Only item 1's bot"):
        await d.invoke("bot.item.done", {"number": 1}, caller="terminal:t1")
    with pytest.raises(RpcError) as e:
        await d.invoke("bot.item.show", {"number": 9})
    assert e.value.code == ErrorCode.NOT_FOUND
    with pytest.raises(RpcError, match="nova has no item 1"):
        await d.invoke("bot.item.show", {"number": 1, "bot": "nova"})


async def test_show_by_uid_and_add_with_links_wakes_once(env):
    d, bots = env
    item = await d.invoke(
        "bot.item.add",
        {"title": "Review", "bot": "scout", "links": ["pr:acme/web#881", "notes/plan.md"]},
    )
    assert [(ln.kind, ln.ref) for ln in item.links] == [
        ("pr", "acme/web#881"),
        ("file", "notes/plan.md"),
    ]
    assert len(bots.woke) == 1  # one write, one mail
    shown = await d.invoke("bot.item.show", {"uid": item.uid})
    assert shown.item.number == item.number
    with pytest.raises(RpcError) as e:
        await d.invoke("bot.item.show", {"uid": "bot_item_missing"})
    assert e.value.code == ErrorCode.NOT_FOUND
    with pytest.raises(RpcError) as e:
        await d.invoke("bot.item.show", {})
    assert e.value.code == ErrorCode.INVALID_PARAMS


async def test_another_chat_of_the_bot_owes_mail_but_never_wakes_the_item_chat(env):
    """orca: bots-items-mail.ts:109-117,144-146 (isSameBotSelfEcho): a bot's own change from a
    sibling chat is owed to the item's chat but settled without a message or a wake."""
    d, bots = env
    mail = FakeMail()
    d.register_service("orchestration", mail)
    await d.invoke("bot.item.add", {"title": "Hotfix"}, caller=SCOUT_HOME)
    await d.invoke("bot.item.comment", {"number": 1, "text": "PR is up"},
                   caller="bot-chat:bc-scout-2")  # fmt: skip
    assert bots.woke == [] and mail.sent == []
    q = "SELECT mail FROM bot_item_events WHERE kind='commented'"
    assert d.store.conn.execute(q).fetchone()[0] == "sent"
    # the owner's change on the same item still wakes the item's chat
    await d.invoke("bot.item.comment", {"number": 1, "text": "thanks"})
    (sent,) = mail.sent
    assert sent["payload"]["bot_chat_id"] == "bc-scout-home"
    assert "<<<\nthanks\n>>>" in sent["body"]


async def test_list_show_cancel_and_conflict(env):
    d, bots = env
    for t in ("a", "b", "c"):
        await d.invoke("bot.item.add", {"title": t}, caller=SCOUT_HOME)
    await d.invoke("bot.item.add", {"title": "n"}, caller=NOVA_HOME)
    await d.invoke("bot.item.cancel", {"number": 2, "reason": "dup"}, caller=SCOUT_HOME)
    mine = await d.invoke("bot.item.list", {}, caller=SCOUT_HOME)
    assert [i.title for i in mine.items] == ["c", "a"]
    every = await d.invoke("bot.item.list", {"include_closed": True})
    assert sorted(i.title for i in every.items) == ["a", "b", "c", "n"]
    only = await d.invoke("bot.item.list", {"status": ["canceled"], "bot": "scout"})
    assert [i.title for i in only.items] == ["b"]
    with pytest.raises(RpcError, match="Canceling needs a reason"):
        await d.invoke("bot.item.cancel", {"number": 1}, caller=SCOUT_HOME)
    with pytest.raises(RpcError, match="changed since you looked") as e:
        await d.invoke("bot.item.set", {"number": 1, "title": "x", "expected_version": 99},
                       caller=SCOUT_HOME)  # fmt: skip
    assert e.value.code == ErrorCode.CONFLICT
    done = await d.invoke("bot.item.done", {"number": 3, "note": "shipped"}, caller=SCOUT_HOME)
    assert done.status == "done" and done.close_note == "shipped"
    acts = await d.invoke("activity.list", {"kind": "done"})
    assert acts.entries[0].subject == f"item:{done.uid}"


async def test_snooze_from_answer_hides_and_returns(env):
    d, bots = env
    await d.invoke("bot.item.add", {"title": "Hotfix"}, caller=SCOUT_HOME)
    await d.invoke("bot.item.set", {"number": 1, **ASK}, caller=SCOUT_HOME)
    store = d.service("items").store
    until = store.now() + 60_000
    item = await d.invoke("bot.item.answer", {"number": 1, "snooze_until": until})
    assert item.status == "needs_you" and item.snoozed_until == until
    assert await needs_you(d) == []
    item = await d.invoke("bot.item.answer", {"number": 1, "snooze_until": 0})
    assert item.snoozed_until is None
    assert len(await needs_you(d)) == 1
