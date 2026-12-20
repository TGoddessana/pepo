"""Lane J through the daemon: automations.* on a FakeDaemon with lane E's real chat service (agent
"fake", no tokens), lane F's bots and a fake connector hub. Times passed to tick() are chosen, so
no test waits for a real schedule."""

from __future__ import annotations

import asyncio
import json

import pytest

from pepo.automations.service import AutomationManager
from pepo.contracts.automations import DAY_MS, MINUTE_MS, WAIT_EXPIRY_MS
from pepo.contracts.connectors import ConnectorEvent, Person
from pepo.contracts.ids import now_ms
from pepo.contracts.rpc import ErrorCode, RpcError
from tests.automations.conftest import FakeHub, make_bot, slack_place, wait_until

pytestmark = pytest.mark.filterwarnings("ignore::claude_agent_sdk.CanUseToolShadowedWarning")
HOUR = 60 * MINUTE_MS


def mgr(d) -> AutomationManager:
    return d.service("automations")


def runs(d, aid: str) -> list:
    return mgr(d).store.runs_of(aid)


async def done(d, aid: str, n: int = 1, status: str = "completed") -> list:
    await wait_until(lambda: sum(r.status == status for r in runs(d, aid)) >= n, timeout=10)
    await mgr(d).settle()
    return runs(d, aid)


def user_messages(d, chat_id: str) -> list[dict]:
    rows = d.store.conn.execute(
        "SELECT data FROM chat_events WHERE chat_id=? AND kind='user_message' ORDER BY seq",
        (chat_id,),
    ).fetchall()
    return [json.loads(r["data"]) for r in rows]


async def create(d, **kw) -> object:
    base = {"name": "standup", "prompt": "!say all green", "bot": "scout", "timezone": "UTC"}
    return await d.invoke("automations.create", base | kw)


async def test_scheduled_bot_run_end_to_end(d):
    await make_bot(d)
    a = await create(d, trigger="daily", time="09:00", results_to="none")
    assert a.rrule == "FREQ=DAILY;BYHOUR=9;BYMINUTE=0" and a.bot.runs_in == "new"
    assert a.next_run_at > now_ms() and a.next_run_at % DAY_MS == 9 * HOUR
    detail = await d.invoke("automations.show", {"id": a.id})
    assert detail.schedule_text == "Daily at 09:00 (UTC)"
    assert detail.results_text == "results to: nowhere (the run's chat only)"
    listed = await d.invoke("automations.list", {"bot": "scout"})
    assert [x.id for x in listed.automations] == [a.id]

    await mgr(d).tick(a.next_run_at)
    (run,) = await done(d, a.id)
    assert run.trigger == "scheduled" and run.scheduled_for == a.next_run_at
    assert run.result_text == "all green" and run.error is None
    bc = d.store.conn.execute("SELECT * FROM bot_chats WHERE id=?", (run.bot_chat_id,)).fetchone()
    assert bc["kind"] == "automation" and bc["title"] == "standup"
    (msg,) = user_messages(d, run.chat_session_id)
    assert msg == {
        "text": "!say all green",
        "author": "automation: standup",
        "display_text": "!say all green",  # v2.6: the words without "[pepo: ...]" lines
        "source": {"kind": "automation", "label": "standup"},
    }
    statuses = [e["run"]["status"] for e in d.events_of("automation.run")]
    assert statuses == ["pending", "dispatching", "dispatched", "completed"]
    (fin,) = [
        e for e in d.service("bot_activity").list(a.bot.bot_id) if e.kind == "automation_done"
    ]
    assert (fin.title, fin.ok, fin.ref, fin.bot_chat_id) == (
        "standup",
        True,
        run.id,
        run.bot_chat_id,
    )
    after = mgr(d).store.get(a.id)
    assert after.next_run_at == a.next_run_at + DAY_MS and after.last_run_at is not None


