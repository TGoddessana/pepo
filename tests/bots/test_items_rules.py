"""Item rules pinned to orca's behavior (ItemStore over the real schema, no daemon).

Each test names the orca test or source it follows (stablyai/orca @ 19f0a42, tmp/orca)."""

from __future__ import annotations

import json
import re

import pytest

from pepo.bots.items import (
    OWNER,
    ItemStore,
    SetInput,
    bot_actor,
    group_of,
    is_stale,
    pepo_actor,
    stale_age_days,
)
from pepo.bots.items_ask import answers_text
from pepo.bots.items_errors import ItemError
from pepo.bots.items_mail import change_mail
from pepo.contracts.models import Question, QuestionOption
from pepo.contracts.rpc import AskInput
from pepo.contracts.status import (
    DAY_MS,
    ITEM_LIMITS,
    ItemErrorCode,
    ItemGroup,
    ItemStatus,
    ItemWorkerState,
    item_transition_allowed,
)
from pepo.contracts.testing import FakeDaemon

from .test_items_support import add_bot, add_chat

T0 = 1_765_000_000_000
BOT = bot_actor("bot-scout", "bc-scout-home")
OTHER_CHAT = bot_actor("bot-scout", "bc-scout-2")
OTHER_BOT = bot_actor("bot-nova", "bc-nova-home")
S = ItemStatus


class Clock:
    def __init__(self) -> None:
        self.t = T0

    def __call__(self) -> int:
        return self.t


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(tmp_path, clock) -> ItemStore:
    d = FakeDaemon.open(tmp_path)
    add_bot(d.store.conn, "scout")
    add_bot(d.store.conn, "nova")
    add_chat(d.store.conn, "bot-scout", "bc-scout-2", "cs-scout-2")
    return ItemStore(d.store, now=clock)


def add(store: ItemStore, title: str = "Ship it", status: S = S.WORKING, actor=BOT) -> str:
    return store.add(
        owner_bot_id="bot-scout", chat_id="bc-scout-home", title=title, status=status, actor=actor
    ).uid


def ask(*prompts: str, options: tuple[str, ...] = ("Yes", "No"), rec: int | None = None):
    return AskInput(
        questions=[
            Question(
                text=p,
                options=[QuestionOption(label=o, recommended=(i == rec)) for i, o in enumerate(options)],
            )
            for p in prompts
        ]
    )  # fmt: skip


def code(e: pytest.ExceptionInfo[ItemError]) -> ItemErrorCode:
    return e.value.item_code


def owed(store: ItemStore) -> list[int]:
    rows = store.conn.execute("SELECT id FROM bot_item_events WHERE mail='owed' ORDER BY id")
    return [r[0] for r in rows.fetchall()]


# ------------------------------------------------------------------ the contract table


def test_transition_table_matches_orca():
    """bot-items-edits.ts:111-117: an open item may move anywhere except Needs you -> Waiting;
    a closed item only reopens to Planned or In progress (bot-items-tables.ts:342-353)."""
    for frm in (S.PLANNED, S.WORKING, S.WAITING):
        assert all(item_transition_allowed(frm, to) for to in S)
    assert not item_transition_allowed(S.NEEDS_YOU, S.WAITING)
    assert item_transition_allowed(S.NEEDS_YOU, S.WORKING)
    for closed in (S.DONE, S.CANCELED):
        assert {to for to in S if item_transition_allowed(closed, to)} == {S.PLANNED, S.WORKING}


# ------------------------------------------------------------------ add


def test_add_numbers_version_and_limits(store):
    """bot-items-edits.ts:36-92: one number sequence per host, version 1 after `made`; limits
    from bot-items.ts:64-77 are refused, never cut."""
    a, b = add(store), add(store, status=S.PLANNED)
    assert (store.get(a).number, store.get(b).number) == (1, 2)
    assert store.get(a).version == 1 and store.get(b).status == S.PLANNED
    made = store.events(a)[0]
    assert made.kind == "made" and made.data == {"title": "Ship it", "status": "working"}
    with pytest.raises(ItemError, match="An item needs a title") as e:
        add(store, title="  ")
    assert code(e) == ItemErrorCode.INVALID_ARGUMENT
    with pytest.raises(ItemError, match="the limit is 200"):
        add(store, title="x" * (ITEM_LIMITS["title"] + 1))
    with pytest.raises(ItemError, match="planned or in-progress"):
        add(store, status=S.DONE)
    assert owed(store) == []  # a bot's own add owes no mail


