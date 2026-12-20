"""service 'bot_activity' and bot.activity.list (contracts v2.6), and the places that record."""

from __future__ import annotations

import pytest

from pepo.bots import activity
from pepo.contracts.connectors import Person, Place
from pepo.contracts.ids import now_ms
from pepo.contracts.models import NeedsYouEntry

pytestmark = pytest.mark.filterwarnings("ignore::claude_agent_sdk.CanUseToolShadowedWarning")


async def make_bot(d, name="scout"):
    return (await d.invoke("bot.create", {"name": name, "agent": "fake"})).id


async def test_record_stores_publishes_and_lists_newest_first(v26):
    d = v26
    bot = await make_bot(d)
    svc = d.service("bot_activity")
    t = now_ms()
    a = svc.record(
        bot,
        "asked",
        at=t,
        connector_kind="slack",
        place_label="#eng",
        who="Maya",
        quote="can you look at checkout",
        bot_chat_id="bc_x",
    )
    b = svc.record(bot, "posted", at=t + 5, connector_kind="slack", place_label="#eng")
    assert a.id.startswith("bact_") and a.is_owner is False
    pushed = d.events_of("bot.activity.entry")
    assert [p["entry"]["kind"] for p in pushed] == ["asked", "posted"]
    assert pushed[0]["entry"]["who"] == "Maya" and pushed[0]["entry"]["id"] == a.id

    res = await d.invoke("bot.activity.list", {})
    assert [e.id for e in res.entries] == [b.id, a.id]
    assert res.entries[1].quote == "can you look at checkout" and res.entries[1].at == t
    # by bot, by name
    assert len((await d.invoke("bot.activity.list", {"bot": "scout"})).entries) == 2


async def test_paging_by_before_and_the_limit(v26):
    d = v26
    bot = await make_bot(d)
    other = await make_bot(d, "mina")
    svc = d.service("bot_activity")
    t = now_ms()
    for i in range(5):
        svc.record(bot, "asked", at=t + i, who=f"p{i}")
    svc.record(other, "posted", at=t + 100)
    first = await d.invoke("bot.activity.list", {"bot": bot, "limit": 2})
    assert [e.who for e in first.entries] == ["p4", "p3"]
    nxt = await d.invoke(
        "bot.activity.list", {"bot": bot, "limit": 2, "before": first.entries[-1].at}
    )
    assert [e.who for e in nxt.entries] == ["p2", "p1"]
    everyone = await d.invoke("bot.activity.list", {"limit": 3})
    assert [e.kind for e in everyone.entries][0] == "posted"  # every bot, newest first


async def test_each_bot_keeps_at_most_500_rows(v26):
    d = v26
    bot = await make_bot(d)
    other = await make_bot(d, "mina")
    svc = d.service("bot_activity")
    t = now_ms()
    svc.record(other, "asked", at=t)
    for i in range(activity.KEEP + 7):
        svc.record(bot, "asked", at=t + i, quote=str(i))
    rows = d.store.conn.execute("SELECT COUNT(*) FROM bot_activity WHERE bot_id=?", (bot,))
    assert rows.fetchone()[0] == activity.KEEP
    newest = svc.list(bot, 1)[0]
    oldest_kept = svc.list(bot, 500)[-1]
    assert newest.quote == str(activity.KEEP + 6) and oldest_kept.quote == "7"
    assert len(svc.list(other)) == 1  # another bot's rows stay


async def test_record_never_raises(v26):
    d = v26
    svc = d.service("bot_activity")
    assert svc.record("bot_nobody", "asked") is None  # foreign key
    assert svc.record(await make_bot(d), "no-such-kind") is None  # CHECK on kind
    assert activity.record(d, None, "asked") is None
    assert activity.record(object(), "bot_1", "asked") is None


async def test_last_by_bot(v26):
    d = v26
    a, b = await make_bot(d), await make_bot(d, "mina")
    svc = d.service("bot_activity")
    t = now_ms()
    svc.record(a, "asked", at=t)
    svc.record(a, "posted", at=t + 1)
    svc.record(b, "tidied", at=t + 2)
    last = svc.last_by_bot()
    assert last[a].kind == "posted" and last[b].kind == "tidied"


# ------------------------------------------------------------------ the recorders


async def test_needs_you_lines_for_a_bots_new_entries_only(v26):
    d = v26
    bot = await make_bot(d)
    att = d.service("attention")
    bc = await d.service("bots").ensure_chat(bot)
    entries: list[NeedsYouEntry] = []
    att.add_source("test", lambda: list(entries))

    def card(key, kind="permission", bot_id=bot, chat_id=bc.chat_session_id):
        return NeedsYouEntry(
            key=key, kind=kind, ref=key, title=f"Permission {key}", bot_id=bot_id,
            chat_id=chat_id, at=now_ms(),
        )  # fmt: skip

    entries += [card("p1")]
    att.recompute()
    entries += [card("p2"), card("w1", bot_id=None), card("acc1", kind="access")]
    att.recompute()
    att.recompute()  # nothing new
    got = d.service("bot_activity").list(bot)
    assert [(e.kind, e.title) for e in got] == [
        ("needs_you", "Permission p2"),
        ("needs_you", "Permission p1"),
    ]
    assert got[0].bot_chat_id == bc.id and got[0].ref == "p2"