async def test_missed_slots_fold_and_the_newest_runs_within_grace(d):
    await make_bot(d)
    a = await create(d, trigger="hourly", time="00:00", results_to="none", prompt="!say hi")
    first = a.next_run_at
    await mgr(d).tick(first + 4 * HOUR + 5 * MINUTE_MS)  # asleep through 5 slots
    rs = await done(d, a.id)
    newest, folded = rs
    assert (newest.status, newest.scheduled_for) == ("completed", first + 4 * HOUR)
    assert (folded.status, folded.occurrence_count, folded.scheduled_for) == (
        "skipped_missed",
        4,
        first,
    )
    assert folded.error == "pepo was not running at 4 scheduled time(s)."
    assert mgr(d).store.get(a.id).next_run_at == first + 5 * HOUR

    # beyond grace (3 min, plus orca's 2 min late-start tolerance), even the newest is counted
    await d.invoke("automations.edit", {"id": a.id, "missed_run_grace_minutes": 3})
    await mgr(d).tick(first + 7 * HOUR + 10 * MINUTE_MS)
    rs = runs(d, a.id)
    assert rs[0].status == "skipped_missed" and rs[0].occurrence_count == 3
    assert len(rs) == 3


async def test_zero_grace_still_runs_a_slot_a_tick_takes_late(d):
    # A 60 s tick takes a slot up to a minute after it. orca only counts a run as missed when it
    # is more than grace + 2 minutes late (dispatch-refusal.ts:145-158), so grace 0 means "do not
    # catch up after downtime", not "skip every run".
    await make_bot(d)
    a = await create(d, trigger="daily", results_to="none", missed_run_grace_minutes=0)
    await mgr(d).tick(a.next_run_at + 59_000)
    (run,) = await done(d, a.id)
    assert run.status == "completed"
    nxt = mgr(d).store.get(a.id).next_run_at
    await mgr(d).tick(nxt + 3 * MINUTE_MS)
    assert runs(d, a.id)[0].status == "skipped_missed"


async def test_precheck_skips_with_its_output_and_run_now_ignores_it(d):
    await make_bot(d)
    a = await create(d, trigger="daily", precheck="echo nothing new; exit 3", results_to="none")
    await mgr(d).tick(a.next_run_at)
    (run,) = runs(d, a.id)
    assert run.status == "skipped_precheck" and run.error == "precheck exited 3: nothing new"
    r = await d.invoke("automations.run", {"id": a.id})  # Run now skips the precheck
    assert r.trigger == "manual" and r.status in ("dispatched", "completed")
    await done(d, a.id)
    slow = await create(d, name="slow", trigger="daily", precheck="sleep 5", precheck_timeout_s=1)
    await mgr(d).tick(slow.next_run_at)
    assert runs(d, slow.id)[0].error == "precheck timed out after 1s"


async def test_paused_or_missing_bot_is_skipped_unavailable(d):
    await make_bot(d)
    a = await create(d, trigger="daily")
    await d.invoke("bot.pause", {"bot": "scout"})
    await mgr(d).tick(a.next_run_at)
    (run,) = runs(d, a.id)
    assert (run.status, run.error) == ("skipped_unavailable", "scout is paused.")


async def test_event_rule_starts_a_run_and_answers_in_the_thread(d):
    hub = FakeHub()
    d.register_service("connectors", hub)
    bot_id = await make_bot(d)
    hub.add("conn_s", bot_id, "slack")
    a = await create(
        d,
        prompt="!say on it",
        on=[{"id": "t1", "source": "slack", "event": "mentioned", "in": ["C0123"]}],
    )
    assert a.rrule is None and a.next_run_at is None and a.bot.results_to.kind == "thread"
    at = now_ms()

    def ev(**kw) -> ConnectorEvent:
        base = dict(source="slack", event="mentioned", connector_id="conn_s", bot_id=bot_id,
                    place=slack_place(), person=Person(kind="slack", id="U07", name="Nora"),
                    text="deploy please", at=at, data={"ts": "1.5"})  # fmt: skip
        return ConnectorEvent.model_validate(base | kw)

    mgr(d).on_event(ev(place=slack_place(channel="C999")))  # another channel: nothing
    mgr(d).on_event(ev())
    mgr(d).on_event(ev())  # the same message again: nothing new
    (run,) = await done(d, a.id)
    assert run.trigger == "event" and run.event["place"]["channel"] == "C0123"
    (post,) = hub.posts
    assert post["text"] == "on it" and post["origin"] == "result"
    assert post["place"] == slack_place() and post["bot_chat_id"] == run.bot_chat_id
    (msg,) = user_messages(d, run.chat_session_id)
    assert "[pepo event: Slack · mentioned" in msg["text"] and "deploy please" in msg["text"]

    mgr(d).on_event(ev(at=at - 13 * HOUR, data={"ts": "0.5"}))  # from before it existed
    assert len(runs(d, a.id)) == 1
    with d.store.tx() as c:
        c.execute("UPDATE automations SET created_at=? WHERE id=?", (at - DAY_MS, a.id))
    mgr(d).on_event(ev(at=at - 13 * HOUR, data={"ts": "0.6"}))  # older than grace (12h)
    assert runs(d, a.id)[-1].status == "skipped_missed"
    mgr(d).on_event(ev(bot_id="bot_other", data={"ts": "9.9"}))  # another bot's connector
    assert len(runs(d, a.id)) == 2