# ------------------------------------------------------------------ waiting


def test_waiting_needs_a_one_line_note_and_keeps_it_through_comments(store):
    """bot-items-waiting.test.ts:79-91."""
    uid = add(store)
    with pytest.raises(ItemError, match="needs --note"):
        store.set(uid, SetInput(status=S.WAITING), BOT)
    with pytest.raises(ItemError, match="one line"):
        store.set(uid, SetInput(status=S.WAITING, note="a\nb"), BOT)
    store.set(uid, SetInput(status=S.WAITING, note="CI on #47193"), BOT)
    store.comment(uid, "CI is still running.", BOT)
    assert store.get(uid).wait_text == "CI on #47193"
    store.set(uid, SetInput(status=S.WAITING, note="Review on #47193"), BOT)
    assert store.get(uid).wait_text == "Review on #47193"
    store.link_started_worker(uid, "ctx_fix", "bot-scout", "bc-scout-home")
    item = store.get(uid)
    assert item.status == S.WORKING and item.wait_text is None


def test_needs_you_never_hides_behind_waiting(store):
    """bot-items-waiting.test.ts:120-126 (the owner is held to it too in pepo)."""
    uid = add(store)
    store.set(uid, SetInput(status=S.NEEDS_YOU, comment="Which branch?"), BOT)
    with pytest.raises(ItemError, match="stays Needs you"):
        store.set(uid, SetInput(status=S.WAITING, note="CI"), BOT)
    with pytest.raises(ItemError, match="stays Needs you"):
        store.set(uid, SetInput(status=S.WAITING, note="CI"), OWNER)
    assert store.get(uid).status == S.NEEDS_YOU


def test_worker_start_keeps_needs_you_only_while_a_question_is_open(store):
    """bot-items-waiting.test.ts:93-118."""
    asking = add(store)
    store.set(asking, SetInput(status=S.NEEDS_YOU, ask=ask("Merge now?", options=("Yes",))), BOT)
    store.link_started_worker(asking, "ctx_review", "bot-scout", "bc-scout-home")
    assert store.get(asking).status == S.NEEDS_YOU
    assert [ln.ref for ln in store.get(asking).links] == ["ctx_review"]
    store.owner_comment(asking, "Yes")
    assert store.get(asking).status == S.WORKING

    looking = add(store)
    store.set(looking, SetInput(status=S.NEEDS_YOU, comment="Have a look."), BOT)
    store.link_started_worker(looking, "ctx_fix", "bot-scout", "bc-scout-home")
    assert store.get(looking).status == S.WORKING

    planned = add(store, status=S.PLANNED)
    store.link_started_worker(planned, "ctx_plan", "bot-scout", "bc-scout-home")
    assert store.get(planned).status == S.WORKING


# ------------------------------------------------------------------ set input


@pytest.mark.parametrize(
    ("ch", "words"),
    [
        (SetInput(status=S.WORKING, ask=ask("Q?")), "--ask goes with --status needs-you."),
        (SetInput(comment="hi"), "--comment goes with --status"),
        (SetInput(status=S.WORKING, force=True), "--force goes with --status done"),
        (SetInput(status=S.WORKING, reason="x"), "--reason goes with --status canceled"),
        (SetInput(status=S.CANCELED), "Canceling needs a reason"),
        (SetInput(status=S.DONE, reason="x"), "--reason goes with --force"),
        (SetInput(status=S.DONE, force=True), "Closing with --force needs a reason"),
        (SetInput(title=""), "An item needs a title."),
    ],
)
def test_set_input_refusals(store, ch, words):
    """assertBotItemSetInput, bot-items-edits.ts:229-267 and bot-items-input.ts:30-45."""
    uid = add(store)
    with pytest.raises(ItemError, match=re.escape(words)) as e:
        store.set(uid, ch, BOT)
    assert code(e) == ItemErrorCode.INVALID_ARGUMENT