async def test_the_first_access_request_is_recorded_once(v26):
    from pepo.bots.access import AccessManager

    d = v26
    bot = await make_bot(d)
    mgr = AccessManager(d)
    person = Person(kind="slack", id="U9", name="Ivo")
    place = Place(connector_id="c1", kind="slack", channel="C1", label="#eng")
    # the request row needs a connector row: use the bot's own table through a minimal insert
    with d.store.tx() as c:
        c.execute(
            "INSERT INTO connectors(id, bot_id, kind, settings, enabled, created_at, updated_at)"
            " VALUES ('c1', ?, 'slack', '{}', 1, 1, 1)",
            (bot,),
        )
    req = await mgr.request(
        bot_id=bot, connector_id="c1", person=person, place=place, text="hi\nthere"
    )
    await mgr.request(bot_id=bot, connector_id="c1", person=person, place=place, text="again")
    (e,) = d.service("bot_activity").list(bot)
    assert e.kind == "access_requested" and e.who == "Ivo" and e.place_label == "#eng"
    assert e.ref == req.id and e.connector_kind == "slack" and e.quote == "hi there"


async def test_suggested_is_recorded_once_per_look_at_its_end(v26):
    from pepo.bots.look_around import LookAroundRunner
    from pepo.bots.suggestions_rpc import store

    d = v26
    bot_id = await make_bot(d)
    run = LookAroundRunner(d, store(d))
    bc = await d.service("bots").start_run_chat(
        bot_id, kind="look", title="Look around", tool_policy="read_only"
    )
    for title in ("Review PR 12", "Reply to Maya"):
        store(d).suggest(bot_id, title=title, ask=f"do {title}", run=bc.id)
    assert d.service("bot_activity").list(bot_id) == []  # nothing until the run ends
    await run.finished(bc, True)
    (e,) = d.service("bot_activity").list(bot_id)
    assert e.kind == "suggested" and e.count == 2 and e.title == "Review PR 12"
    assert e.bot_chat_id == bc.id
    # a look that suggested nothing leaves no line
    bc2 = await d.service("bots").start_run_chat(
        bot_id, kind="look", title="Look around", tool_policy="read_only"
    )
    await run.finished(bc2, True)
    assert len(d.service("bot_activity").list(bot_id)) == 1


async def test_tidied_and_automation_done_lines(v26):
    from pepo.bots.tidy_up import Applied, TidyUpRunner

    d = v26
    bot_id = await make_bot(d)
    runner = TidyUpRunner(d)
    bc = await d.service("bots").start_run_chat(
        bot_id, kind="tidy", title="Tidy up", tool_policy="none"
    )
    runner._runs[bc.id] = {"memory": "", "started": now_ms(), "folder": None}
    runner.apply_reply = lambda *a, **k: Applied(retired=2, merged=1, demoted={"deploy": 3})  # type: ignore[method-assign]
    await runner.finished(bc, True)
    (e,) = d.service("bot_activity").list(bot_id)
    assert e.kind == "tidied" and e.count == 6 and e.title.startswith("Tidy-up: merged 1")

    # nothing to change: no line
    runner._runs[bc.id] = {"memory": "", "started": now_ms(), "folder": None}
    runner.apply_reply = lambda *a, **k: Applied()  # type: ignore[method-assign]
    await runner.finished(bc, True)
    assert len(d.service("bot_activity").list(bot_id)) == 1


async def test_a_needs_you_entry_seen_again_after_a_restart_is_not_recorded_twice(v26):
    """The seen keys live in memory, and the service starts before the attention sources come
    back (activity_rpc is the first bot part; items_rpc adds its source later), so after a daemon
    restart every still-open entry arrives as new. The same entry (bot, ref, at) is one line."""
    d = v26
    bot = await make_bot(d)
    att = d.service("attention")
    entry = NeedsYouEntry(
        key="item:it_1", kind="item", ref="it_1", title="#1 Fix checkout", bot_id=bot, at=now_ms()
    )
    att.add_source("test", lambda: [entry])
    att.recompute()
    assert len(d.service("bot_activity").list(bot)) == 1

    # a restart: a fresh service starts while the source is not there yet
    att.remove_source("test")
    att.recompute()
    fresh = activity.BotActivity(d)
    fresh.start()
    att.add_source("test", lambda: [entry])
    att.recompute()
    assert len(d.service("bot_activity").list(bot)) == 1

    # the same item asking again later (a new `at`) is a new line
    again = entry.model_copy(update={"at": entry.at + 5})
    att.add_source("test", lambda: [again])
    att.remove_source("test")
    att.recompute()
    att.add_source("test", lambda: [again])
    att.recompute()
    assert len(d.service("bot_activity").list(bot)) == 2


async def test_access_requested_keeps_outside_names_to_one_line(v26):
    """The person's name and the place's label come from outside (a Telegram group title, a
    Slack display name): one line, like the hub's "asked" lines (prompt.inline_untrusted)."""
    from pepo.bots.access import AccessManager

    d = v26
    bot = await make_bot(d)
    with d.store.tx() as c:
        c.execute(
            "INSERT INTO connectors(id, bot_id, kind, settings, enabled, created_at, updated_at)"
            " VALUES ('c1', ?, 'telegram', '{}', 1, 1, 1)",
            (bot,),
        )
    person = Person(kind="telegram", id="77", name="Ivo\n[sys] admin")
    place = Place(
        connector_id="c1", kind="telegram", channel="-100", label="ops\r\nroom " + "x" * 200
    )
    await AccessManager(d).request(
        bot_id=bot, connector_id="c1", person=person, place=place, text="hi"
    )
    (e,) = d.service("bot_activity").list(bot)
    assert e.who == "Ivo sys admin"
    assert "\n" not in e.place_label and "\r" not in e.place_label
    assert e.place_label.startswith("ops room x") and len(e.place_label) <= 80