async def test_results_to_a_channel_and_without_connectors(d):
    hub = FakeHub()
    d.register_service("connectors", hub)
    bot_id = await make_bot(d)
    hub.add("conn_s", bot_id, "slack")
    a = await create(d, trigger="daily", prompt="!say shipped", results_to="channel:C777")
    detail = await d.invoke("automations.show", {"id": a.id})
    assert detail.results_text == "results to: C777 (Slack)"
    await d.invoke("automations.run", {"id": a.id})
    await done(d, a.id)
    (post,) = hub.posts
    assert (post["connector_id"], post["place"].channel, post["text"]) == (
        "conn_s",
        "C777",
        "shipped",
    )
    hub.fail = "token xoxb-1234567890-abcdefghij revoked"
    await d.invoke("automations.run", {"id": a.id})
    rs = await done(d, a.id, 2)
    assert rs[0].error.startswith("The result couldn't be posted: token ***")
    del d.services["connectors"]
    await d.invoke("automations.run", {"id": a.id})
    rs = await done(d, a.id, 3)
    assert rs[0].status == "completed"
    assert rs[0].error == "Connectors are not running, so the result wasn't posted."


def chat_events(d, chat_id: str, kind: str) -> list[tuple[int, dict]]:
    rows = d.store.conn.execute(
        "SELECT seq, data FROM chat_events WHERE chat_id=? AND kind=? ORDER BY seq",
        (chat_id, kind),
    ).fetchall()
    return [(r["seq"], json.loads(r["data"])) for r in rows]


def said(d, chat_id: str) -> str:
    return chat_events(d, chat_id, "assistant_text")[-1][1]["text"]


async def turns(d, chat_id: str, n: int) -> None:
    await wait_until(lambda: len(chat_events(d, chat_id, "turn_finished")) >= n, timeout=10)


async def test_results_to_the_home_chat_start_a_turn_when_the_bot_reacts(d):
    await make_bot(d)
    a = await create(d, trigger="daily", prompt="!say report ready", let_bot_react=True)
    assert a.bot.let_bot_react is True
    detail = await d.invoke("automations.show", {"id": a.id})
    assert detail.results_text == (
        "results to: the bot's Home Chat (each result starts a turn so the bot can act)"
    )
    await d.invoke("automations.run", {"id": a.id})
    await done(d, a.id)
    home = await d.service("bots").ensure_chat(a.bot.bot_id)
    await wait_until(lambda: user_messages(d, home.chat_session_id))
    (msg,) = user_messages(d, home.chat_session_id)
    assert msg["text"] == 'Result of "standup":\n\nreport ready'
    assert msg["author"] == "automation: standup"