def test_same_status_with_nothing_new_is_no_change(store):
    """bot-items-edits.ts:147-157."""
    uid = add(store)
    v = store.get(uid).version
    out = store.set(uid, SetInput(status=S.WORKING), BOT)
    assert out.unchanged and out.event_id is None and store.get(uid).version == v
    # asking again while already Needs you is a new question
    store.set(uid, SetInput(status=S.NEEDS_YOU, comment="First?"), BOT)
    first = store.get(uid).ask.event_id
    store.set(uid, SetInput(status=S.NEEDS_YOU, comment="Second?"), BOT)
    assert store.get(uid).ask.event_id > first


def test_edit_fields_and_clear_with_empty(store):
    uid = add(store)
    store.set(uid, SetInput(description="long", done_means="tests pass"), BOT)
    store.set(uid, SetInput(description=""), BOT)
    item = store.get(uid)
    assert item.description is None and item.done_means == "tests pass"
    ev = store.events(uid)[-1]
    assert ev.kind == "edited" and ev.data["fields"]["description"] == {"from": "long", "to": None}


# ------------------------------------------------------------------ version


def test_expected_version_conflict_leaves_everything_intact(store):
    """bot-items-set-version.test.ts:4-48."""
    uid = add(store)
    store.set(uid, SetInput(status=S.NEEDS_YOU, comment="Which design?"), BOT)
    seen = store.get(uid).version
    store.owner_comment(uid, "Redo the design.")
    item = store.get(uid)
    assert item.status == S.WORKING and item.ask is None
    before = (item, store.events(uid), owed(store))
    with pytest.raises(ItemError, match="changed since you looked") as e:
        store.set(
            uid, SetInput(status=S.NEEDS_YOU, comment="again", expected_version=seen), OTHER_CHAT
        )
    assert code(e) == ItemErrorCode.ITEM_CHANGED and e.value.code == 1002
    assert (store.get(uid), store.events(uid), owed(store)) == before
    store.set(
        uid,
        SetInput(status=S.NEEDS_YOU, comment="Review it?", expected_version=item.version),
        OTHER_CHAT,
    )
    assert store.get(uid).status == S.NEEDS_YOU
    # another chat of the same bot owes the item's chat a mail (bot-items-input.ts:258-261)
    mails = store.owed_mail(max(before[2]))
    assert mails[-1].chat_id == "bc-scout-home"
    assert mails[-1].changes[0][0].data["text"] == "Review it?"


# ------------------------------------------------------------------ who writes, closed items


def test_another_bot_may_not_write(store):
    """bot-items-tables.ts:309-317."""
    uid = add(store)
    for write in (
        lambda: store.set(uid, SetInput(title="mine"), OTHER_BOT),
        lambda: store.comment(uid, "hi", OTHER_BOT),
        lambda: store.close(uid, S.DONE, OTHER_BOT),
        lambda: store.link(uid, ["dispatch:ctx_x"], OTHER_BOT),
    ):
        with pytest.raises(ItemError, match="belongs to another bot") as e:
            write()
        assert code(e) == ItemErrorCode.NOT_OWNER and e.value.code == 1003
    # but another bot links its own PRs, URLs and files to an open item
    store.link(uid, ["https://github.com/acme/web/pull/881"], OTHER_BOT)
    assert store.get(uid).links[0].ref == "acme/web#881"
    with pytest.raises(ItemError, match="Only item 1's bot"):
        store.set(uid, SetInput(title="x"), pepo_actor("terminal:t1"))


def test_closed_items_refuse_writes_but_reopen_and_take_comments(store):
    """bot-items-tables.ts:340-353, bot-items-writes.ts:39-65, specs/bot-items.ts:86."""
    uid = add(store)
    store.close(uid, S.DONE, BOT, note="shipped")
    assert store.get(uid).close_note == "shipped" and store.get(uid).closed_at == T0
    with pytest.raises(ItemError, match=r"is done; reopen it") as e:
        store.set(uid, SetInput(title="later"), BOT)
    assert code(e) == ItemErrorCode.ITEM_CLOSED
    with pytest.raises(ItemError, match="is done; reopen"):
        store.set(uid, SetInput(status=S.NEEDS_YOU, comment="?"), BOT)
    with pytest.raises(ItemError, match="is closed"):
        store.link(uid, ["pr:acme/web#1"], BOT)
    with pytest.raises(ItemError):
        store.close(uid, S.CANCELED, BOT, reason="dup")
    store.comment(uid, "Postmortem filed.", BOT)  # comments go on closed items too
    store.set(uid, SetInput(status=S.WORKING, title="Ship it again"), BOT)  # a reopen
    item = store.get(uid)
    assert (item.status, item.title, item.close_note) == (S.WORKING, "Ship it again", None)
    kinds = [e.kind for e in store.events(uid)][-2:]
    assert kinds == ["status", "edited"]  # the reopen reads first


