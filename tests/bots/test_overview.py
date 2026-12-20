"""bot.overview (contracts v2.6): state, doing and steps, needs, purpose, listens_on, next_run and
last, for every bot in one call. Also the display of turns pepo starts itself."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from pepo.bots import look_around, overview, tidy_up
from pepo.contracts.connectors import ConnectorConfig
from pepo.contracts.ids import now_ms
from pepo.contracts.models import LookAround, NeedsYouEntry, TidyUp
from tests.chat.conftest import wait_until

pytestmark = pytest.mark.filterwarnings("ignore::claude_agent_sdk.CanUseToolShadowedWarning")

TZ = ZoneInfo("Asia/Seoul")
H = 60 * 60_000


def at(y, mo, d, h, mi=0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=TZ).timestamp() * 1000)


MON = (2026, 12, 14)  # a Monday
FRI = (2026, 12, 18)
SAT = (2026, 12, 12)
LONG_AGO = at(2026, 11, 1, 9)


async def make_bot(d, name="scout"):
    return await d.invoke("bot.create", {"name": name, "agent": "fake"})


async def ov(d, bot=None, now=None):
    res = await d.invoke("bot.overview", {"bot": bot} if bot else {})
    return {b.name: b for b in res.bots}


def set_chat_status(d, chat_session_id, status):
    with d.store.tx() as c:
        c.execute("UPDATE chat_sessions SET status=? WHERE id=?", (status, chat_session_id))


# ------------------------------------------------------------------ state, doing, steps


async def test_every_bot_in_list_order_and_resting_by_default(v26):
    d = v26
    await make_bot(d, "scout")
    await asyncio.sleep(0.01)  # the list is by created_at (ms), then name: two in one ms swap
    await make_bot(d, "mina")
    res = await d.invoke("bot.overview", {})
    assert [b.name for b in res.bots] == ["scout", "mina"] and res.at > 0
    b = res.bots[0]
    assert b.state == "resting" and b.doing is None and b.steps == [] and b.needs is None
    assert b.needs_count == 0 and b.listens_on == [] and b.last is None
    assert list((await ov(d, "mina")).keys()) == ["mina"]


async def test_working_shows_the_turns_last_three_steps(v26):
    d = v26
    bot = await make_bot(d)
    chat = d.service("chat")
    bc = await d.service("bots").ensure_chat(bot.id)
    cs = bc.chat_session_id

    def tool(i, name, inp):
        chat.append_event(
            cs, "tool_use", {"tool_use_id": f"t{i}", "name": name, "input": inp, "summary": name}
        )

    chat.append_event(cs, "turn_started", {})
    tool(0, "Read", {"file_path": "/x/old.py"})  # an earlier turn's step is not shown
    chat.append_event(cs, "turn_finished", {"outcome": "success", "duration_ms": 1})
    chat.append_event(cs, "turn_started", {})
    set_chat_status(d, cs, "working")
    tool(1, "Bash", {"command": "gh pr list", "description": "List open pull requests"})
    chat.append_event(cs, "tool_result", {"tool_use_id": "t1", "is_error": False, "text": "ok"})
    tool(2, "Read", {"file_path": "/repo/src/app.py"})
    chat.append_event(cs, "tool_result", {"tool_use_id": "t2", "is_error": True, "text": "no"})
    tool(3, "Bash", {"command": "rm -rf build"})
    chat.append_event(cs, "permission_request", {"request_id": "t3", "tool_name": "Bash"})
    chat.append_event(cs, "permission_resolved", {"request_id": "t3", "decision": "deny"})
    tool(4, "Grep", {"pattern": "TODO"})

    b = (await ov(d))["scout"]
    assert b.state == "working" and b.since is not None
    assert [(s.label, s.state) for s in b.steps] == [
        ("Read app.py", "failed"),
        ("Ran rm -rf build", "denied"),
        ("Searched for TODO", "doing"),
    ]
    assert b.doing == "Searched for TODO" and b.doing_chat_id == bc.id


async def test_doing_falls_back_to_the_newest_item_in_progress(v26):
    d = v26
    bot = await make_bot(d)
    bc = await d.service("bots").ensure_chat(bot.id)
    t = now_ms()
    with d.store.tx() as c:
        for n, (title, at_) in enumerate([("Old thing", t - 10), ("Fix the retry", t)], 1):
            c.execute(
                "INSERT INTO bot_items(uid, number, owner_bot_id, chat_id, title, status,"
                " last_activity_at, created_at, updated_at) VALUES (?,?,?,?,?,'working',?,?,?)",
                (f"item_{n}", n, bot.id, bc.id, title, at_, t, t),
            )
    set_chat_status(d, bc.chat_session_id, "working")
    b = (await ov(d))["scout"]
    assert b.state == "working" and b.doing == "Fix the retry" and b.steps == []


async def test_needs_you_beats_working_and_paused_beats_both(v26):
    d = v26
    bot = await make_bot(d)
    other = await make_bot(d, "mina")
    bc = await d.service("bots").ensure_chat(bot.id)
    set_chat_status(d, bc.chat_session_id, "working")
    att = d.service("attention")
    t = now_ms()
    entries = [
        NeedsYouEntry(key="p2", kind="permission", ref="p2", title="later", bot_id=bot.id, at=t),
        NeedsYouEntry(key="p1", kind="permission", ref="p1", title="first", bot_id=bot.id, at=t - 9),
        NeedsYouEntry(key="x", kind="question", ref="x", title="not scout's", bot_id=other.id, at=t),
        NeedsYouEntry(key="n", kind="agent", ref="n", title="no bot", at=t),
    ]  # fmt: skip
    att.add_source("test", lambda: entries)
    b = (await ov(d))["scout"]
    assert b.state == "needs_you" and b.needs_count == 2
    assert b.needs.ref == "p1" and b.since == t - 9  # the oldest
    assert (await ov(d))["mina"].needs_count == 1
    await d.invoke("bot.pause", {"bot": bot.id, "paused": True})
    b = (await ov(d))["scout"]
    assert b.state == "paused" and b.next_run is None and b.needs_count == 2


async def test_an_item_in_needs_you_counts(v26):
    d = v26
    bot = await make_bot(d)
    bc = await d.service("bots").ensure_chat(bot.id)
    t = now_ms()
    with d.store.tx() as c:
        c.execute(
            "INSERT INTO bot_items(uid, number, owner_bot_id, chat_id, title, status,"
            " last_activity_at, created_at, updated_at) VALUES ('i1',1,?,?,'Ship it','needs_you',?,?,?)",
            (bot.id, bc.id, t, t, t),
        )
    d.service("attention").changed()  # as every items write does
    b = (await ov(d))["scout"]
    assert b.state == "needs_you" and b.needs.kind == "item" and b.needs.ref == "i1"


# ------------------------------------------------------------------ purpose


def test_purpose_is_the_first_real_sentence_of_the_soul():
    p = overview.purpose_of
    assert p(None, "scout") is None and p("  \n", "scout") is None
    assert p("# scout\n\nDescribe scout here: what it is for, how it talks.\n", "scout") is None
    assert p(
        "# Mina\n\nReviews pull requests you’re asked to review. Lists risks.\n\n## How", "Mina"
    ) == ("Reviews pull requests you're asked to review.")
    assert p("# x\n\n**Watches** the `deploy` channel\nand says so\n", "x") == (
        "Watches the deploy channel and says so"
    )
    long = p("# x\n\n" + "word " * 40, "x")
    assert long is not None and len(long) <= 80 and long.endswith("...")
    assert p("# x\n\n## only headings\n", "x") is None


async def test_purpose_reads_the_bots_soul_file(v26):
    d = v26
    bot = await make_bot(d)
    assert (await ov(d))["scout"].purpose is None  # the seeded starter is not a purpose
    folder = d.service("bots").ctl.folder_path(bot)
    (folder / "SOUL.md").write_text("# scout\n\nWatches the release channel. And more.\n")
    assert (await ov(d))["scout"].purpose == "Watches the release channel."


# ------------------------------------------------------------------ listens on and last


async def test_listens_on_uses_short_labels_and_hub_status(v26):
    d = v26
    bot = await make_bot(d)
    mk = [
        ("github", {"repos": ["acme/poor-code", "acme/web"]}, "poor-code, web"),
        ("slack", {"team_name": "Acme", "channels": ["C0123456789"]}, "Acme"),
        ("slack", {"channels": ["eng", "#ops"]}, "#eng, #ops"),
        ("telegram", {"bot_username": "scout_bot"}, "@scout_bot"),
        ("linear", {"team_keys": ["ENG", "OPS"]}, "ENG, OPS"),
    ]
    for kind, settings, label in mk:
        assert (
            overview.listen_label(
                ConnectorConfig(
                    id="c", bot_id="b", kind=kind, settings=settings, created_at=1, updated_at=1
                )
            )
            == label
        )
    # through the daemon: enabled connectors only, state from the hub
    from pepo.connectors.hub import ConnectorHub
    from tests.connectors.conftest import FakeKinds, add_connector

    hub = ConnectorHub(d, loader=FakeKinds())
    d.register_service("connectors", hub)
    await hub.start(sender=False)
    on = await add_connector(hub, bot.id, "github", {"repos": ["acme/poor-code"]})
    off = await hub.add(bot_id=bot.id, kind="slack", label="x", settings={})
    await hub.update(off.id, enabled=False)
    b = (await ov(d))["scout"]
    assert [(x.connector_id, x.kind, x.label, x.state) for x in b.listens_on] == [
        (on, "github", "poor-code", "connected")
    ]
    await hub.stop()


async def test_last_is_the_newest_activity(v26):
    d = v26
    bot = await make_bot(d)
    svc = d.service("bot_activity")
    t = now_ms()
    svc.record(bot.id, "asked", at=t - 5)
    svc.record(bot.id, "posted", at=t, place_label="#eng")
    b = (await ov(d))["scout"]
    assert b.last.kind == "posted" and b.last.place_label == "#eng" and b.since == t


# ------------------------------------------------------------------ next run


def test_look_around_next_slot_is_in_the_future():
    s = LookAround()
    n = lambda now, **kw: look_around.next_slot(  # noqa: E731
        kw.pop("setting", s), now=now, armed_at=kw.pop("armed", LONG_AGO), tz=TZ, **kw
    )
    assert n(at(*MON, 13, 30)) == at(*MON, 16)  # 12:00 is past
    assert n(at(*MON, 12, 0)) == at(*MON, 16)  # strictly after now
    assert n(at(*MON, 21)) == at(2026, 12, 15, 8)  # tomorrow morning
    assert n(at(*FRI, 21)) == at(2026, 12, 21, 8)  # weekdays only: over the weekend
    assert n(at(*SAT, 10)) == at(2026, 12, 14, 8)
    assert n(at(*SAT, 10), setting=LookAround(weekdays_only=False)) == at(*SAT, 12)
    assert n(at(*MON, 9), setting=LookAround(on=False)) is None
    assert n(at(*MON, 9), armed=None) is None  # no conversation yet
    since = LookAround(since=at(*MON, 12, 30))
    assert n(at(*MON, 9), setting=since) == at(*MON, 16)
    looked = LookAround(last_at=at(*MON, 15, 30))  # a Look now stands in for the 16:00 slot
    assert n(at(*MON, 15, 31), setting=looked) == at(*MON, 20)
    young = LookAround(every="mornings")
    assert n(at(*MON, 7), setting=young, armed=at(*MON, 7, 30)) == at(2026, 12, 15, 8)


def test_tidy_up_next_slot_is_the_coming_night():
    s = TidyUp(at="03:00")
    assert tidy_up.next_slot(s, at(*MON, 1), TZ) == at(*MON, 3)
    assert tidy_up.next_slot(s, at(*MON, 3), TZ) == at(2026, 12, 15, 3)
    assert tidy_up.next_slot(s, at(*MON, 14), TZ) == at(2026, 12, 15, 3)
    assert tidy_up.next_slot(TidyUp(on=False), at(*MON, 14), TZ) is None


async def test_next_run_is_the_earliest_of_automation_look_around_and_tidy_up(v26):
    d = v26
    bot = await make_bot(d)
    bc = await d.service("bots").ensure_chat(bot.id)  # arms Look around: the first conversation
    now = at(*MON, 13, 30)
    with d.store.tx() as c:
        c.execute("UPDATE bot_chats SET created_at=? WHERE id=?", (LONG_AGO, bc.id))
    conn = d.store.conn
    b = d.service("bots").get_bot(bot.id)
    nr = lambda **kw: overview.next_run(b.model_copy(update=kw), kw_auto[0], conn, now, TZ)  # noqa: E731
    kw_auto = [None]

    # Look around (16:00) is sooner than Tidy up (03:00 tomorrow)
    got = nr()
    assert (got.kind, got.at) == ("look_around", at(*MON, 16))
    # Look around off: Tidy up
    got = nr(look_around=LookAround(on=False))
    assert (got.kind, got.at) == ("tidy_up", at(2026, 12, 15, 3))
    # both off: nothing
    assert nr(look_around=LookAround(on=False), tidy_up=TidyUp(on=False)) is None
    # an automation before Look around wins; after it does not
    soon = {"id": "auto_1", "name": "standup", "next_run_at": at(*MON, 15)}
    kw_auto[0] = soon
    got = nr()
    assert (got.kind, got.at, got.name, got.automation_id) == (
        "automation", at(*MON, 15), "standup", "auto_1"
    )  # fmt: skip
    kw_auto[0] = {**soon, "next_run_at": at(*MON, 17)}
    assert nr().kind == "look_around"
    # a paused bot takes nothing
    assert nr(paused=True) is None


async def test_next_run_reads_enabled_automations_from_the_table(v26):
    d = v26
    bot = await make_bot(d)
    t = now_ms()
    with d.store.tx() as c:
        for i, (name, nxt, en) in enumerate(
            [("later", t + 9 * H, 1), ("soonest", t + 1 * H, 1), ("off", t + 10, 0)]
        ):
            c.execute(
                "INSERT INTO automations(id, name, prompt, bot_id, bot, dtstart, timezone,"
                " enabled, next_run_at, created_at, updated_at)"
                " VALUES (?,?,?,?,'{}',?,'UTC',?,?,?,?)",
                (f"auto_{i}", name, "p", bot.id, t, en, nxt, t, t),
            )
    # no conversation yet, so Look around is not armed; Tidy up off: only automations remain
    with d.store.tx() as c:
        c.execute("UPDATE bots SET tidy_up=? WHERE id=?", ('{"on": false, "at": "03:00"}', bot.id))
    nr = (await ov(d))["scout"].next_run
    assert (nr.kind, nr.name, nr.automation_id, nr.at) == ("automation", "soonest", "auto_1", t + H)


# ------------------------------------------------------------------ pepo's own turns


async def test_look_around_and_suggestion_turns_have_their_own_display(v26):
    from pepo.bots.look_around_rpc import runner
    from pepo.bots.suggestions_rpc import store

    d = v26
    bot = await make_bot(d)
    bc = await runner(d).run(bot)
    cs = bc.chat_session_id

    def users(chat):
        rows = d.store.conn.execute(
            "SELECT data FROM chat_events WHERE chat_id=? AND kind='user_message' ORDER BY seq",
            (chat,),
        ).fetchall()
        return [json.loads(r["data"]) for r in rows]

    await wait_until(lambda: users(cs))
    u = users(cs)[0]
    assert u["display_text"] == "Look around" and u["source"] == {
        "kind": "look_around", "label": "Look around",
    }  # fmt: skip
    assert look_around.PROMPT_OPENING in u["text"]

    s = store(d).suggest(bot.id, title="Review PR 12", ask="!say reviewing PR 12")
    await d.invoke("bot.suggestion.start", {"id": s.id})
    home = await d.service("bots").ensure_chat(bot.id)
    await wait_until(lambda: users(home.chat_session_id))
    u = users(home.chat_session_id)[0]
    assert u["display_text"] == "!say reviewing PR 12"
    assert u["source"] == {"kind": "suggestion", "label": "Review PR 12"}


def test_listens_on_takes_a_single_value_setting():
    """`pepo connector add --set repos=acme/poor-code` stores a string (cli parse_settings keeps
    a value that is not JSON as text) and the connectors take one; the label must not spell it
    out letter by letter."""
    for kind, settings, label in [
        ("github", {"repos": "acme/poor-code"}, "poor-code"),
        ("linear", {"team_keys": "ENG"}, "ENG"),
        ("slack", {"channels": "eng"}, "#eng"),
        ("github", {"repos": 3}, "GitHub"),
    ]:
        cfg = ConnectorConfig(
            id="c", bot_id="b", kind=kind, settings=settings, created_at=1, updated_at=1
        )
        assert overview.listen_label(cfg) == label


async def test_a_tidy_up_turn_has_its_own_display(v26):
    from pepo.bots.tidy_up_rpc import runner

    d = v26
    bot = await make_bot(d)
    bc = await runner(d).run(bot)
    cs = bc.chat_session_id

    def users():
        rows = d.store.conn.execute(
            "SELECT data FROM chat_events WHERE chat_id=? AND kind='user_message' ORDER BY seq",
            (cs,),
        ).fetchall()
        return [json.loads(r["data"]) for r in rows]

    await wait_until(users)
    u = users()[0]
    assert u["display_text"] == "Tidy up" and u["source"] == {"kind": "tidy_up", "label": "Tidy up"}
    assert "[pepo:" in u["text"]