async def test_results_to_the_home_chat_wait_as_a_note_for_the_owners_next_message(d):
    bot_id = await make_bot(d)
    bots = d.service("bots")
    a = await create(d, trigger="daily", prompt="!say report ready")
    assert a.bot.let_bot_react is False  # orca's default
    detail = await d.invoke("automations.show", {"id": a.id})
    assert detail.results_text == (
        "results to: the bot's Home Chat (as a note; the bot reads it with your next message)"
    )
    await d.invoke("automations.run", {"id": a.id})
    (run,) = await done(d, a.id)
    assert run.error is None
    home = await bots.ensure_chat(bot_id)
    cs = home.chat_session_id
    ((note_seq, note),) = chat_events(d, cs, "system")
    assert note["text"] == 'Result of "standup":\n\nreport ready'
    assert note["automation_result"] | {"at": 0} == {
        "automation_id": a.id, "automation_name": "standup", "run_id": run.id,
        "outcome": "finished", "result": "report ready", "at": 0,
    }  # fmt: skip
    # a note starts no turn
    assert not chat_events(d, cs, "user_message") and not chat_events(d, cs, "turn_started")

    # mail from pepo is not the owner's message: it does not read the note
    await bots.wake(bot_id, "!say mail read", author="pepo")
    await turns(d, cs, 1)
    assert [set(x) for _, x in chat_events(d, cs, "turn_started")] == [{"message"}]  # no notes

    # the owner's next message carries it, ahead of their words
    await d.invoke("bot.chat.send", {"bot_chat_id": home.id, "text": "morning"})
    await turns(d, cs, 2)
    started = dict(chat_events(d, cs, "turn_started")[-1][1])
    assert started.pop("message")  # v2.8: which message the turn took
    assert started == {"notes_through": note_seq, "automation_results": 1}
    got = said(d, cs)
    assert got.startswith(
        "echo: [pepo: since your last message, 1 automation result arrived in this chat. You "
        "haven't seen them; your owner saw them as notes."
    )
    assert ", standup, finished: report ready\n" in got and got.endswith("\n\nmorning")
    assert user_messages(d, cs)[-1] == {"text": "morning", "author": "owner"}

    # once: the message after that goes alone
    await d.invoke("bot.chat.send", {"bot_chat_id": home.id, "text": "again"})
    await turns(d, cs, 3)
    assert set(chat_events(d, cs, "turn_started")[-1][1]) == {"message"}
    assert said(d, cs) == "echo: again"


async def test_a_run_that_could_not_finish_leaves_a_note(d):
    bot_id = await make_bot(d)
    a = await create(d, trigger="daily", prompt="!fail disk full")
    await d.invoke("automations.run", {"id": a.id})
    await done(d, a.id, status="dispatch_failed")
    home = await d.service("bots").ensure_chat(bot_id)
    ((_, note),) = chat_events(d, home.chat_session_id, "system")
    assert note["automation_result"]["outcome"] == "could_not_finish"
    assert note["text"].startswith('"standup" couldn\'t finish:\n\n')
    assert not chat_events(d, home.chat_session_id, "turn_started")


async def test_unread_notes_survive_a_restart(d, tmp_path):
    bot_id = await make_bot(d)
    a = await create(d, trigger="daily", prompt="!say first")
    await d.invoke("automations.run", {"id": a.id})
    await done(d, a.id)
    await d.invoke("automations.edit", {"id": a.id, "prompt": "!say second"})
    await d.invoke("automations.run", {"id": a.id})
    await done(d, a.id, 2)
    home = await d.service("bots").ensure_chat(bot_id)
    cs = home.chat_session_id
    assert len(chat_events(d, cs, "system")) == 2

    import pepo.bots.rpc as bots_rpc
    import pepo.chat.rpc as chat_rpc
    from pepo.contracts.testing import FakeDaemon
    from tests.chat.conftest import FakeAttention

    d2 = FakeDaemon.open(tmp_path)  # the same database, as after a daemon restart
    d2.register_service("attention", FakeAttention())
    await d2.setup_modules("chat", "bots")
    try:
        # the TUI sends with chat.send (no author): the owner's words
        await d2.invoke("chat.send", {"chat_id": cs, "text": "what happened?"})
        await turns(d2, cs, 1)
        got = said(d2, cs)
        assert "2 automation results arrived" in got
        assert got.index("finished: first") < got.index("finished: second")
        assert chat_events(d2, cs, "turn_started")[-1][1]["automation_results"] == 2
    finally:
        await bots_rpc.shutdown(d2)
        await chat_rpc.shutdown(d2)
        d2.store.conn.close()