def test_bot_never_reopens_what_its_owner_canceled(store):
    """bot-items-tables.ts:190-198 and bot-items-owner-cancel.test.ts."""
    uid = add(store)
    store.close(uid, S.CANCELED, OWNER)  # the owner cancels without a reason
    assert store.get(uid).status == S.CANCELED
    with pytest.raises(ItemError, match="Your owner canceled item 1"):
        store.set(uid, SetInput(status=S.PLANNED), BOT)
    mine = add(store)
    store.close(mine, S.CANCELED, BOT, reason="duplicate")
    store.set(mine, SetInput(status=S.PLANNED), BOT)
    assert store.get(mine).status == S.PLANNED


def test_owner_cancel_mail_line(store):
    """bot-items-owner-cancel.test.ts:32-35."""

    def cancel(reason: str | None) -> str:
        uid = add(store)
        store.close(uid, S.CANCELED, OWNER, reason=reason)
        item = store.get(uid)
        ev = store.events(uid)[-1]
        return change_mail([(ev, item)])[1].split("\n")[1]

    assert re.search(r": canceled it \(event [^)]+\)$", cancel(None))
    assert re.search(r': canceled it: "Not needed" \(event [^)]+\)$', cancel("Not needed"))


def test_done_refuses_live_workers_unless_forced(tmp_path, clock):
    """bot-item-close-guard.ts:190-218 (live workers; PRs and waits come later in pepo)."""
    d = FakeDaemon.open(tmp_path)
    add_bot(d.store.conn, "scout")
    states = {"ctx_live": ItemWorkerState.WORKING}
    store = ItemStore(
        d.store, now=clock, worker_states=lambda ids: {i: states[i] for i in ids if i in states}
    )
    uid = add(store)
    store.link(uid, ["dispatch:ctx_live"], BOT)
    with pytest.raises(ItemError, match="still has open work") as e:
        store.close(uid, S.DONE, BOT)
    assert code(e) == ItemErrorCode.ITEM_HAS_OPEN_WORK
    assert "- Live worker: dispatch:ctx_live (working)" in e.value.message
    store.close(uid, S.DONE, BOT, force=True, reason="review only")
    ev = store.events(uid)[-1]
    assert ev.data == {"from": "working", "to": "done", "note": "review only", "forced": True}


# ------------------------------------------------------------------ asks and answers


def test_ask_only_with_needs_you_and_its_limits(store):
    """bot-item-ask.ts:10-63."""
    uid = add(store)
    with pytest.raises(ItemError, match="up to 5 decisions"):
        store.set(uid, SetInput(status=S.NEEDS_YOU, ask=ask(*[f"Q{i}?" for i in range(6)])), BOT)
    nine = tuple(f"o{i}" for i in range(9))
    with pytest.raises(ItemError, match="up to 8 options"):
        store.set(uid, SetInput(status=S.NEEDS_YOU, ask=ask("Q?", options=nine)), BOT)
    with pytest.raises(ItemError, match="its own label"):
        store.set(uid, SetInput(status=S.NEEDS_YOU, ask=ask("Q?", options=("a", "a"))), BOT)
    with pytest.raises(ItemError, match="its own question"):
        store.set(uid, SetInput(status=S.NEEDS_YOU, ask=ask("Q?", "Q?")), BOT)
    two_rec = AskInput(
        questions=[
            Question(
                text="Q?",
                options=[
                    QuestionOption(label="a", recommended=True),
                    QuestionOption(label="b", recommended=True),
                ],
            )
        ]
    )
    with pytest.raises(ItemError, match="recommends one option"):
        store.set(uid, SetInput(status=S.NEEDS_YOU, ask=two_rec), BOT)
    assert store.get(uid).status == S.WORKING
    assert len(store.events(uid)) == 1  # nothing written


def test_ask_text_and_comment_as_context(store):
    """botItemAskText (bot-item-ask.ts:95-107); --comment is the ask's context."""
    uid = add(store)
    a = ask("Which branch?", options=("release/2.3", "main"), rec=0)
    store.set(uid, SetInput(status=S.NEEDS_YOU, comment="Shipped Tuesday.", ask=a), BOT)
    item = store.get(uid)
    assert item.ask is not None and item.ask.context == "Shipped Tuesday."
    assert item.ask.questions[0].options[0].recommended
    ev = store.events(uid)[-2]
    assert ev.kind == "commented"
    assert (
        ev.data["text"]
        == "Shipped Tuesday.\n\nWhich branch?\n   - release/2.3 (recommended)\n   - main"
    )
    assert store.events(uid)[-1].data == {"from": "working", "to": "needs_you"}


def test_owner_answer_moves_needs_you_to_working_and_owes_mail(store):
    """bot-items-owner.ts:52-133 and bot-items-mail-text.ts:131-135."""
    uid = add(store)
    store.set(uid, SetInput(status=S.NEEDS_YOU, ask=ask("Merge now?", "Tag it?")), BOT)
    q = store.get(uid).ask.event_id
    text = answers_text(
        {"questions": [{"text": "Merge now?"}, {"text": "Tag it?"}]},
        {"Merge now?": "Yes", "Tag it?": ["No"]},
    )
    assert text == "Merge now? → Yes\nTag it? → No"
    store.owner_comment(uid, text, question_event_id=q)
    item = store.get(uid)
    assert item.status == S.WORKING and item.ask is None
    comment, moved = store.events(uid)[-2:]
    assert comment.data == {"text": text, "answers": f"e{q}"}
    assert moved.data == {"from": "needs_you", "to": "working", "cause": "answer"}
    assert owed(store) == [comment.id, moved.id]
    (mail,) = store.owed_mail()
    subject, body = change_mail(mail.changes)
    assert subject == 'Your owner updated (item 1 "Ship it")'
    assert f'- item 1 "Ship it": answered your question e{q} (event e{comment.id}):' in body
    assert "Your owner answered your question, and the item is In progress again" in body
    assert "<<<\nMerge now? → Yes\nTag it? → No\n>>>" in body
    assert body.endswith("If nothing needs doing, stay silent with NO_REPLY.")
    # answering the old question once the item moved on is refused
    with pytest.raises(ItemError, match="no longer waiting") as e:
        store.owner_comment(uid, "Yes", question_event_id=q)
    assert code(e) == ItemErrorCode.ITEM_CHANGED
    store.mark_mail_sent(mail.event_ids)
    assert owed(store) == []


def test_answer_to_a_replaced_question_is_refused(store):
    uid = add(store)
    store.set(uid, SetInput(status=S.NEEDS_YOU, ask=ask("Old?")), BOT)
    old = store.get(uid).ask.event_id
    store.set(uid, SetInput(status=S.NEEDS_YOU, ask=ask("New?")), BOT)
    with pytest.raises(ItemError, match="has a new question"):
        store.owner_comment(uid, "Yes", question_event_id=old)


def test_plain_owner_comment_leaves_an_open_ask_waiting(store):
    """bot-items-owner.ts:121-130."""
    uid = add(store)
    store.set(uid, SetInput(status=S.NEEDS_YOU, ask=ask("Merge?")), BOT)
    store.owner_comment(uid, "Looking now.", plain=True)
    assert store.get(uid).status == S.NEEDS_YOU
    store.owner_comment(uid, "Yes")
    assert store.get(uid).status == S.WORKING


# ------------------------------------------------------------------ stale, snooze, groups