async def test_let_bot_react_flag_on_create_and_edit(d):
    await make_bot(d)
    a = await create(d, trigger="daily")
    a = await d.invoke("automations.edit", {"id": a.id, "let_bot_react": True})
    assert a.bot.let_bot_react is True
    a = await d.invoke("automations.edit", {"id": a.id, "name": "renamed"})
    assert a.bot.let_bot_react is True  # kept when not given
    a = await d.invoke("automations.edit", {"id": a.id, "let_bot_react": False})
    assert a.bot.let_bot_react is False
    with pytest.raises(RpcError, match="--let-bot-react goes with"):
        await d.invoke("automations.edit", {"id": a.id, "runs_in": "chat", "let_bot_react": True})
    with pytest.raises(RpcError, match="--let-bot-react goes with"):
        await create(d, trigger="daily", results_to="none", let_bot_react=True)
    b = await create(d, trigger="daily", runs_in="chat", let_bot_react=False)
    assert b.bot.let_bot_react is False
    detail = await d.invoke("automations.show", {"id": b.id})
    assert detail.results_text == "results to: its chat"


async def test_a_run_in_a_busy_home_chat_takes_its_own_turn(d):
    bot_id = await make_bot(d)
    bots = d.service("bots")
    await bots.wake(bot_id, "!sleep 0.4\n!say first")
    a = await create(d, trigger="daily", runs_in="chat", prompt="!say mine")
    assert a.bot.runs_in == "chat" and a.bot.chat_id is None
    r = await d.invoke("automations.run", {"id": a.id})
    assert r.status == "dispatched"
    (run,) = await done(d, a.id)
    assert run.result_text == "mine"
    home = await bots.ensure_chat(bot_id)
    assert run.chat_session_id == home.chat_session_id


async def test_a_wait_runs_at_its_deadline_then_goes(d):
    await make_bot(d)
    by = now_ms() + HOUR
    a = await create(
        d,
        name="nora",
        prompt="!say she has not answered",
        once=True,
        once_by=by,
        on=[{"id": "t1", "source": "slack", "event": "message"}],
        results_to="none",
    )
    assert a.once.by == by and a.next_run_at is None
    await mgr(d).tick(by - 1)
    assert runs(d, a.id) == []
    await mgr(d).tick(by)
    await wait_until(lambda: mgr(d).store.find(a.id) is None, timeout=10)
    removed = [e for e in d.events_of("automation.changed") if e["removed"]]
    assert removed[-1]["automation"]["id"] == a.id
    texts = [e["run"] for e in d.events_of("automation.run") if e["run"]["automation_id"] == a.id]
    assert texts[-1]["status"] == "completed"
    cs = texts[-1]["chat_session_id"]
    assert "came before the event you were waiting for" in user_messages(d, cs)[0]["text"]

    # no deadline: it ends unrun at its expiry
    b = await create(
        d, name="ping", once=True, on=[{"id": "t", "source": "slack", "event": "message"}]
    )
    await mgr(d).tick(b.created_at + WAIT_EXPIRY_MS)
    assert mgr(d).store.find(b.id) is None


async def test_restart_closes_runs_left_open(d):
    await make_bot(d)
    a = await create(d, trigger="daily", prompt="!say done", results_to="none")
    await d.invoke("automations.run", {"id": a.id})
    (run,) = await done(d, a.id)
    store = mgr(d).store
    with d.store.tx() as c:  # as if the daemon died before it saw the turn end
        c.execute(
            "UPDATE automation_runs SET status='dispatched', result_text=NULL, completed_at=NULL "
            "WHERE id=?",
            (run.id,),
        )
    pending = store.create_run(a.id, scheduled_for=1, trigger="scheduled")
    starting = store.create_run(a.id, scheduled_for=2, trigger="scheduled")
    store.move(starting.id, "dispatching")
    lost = store.create_run(a.id, scheduled_for=3, trigger="manual")
    store.move(lost.id, "dispatching", started_at=now_ms())
    store.move(
        lost.id, "dispatched", chat_session_id=run.chat_session_id, bot_chat_id=run.bot_chat_id
    )
    fresh = AutomationManager(d)
    fresh.recover()
    got = {r.id: r for r in store.runs_of(a.id)}
    assert (got[run.id].status, got[run.id].result_text) == ("completed", "done")
    assert got[pending.id].status == "skipped_unavailable"
    assert got[starting.id].status == "dispatch_failed" and got[starting.id].retryable_start_failure
    assert got[lost.id].status == "dispatch_failed"
    assert got[lost.id].error == "pepo restarted before the bot answered this run."