def test_stale_rule(store, clock):
    """bot-items.ts:393-413 and bot-items-stale.test.ts: Planned / In progress / Waiting with no
    open work, untouched for stale days; never Needs you or snoozed; None days: never."""
    uid = add(store)
    clock.t = T0 + 5 * DAY_MS - 1
    assert not is_stale(store.get(uid), 5, clock.t)
    clock.t = T0 + 5 * DAY_MS
    item = store.get(uid)
    assert is_stale(item, 5, clock.t) and stale_age_days(item, 5, clock.t) == 5
    assert not is_stale(item, None, clock.t)
    assert group_of(item, 5, clock.t) == ItemGroup.STALE
    asking = add(store)
    store.set(asking, SetInput(status=S.NEEDS_YOU, comment="?"), BOT)
    clock.t += 30 * DAY_MS
    assert not is_stale(store.get(asking), 5, clock.t)
    # pepo's own events never reset the clock, a bot's do
    store.link_started_worker(uid, "ctx", None, None)
    assert store.get(uid).last_activity_at == T0


def test_snooze_rules(store, clock):
    """bot-items-owner.ts:234-286, bot-items-tables.ts:201-262."""
    uid = add(store)
    store.set(uid, SetInput(status=S.NEEDS_YOU, comment="Which?"), BOT)
    assert [e.ref for e in store.needs_you_entries()] == [uid]
    with pytest.raises(ItemError, match="within the next year"):
        store.snooze(uid, T0 - 1)
    with pytest.raises(ItemError, match="within the next year"):
        store.snooze(uid, T0 + 367 * DAY_MS)
    store.snooze(uid, T0 + DAY_MS)
    item = store.get(uid)
    assert group_of(item, 5, T0) == ItemGroup.SNOOZED
    assert store.needs_you_entries() == []
    assert store.events(uid)[-1].data == {"until": T0 + DAY_MS}
    assert item.last_activity_at == T0 and owed(store) == []  # no mail, no stale reset
    # the bot asking again brings it back now
    store.set(uid, SetInput(status=S.NEEDS_YOU, comment="Still?"), BOT)
    assert store.get(uid).snoozed_until is None
    assert [e.kind for e in store.events(uid)][-3:] == ["commented", "unsnoozed", "status"]
    assert store.events(uid)[-2].data == {"early": True}
    store.close(uid, S.DONE, BOT)
    with pytest.raises(ItemError, match="is closed"):
        store.snooze(uid, T0 + DAY_MS)


def test_needs_you_entry_shape(store):
    uid = add(store, title="Hotfix")
    store.set(uid, SetInput(status=S.NEEDS_YOU, ask=ask("Which branch should it target?")), BOT)
    (e,) = store.needs_you_entries()
    assert (e.key, e.kind, e.ref, e.bot_id, e.chat_id) == (
        f"item:{uid}",
        "item",
        uid,
        "bot-scout",
        "bc-scout-home",
    )
    assert e.title == "#1 Which branch should it target?" and e.detail == "Hotfix"
    assert e.source == "scout"


def test_events_are_append_only_with_one_action_per_write(store):
    """bot-items-tables.ts:115-158: the write's first event id is every event's action."""
    uid = add(store)
    store.set(uid, SetInput(status=S.NEEDS_YOU, title="Ship it now", comment="ok?"), OWNER)
    rows = store.conn.execute(
        "SELECT id, kind, action, mail FROM bot_item_events WHERE item_uid=? ORDER BY id", (uid,)
    ).fetchall()
    first = rows[1][0]
    assert [(r[1], r[2], r[3]) for r in rows[1:]] == [
        ("edited", first, "owed"),
        ("commented", first, "owed"),
        ("status", first, "owed"),
    ]
    actor = json.loads(store.conn.execute("SELECT actor FROM bot_item_events").fetchone()[0])
    assert actor == {"kind": "bot", "bot_id": "bot-scout", "chat_id": "bc-scout-home"}
    assert len(store.owed_mail()) == 1  # one write, one mail


def test_link_limit(store):
    """bot-items-link-limit.test.ts:35-53: up to 1000 links; a write crossing it adds none."""
    uid = add(store)
    store.link(uid, [f"file:f{i}" for i in range(ITEM_LIMITS["links"] - 1)], BOT)
    with pytest.raises(ItemError, match="up to 1000 links"):
        store.link(uid, ["file:a", "file:b"], BOT)
    assert len(store.get(uid).links) == ITEM_LIMITS["links"] - 1
    store.link(uid, ["file:a"], BOT)
    with pytest.raises(ItemError, match="up to 1000 links"):
        store.link(uid, ["file:z"], BOT)