async def test_cancel_remove_and_query_runs(d):
    await make_bot(d)
    a = await create(d, trigger="daily", prompt="!sleep 5\n!say late", results_to="none")
    r = await d.invoke("automations.run", {"id": a.id})
    assert r.status == "dispatched"
    c = await d.invoke("automations.cancel-run", {"run_id": r.id})
    assert (c.status, c.error) == ("dispatch_failed", "Canceled by the owner.")
    again = await d.invoke("automations.cancel-run", {"run_id": r.id})
    assert again.status == "dispatch_failed"
    listed = await d.invoke(
        "automations.runs", {"automation_id": a.id, "status": ["dispatch_failed"]}
    )
    assert [x.id for x in listed.runs] == [r.id]
    assert (await d.invoke("automations.runs", {"bot": "scout"})).runs
    await d.invoke("automations.remove", {"id": a.id})
    assert mgr(d).store.find(a.id) is None and runs(d, a.id) == []
    with pytest.raises(RpcError) as e:
        await d.invoke("automations.show", {"id": a.id})
    assert e.value.code == ErrorCode.NOT_FOUND


async def test_edit_disable_and_enable(d):
    await make_bot(d)
    a = await create(d, trigger="daily")
    e = await d.invoke(
        "automations.edit",
        {"id": a.id, "trigger": "weekly", "day": 3, "time": "07:30", "enabled": False},
    )
    assert e.rrule == "FREQ=WEEKLY;BYDAY=WE;BYHOUR=7;BYMINUTE=30" and e.next_run_at is None
    await mgr(d).tick(a.next_run_at + 7 * DAY_MS)
    assert runs(d, a.id) == []
    e = await d.invoke("automations.edit", {"id": a.id, "enabled": True, "precheck": "true"})
    assert e.next_run_at is not None and e.precheck.command == "true"
    e = await d.invoke("automations.edit", {"id": a.id, "precheck": ""})
    assert e.precheck is None
    with pytest.raises(RpcError, match="never run"):
        await d.invoke("automations.edit", {"id": a.id, "trigger": "none"})


@pytest.mark.parametrize(
    "kw,msg",
    [
        ({"project": "x"}, "exactly one of --bot or --project"),
        ({"trigger": None}, "Give a --trigger"),
        ({"on": [{"id": "t", "source": "slack", "event": "mentioned"}]}, "cannot be combined"),
        ({"runs_in": "chat", "results_to": "thread"}, "needs --runs-in new"),
        ({"results_to": "sideways"}, "--results-to takes"),
        ({"trigger": "every day"}, "five fields"),
        ({"trigger": None, "once": True, "once_by": 5}, "after now"),
        ({"timezone": "Mars/Base"}, "Unknown time zone"),
    ],
)
async def test_bad_create_params_are_refused(d, kw, msg):
    await make_bot(d)
    base = {"trigger": "daily"}
    with pytest.raises(RpcError, match=msg):
        await create(d, **(base | kw))


async def test_a_bot_chat_writes_only_its_own_automations(d):
    await make_bot(d, "scout")
    await make_bot(d, "nova")
    bc = await d.service("bots").ensure_chat(d.service("bots").get_bot("scout").id)
    caller = f"bot-chat:{bc.id}"
    a = await d.invoke(
        "automations.create",
        {"name": "mine", "prompt": "p", "trigger": "daily", "runs_in": "chat"},
        caller=caller,
    )
    assert a.created_by == caller and a.bot.chat_id == bc.id
    with pytest.raises(RpcError, match="acts only as itself"):
        await d.invoke(
            "automations.create",
            {"name": "x", "prompt": "p", "bot": "nova", "trigger": "daily"},
            caller=caller,
        )
    theirs = await create(d, bot="nova", trigger="daily")
    with pytest.raises(RpcError, match="only its own"):
        await d.invoke("automations.remove", {"id": theirs.id}, caller=caller)
    with pytest.raises(RpcError, match="only the owner"):
        await d.invoke("automations.remove", {"id": theirs.id}, caller="terminal:t1")


async def test_tick_listeners_and_trigger_options(d):
    seen: list[int] = []

    async def listener(now: int) -> None:
        seen.append(now)

    mgr(d).add_tick_listener(listener)
    mgr(d).add_tick_listener(listener)  # once only
    await mgr(d).tick(123)
    assert seen == [123]
    hub = FakeHub(connected=["github"])
    hub.add("conn_g", "bot_x", "github")
    d.register_service("connectors", hub)
    opts = await d.invoke("automations.trigger-options", {})
    assert list(opts.sources)[0] == "github" and "mentioned" in opts.sources["slack"]


# ------------------------------------------------------------------ project runs


class FakeWorkspace:
    def __init__(self, d, project_id: str, path: str):
        self.d, self.project_id, self.path = d, project_id, path
        self.created: list[dict] = []

    def get_project(self, project_id):
        if project_id != self.project_id:
            raise RpcError(ErrorCode.NOT_FOUND, "no project")
        return type("P", (), {"id": project_id, "path": self.path})()

    def get_worktree(self, worktree_id):
        raise RpcError(ErrorCode.NOT_FOUND, "no worktree")

    async def create_worktree(self, **kw):
        self.created.append(kw)
        return type("W", (), {"id": "wt_new", "path": self.path})()


class FakeAgents:
    def __init__(self):
        self.launched: list[dict] = []

    async def launch(self, **kw):
        from pepo.contracts.models import AgentSession

        self.launched.append(kw)
        return AgentSession(id="ag_1", agent=kw["agent"], mode=kw["mode"], worktree_id=kw["worktree_id"],
                            created_at=now_ms())  # fmt: skip


async def test_project_run_launches_an_agent_and_completes_when_it_ends(d, tmp_path):
    with d.store.tx() as c:
        c.execute(
            "INSERT INTO projects (id, name, path, created_at) VALUES ('prj_1','acme/web',?,1)",
            (str(tmp_path),),
        )
    ws, agents = FakeWorkspace(d, "prj_1", str(tmp_path)), FakeAgents()
    d.register_service("workspace", ws)
    d.register_service("agents", agents)
    a = await d.invoke(
        "automations.create",
        {"name": "Nightly review", "prompt": "review", "project": "acme/web", "trigger": "daily",
         "timezone": "UTC", "precheck": "test -d ."},
    )  # fmt: skip
    assert a.project.workspace_mode == "new_per_run" and a.bot is None
    assert (await d.invoke("automations.show", {"id": a.id})).results_text is None
    await mgr(d).tick(a.next_run_at)
    (run,) = runs(d, a.id)
    assert (
        run.status == "dispatched"
        and run.worktree_id == "wt_new"
        and run.agent_session_id == "ag_1"
    )
    assert ws.created[0]["name"].startswith("nightly-review-")
    assert agents.launched[0]["prompt"] == "review"
    d.publish("agent.status", {"agent": {"id": "ag_1", "state": "working"}})
    assert runs(d, a.id)[0].status == "dispatched"
    d.publish("agent.status", {"agent": {"id": "ag_1", "state": "done", "last_text": "LGTM"}})
    (run,) = await done(d, a.id)
    assert run.result_text == "LGTM"
    with pytest.raises(RpcError, match="for bot automations"):
        await d.invoke(
            "automations.create",
            {
                "name": "x",
                "prompt": "p",
                "project": "prj_1",
                "results_to": "none",
                "trigger": "daily",
            },
        )


async def test_scheduler_loop_ticks_on_its_own(d, monkeypatch):
    monkeypatch.setenv("PEPO_AUTOMATION_TICK_MS", "20")
    seen: list[int] = []
    m = AutomationManager(d)
    m.add_tick_listener(lambda now: seen.append(now))
    await m.start()
    try:
        await wait_until(lambda: len(seen) >= 2)
    finally:
        await m.stop()
    await asyncio.sleep(0)
