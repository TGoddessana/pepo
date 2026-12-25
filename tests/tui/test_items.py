"""Lane G TUI: the bot Home panel, the item view (ask cards -> bot.item.answer) and the Activity
inbox, on FakeClient with item handlers; plus snapshots of the Home panel and an item with an
open ask. Update snapshots: uv run pytest tests/tui/test_items.py --snapshot-update
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from pepo.contracts.models import (
    ActivityEntry,
    BotItem,
    BotItemEvent,
    ItemActor,
    ItemAsk,
    ItemLink,
    NeedsYouEntry,
    Question,
    QuestionOption,
)
from pepo.contracts.rpc import dump
from pepo.contracts.status import DAY_MS, ItemStatus, ItemWorkerState
from pepo.tui import ext
from pepo.tui.app import PepoApp
from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient, demo_data
from pepo.tui.widgets.tabs import TabArea
from tests.tui.view_host import ViewApp
from tests.waiting import patience

M = 60_000
BOT = ItemActor(kind="bot", bot_id="bot-scout", chat_id="bc-home")


def item(n: int, title: str, status: str, ago_m: int = 5, **kw: Any) -> BotItem:
    at = DEMO_NOW - ago_m * M
    return BotItem(
        uid=f"item_{n}",
        number=n,
        owner_bot_id=kw.pop("bot", "bot-scout"),
        owner_name="scout",
        title=title,
        status=status,  # type: ignore[arg-type]
        chat_id="bc-home",
        last_activity_at=at,
        created_at=at,
        updated_at=at,
        **kw,
    )


ASK = ItemAsk(
    event_id=31,
    context="release/2.3 shipped Tuesday. main already has the new pricing code.",
    questions=[
        Question(
            text="Which branch should the hotfix target?",
            options=[
                QuestionOption(
                    label="release/2.3",
                    description="only the affected production line",
                    recommended=True,
                ),
                QuestionOption(label="main", description="needs the pricing code reverted first"),
                QuestionOption(label="both", description="two PRs, cherry-pick"),
            ],
        ),  # fmt: skip
        Question(
            text="Tag a patch release after merge?",
            options=[QuestionOption(label="yes"), QuestionOption(label="no")],
        ),
    ],
)


def items() -> list[BotItem]:
    return [
        item(14, "Hotfix target branch", "needs_you", 2, ask=ASK, version=4),
        item(12, "Fix checkout total rounding", "working", 4,
             links=[ItemLink(kind="dispatch", ref="dsp_1", title="wk-checkout",
                             state=ItemWorkerState.WORKING)]),
        item(13, "CI on PR 880", "waiting", 30, wait_text="CI", wait_at=DEMO_NOW - 30 * M),
        item(15, "Upgrade zod to v4", "planned", 60),
        item(16, "Old flaky test", "working", 9 * 24 * 60),  # stale (5 days)
        item(17, "Docs typo", "planned", 10, snoozed_until=DEMO_NOW + DAY_MS),
        item(9, "Shipped thing", "done", 600, closed_at=DEMO_NOW - 600 * M),
        item(8, "Dropped thing", "canceled", 900, closed_at=DEMO_NOW - 900 * M),
    ]  # fmt: skip


def events() -> list[BotItemEvent]:
    def ev(i: int, kind: str, ago: int, actor=BOT, **data: Any) -> BotItemEvent:
        return BotItemEvent(id=i, item_uid="item_14", kind=kind, actor=actor, data=data,  # type: ignore[arg-type]
                            at=DEMO_NOW - ago * M)  # fmt: skip

    return [
        ev(29, "made", 40, title="Hotfix target branch", status="working"),
        ev(30, "linked", 20, links=["pr:acme/web#881"]),
        ev(31, "commented", 2, text="release/2.3 shipped Tuesday."),
        ev(32, "status", 2, **{"from": "working", "to": "needs_you"}),
    ]


def item_client() -> FakeClient:
    data = demo_data()
    data["needs_you"].append(
        NeedsYouEntry(
            key="item:item_14",
            kind="item",
            ref="item_14",
            title="#14 Which branch should the hotfix target?",
            detail="Hotfix target branch",
            source="scout",
            bot_id="bot-scout",
            chat_id="bc-home",
            at=DEMO_NOW - 2 * M,
        )
    )
    client = FakeClient(data, now_ms=DEMO_NOW)
    rows = {i.uid: i for i in items()}
    activity = [
        ActivityEntry(id="act_1", kind="needs_you", subject="item:item_14",
                      title="scout needs you · #14 Which branch?", at=DEMO_NOW - 2 * M),
        ActivityEntry(id="act_2", kind="done", subject="item:item_9",
                      title="#9 Shipped thing · done", read=True, at=DEMO_NOW - 600 * M),
        ActivityEntry(id="act_3", kind="failed", subject="agent:a-zod",
                      title="zod-v4 (claude) failed", at=DEMO_NOW - 700 * M),
    ]  # fmt: skip
    client.activity = activity  # type: ignore[attr-defined]

    def item_list(p: dict[str, Any]) -> dict[str, Any]:
        out = [i for i in rows.values() if p.get("include_closed") or i.status not in
               ("done", "canceled")]  # fmt: skip
        return {"items": [dump(i) for i in out]}

    def show(p: dict[str, Any]) -> dict[str, Any]:
        it = next(i for i in rows.values() if i.number == p.get("number") or i.uid == p.get("uid"))
        return {"item": dump(it), "events": [dump(e) for e in events()]}

    def answer(p: dict[str, Any]) -> dict[str, Any]:
        it = next(i for i in rows.values() if i.number == p["number"])
        return dump(it.model_copy(update={"status": ItemStatus.WORKING, "ask": None}))

    def act_list(p: dict[str, Any]) -> dict[str, Any]:
        out = [a for a in activity if not p.get("kind") or a.kind == p["kind"]]
        return {"entries": [dump(a) for a in out]}

    def act_read(p: dict[str, Any]) -> dict[str, Any]:
        for i, a in enumerate(activity):
            if a.id in p["ids"]:
                activity[i] = a.model_copy(update={"read": True})
        return {"ok": True}

    client.handlers.update({
        "bot.item.list": item_list,
        "bot.item.show": show,
        "bot.item.answer": answer,
        "bot.item.comment": lambda p: dump(rows["item_14"]),
        "bot.list": lambda p: {"bots": [{"id": "bot-scout", "stale_days": 5}]},
        "activity.list": act_list,
        "activity.read": act_read,
    })  # fmt: skip
    return client


@pytest.fixture(autouse=True)
def _utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.fixture
def plugin():
    from pepo.tui.plugins import items as plugin_items

    ext.reset_for_tests()
    plugin_items.register()
    ext.REGISTRY.loaded = True
    yield
    ext.reset_for_tests()


def make_app(client: FakeClient | None = None) -> PepoApp:
    return PepoApp(
        client=client or item_client(),
        now=lambda: DEMO_NOW,
        attach=FakeAttachFactory(),
    )


async def ready(pilot) -> None:
    app = pilot.app
    if isinstance(app, PepoApp):
        await asyncio.wait_for(app.loaded.wait(), 5)
    for _ in patience():
        await pilot.pause(0.05)
        if app.query("#bot-home") or app.query("#item-pane .question-card"):
            break
    await pilot.pause(0.2)
    for area in app.query(TabArea):
        for view in area.views.values():
            term = getattr(view, "term", None)
            if term is not None:
                term.flush_now()
    await pilot.pause()


def home_rows(app) -> list[str]:
    from pepo.tui.widgets.bot_home import HomeList

    ol = app.query_one(HomeList)
    return [str(ol.get_option_at_index(i).prompt).rstrip() for i in range(ol.option_count)]


async def test_home_groups_and_opens_an_item(plugin):
    app = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await ready(pilot)
        rows = home_rows(app)
        text = "\n".join(rows)
        assert rows[0].startswith("NEEDS YOU") and rows[0].endswith("3")
        assert "? #14 Which branch should the...  2m" in text
        assert "! Permission · Bash" in text
        assert "● #12 Fix checkout total rounding" in text
        assert "~ #13 CI on PR 880" in text and "until CI" in text
        assert "#16" not in text and "#15" not in text  # stale and planned fold away
        assert "planned 1 · snoozed 1 · stale 1 · closed 2" in text
        home = app.query_one("#bot-home")
        await home.open_ref("n:item:item_14")
        await pilot.pause(0.2)
        assert app.state.layout_value.active_group == "item:item_14"
        for _ in patience():
            await pilot.pause(0.05)
            if app.query("#item-pane .question-card"):
                break
        assert len(app.query("#item-pane .question-card")) == 2

        # a live item change moves rows
        changed = items()[1].model_copy(
            update={"status": ItemStatus.WAITING, "wait_text": "review"}
        )
        await app.client.emit("bot.item.changed", {"item": dump(changed), "event": None})
        await pilot.pause()
        text = "\n".join(home_rows(app))
        assert "~ #12 Fix checkout" in text and "until review" in text


async def test_item_view_answers_the_ask(plugin):
    client = item_client()
    app = ViewApp("item", "item_14", client=client, layout_key="tmux:work", now=lambda: DEMO_NOW)
    async with app.run_test(size=(100, 40)) as pilot:
        await ready(pilot)
        from pepo.tui.widgets.item_pane import ItemPane, QuestionCard

        pane = app.query_one(ItemPane)
        assert pane.number == 14
        # opened by uid: one bot.item.show by uid (ItemRef.uid), no list scan
        assert ("bot.item.show", {"uid": "item_14"}) in client.calls
        assert "bot.item.list" not in client.methods_called()
        cards = list(app.query(QuestionCard))
        assert [c.q.text for c in cards] == [
            "Which branch should the hotfix target?",
            "Tag a patch release after merge?",
        ]
        # nothing picked: refused locally
        await pane.action_send()
        assert "bot.item.answer" not in client.methods_called()
        cards[0].query_one("#q-0").focus()
        await pilot.press("2")
        cards[1].query_one("#q-1-words").value = "only if CI is green"
        await pane.action_send()
        method, params = client.calls[-2]  # answer, then the reload's show
        assert method == "bot.item.answer"
        assert params == {
            "number": 14,
            "answers": {
                "Which branch should the hotfix target?": "main",
                "Tag a patch release after merge?": "only if CI is green",
            },
        }
        # A accepts the recommended answers
        client.calls.clear()
        for c in cards:
            c.picked = []
        cards[1].query_one("#q-1-words").value = ""
        await pane.action_recommended()
        answered = [p for m, p in client.calls if m == "bot.item.answer"]
        assert answered[0]["answers"] == {"Which branch should the hotfix target?": "release/2.3"}


async def test_activity_inbox_filters_marks_read_and_opens(plugin):
    from pepo.tui.plugins.items import _palette, open_inbox
    from pepo.tui.widgets.inbox import Inbox, InboxScreen

    client = item_client()
    app = make_app(client)
    async with app.run_test(size=(160, 45)) as pilot:
        await ready(pilot)
        (entry,) = _palette(app)
        assert entry.title == "Activity"
        open_inbox(app)
        await pilot.pause(0.2)
        assert isinstance(app.screen, InboxScreen)
        inbox = app.screen.query_one(Inbox)
        assert [e.id for e in inbox.entries] == ["act_1", "act_2", "act_3"]
        await inbox.action_filter(1)
        assert inbox.kind == "needs_you" and [e.id for e in inbox.entries] == ["act_1"]
        await client.emit(
            "activity.changed",
            {"unread": 2, "entry": dump(client.activity[2]), "read_ids": []},  # type: ignore[attr-defined]
        )
        assert [e.id for e in inbox.entries] == ["act_1"]  # a failed entry stays out
        await inbox.action_filter(-1)
        await inbox.action_read_all()
        assert all(a.read for a in client.activity)  # type: ignore[attr-defined]
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert not isinstance(app.screen, InboxScreen)
        assert app.state.layout_value.active_group == "item:item_14"


# ------------------------------------------------------------------ snapshots


def test_home_panel_snapshot(snap_compare, plugin):
    """Home: NEEDS YOU (item, permission, question), IN PROGRESS, WAITING, folded counts."""
    assert snap_compare(make_app(), terminal_size=(160, 45), run_before=ready)


def test_item_pane_with_open_ask_snapshot(snap_compare, plugin):
    app = ViewApp("item", "item_14", client=item_client(), layout_key="tmux:work",
                  now=lambda: DEMO_NOW)  # fmt: skip
    assert snap_compare(app, terminal_size=(100, 50), run_before=ready)


async def test_item_view_has_focus_and_takes_keys_at_once(plugin):
    """Hands-on check: in a tmux center pane the item view opened with nothing focused, so `A`
    did nothing until Tab. The first focus must be a question, not the comment box."""
    client = item_client()
    app = ViewApp("item", "item_14", client=client, layout_key="tmux:work", now=lambda: DEMO_NOW)
    async with app.run_test(size=(100, 40)) as pilot:
        await ready(pilot)
        for _ in range(10):
            await pilot.pause()
        from textual.widgets import Input

        assert app.focused is not None and not isinstance(app.focused, Input), app.focused
        await pilot.press("A")
        await pilot.pause()
        assert any(m == "bot.item.answer" for m, _ in client.calls)


async def test_tick_moves_relative_times_in_place(plugin):
    """The app's 30 s tick rewrites the Home and inbox times without a re-render: the same
    option objects, highlight and focus stay. A group change with time renders again."""
    from pepo.tui.plugins.items import open_inbox
    from pepo.tui.widgets.bot_home import HomeList
    from pepo.tui.widgets.inbox import Inbox

    clock = [DEMO_NOW]
    app = PepoApp(client=item_client(), now=lambda: clock[0], attach=FakeAttachFactory())
    async with app.run_test(size=(160, 45)) as pilot:
        await ready(pilot)
        ol = app.query_one(HomeList)
        ol.focus()
        ol.highlighted = ol.get_option_index("i:item_13")
        before = [ol.get_option_at_index(i) for i in range(ol.option_count)]
        assert "#14 Which branch should the...  2m" in "\n".join(home_rows(app))
        clock[0] += 5 * M
        await app._tick()
        await pilot.pause()
        text = "\n".join(home_rows(app))
        assert "#14 Which branch should the...  7m" in text and "#12 Fix checkout" in text
        assert [ol.get_option_at_index(i) for i in range(ol.option_count)] == before
        assert ol.highlighted_option.id == "i:item_13" and app.focused is ol

        open_inbox(app)
        await pilot.pause(0.2)
        inbox = app.screen.query_one(Inbox)
        il = inbox.query_one("#inbox-list")
        assert str(il.get_option("act_1").prompt).rstrip().endswith("7m")
        clock[0] += 60 * M
        await app._tick()
        await pilot.pause()
        assert str(il.get_option("act_1").prompt).rstrip().endswith("1h")
        assert "#14 Which branch should the...  1h" in "\n".join(home_rows(app))  # under the modal

        clock[0] += 2 * DAY_MS  # #17's snooze ends: it moves group, so Home renders again
        await app._tick()
        await pilot.pause()
        assert "snoozed" not in "\n".join(home_rows(app))


async def test_question_context_lines_keep_their_column_next_to_wide_text(plugin, monkeypatch):
    """Hands-on check: in a tmux text capture the line `수정 방식 후보:` of a question's context
    looked one column left of its neighbours. It shared its row with the sidebar's Korean
    worktree comment (`calc.py add 고치기`): a text capture prints a wide character as one
    character though it takes two cells, so that row's later text only looks shifted. On screen
    (cells) every context line starts in the same column, and leading spaces are kept."""
    from rich.cells import cell_len

    from pepo.tui.ext import OpenView

    context = (
        "조사 결과: calc.py 2행 `return a - b` 가 add에서 빼기를 합니다.\n\n수정 방식 후보:\n"
        "1. 한 줄만 고칩니다 (a + b).\n2. 한 줄 수정 + 회귀 테스트. 추천입니다.\n"
        "   - indented by three"
    )
    monkeypatch.setattr(ASK, "context", context)
    client = item_client()
    for w in client.worktrees:
        w.comment = "고치기 calc.py add"
    app = PepoApp(client=client, now=lambda: DEMO_NOW, attach=FakeAttachFactory())
    async with app.run_test(size=(180, 50)) as pilot:
        await ready(pilot)
        await app.open_view(OpenView(kind="item", target="item_14"))
        for _ in patience():
            await pilot.pause(0.05)
            if app.query("#item-pane .question-card"):
                break
        await pilot.pause(0.2)

        def cells(strip) -> str:
            # one character per cell: a wide character is followed by an empty cell
            return "".join(ch + ("\0" if cell_len(ch) == 2 else "") for ch in strip.text)

        screen = [cells(s) for s in app.screen._compositor.render_strips()]
        starts, beside_wide = {}, 0
        for want in ("조사 결과", "수정 방식 후보:", "1. 한 줄만", "2. 한 줄 수정", "- indented"):
            (row,) = [r.replace("\0", "") for r in screen if want in r.replace("\0", "")]
            starts[want] = cell_len(row[: row.index(want)])
            beside_wide += "고치기" in row
        assert beside_wide  # some context row shares its row with the sidebar's Korean comment
        base = starts["조사 결과"]
        assert {starts[k] for k in ("수정 방식 후보:", "1. 한 줄만", "2. 한 줄 수정")} == {base}
        assert starts["- indented"] == base + 3


# ------------------------------------------------------------------ hands-on check 2026-12-11


async def wait_for_rows(pilot, app, text: str) -> list[str]:
    for _ in patience():
        await pilot.pause(0.05)
        if app.query("#home-list") and text in "\n".join(home_rows(app)):
            break
    return home_rows(app)


async def test_home_loads_when_the_app_starts_the_daemon_itself(plugin, monkeypatch):
    """After `pepo daemon stop`, `pepo` starts the daemon itself and Home showed only its tab
    strip: it loaded at mount, while the app had no client yet (AttributeError on None.call).
    Home now loads when the app is connected (ext.CONNECTED)."""
    import pepo.client
    import pepo.tui.app as appmod

    client = item_client()
    monkeypatch.setattr(appmod, "ensure_daemon_running", lambda: time.sleep(0.3))
    monkeypatch.setattr(pepo.client, "AsyncClient", lambda **kw: client)
    app = PepoApp(now=lambda: DEMO_NOW, attach=FakeAttachFactory())
    async with app.run_test(size=(160, 45)) as pilot:
        await ready(pilot)
        rows = await wait_for_rows(pilot, app, "#14 Which branch")
        assert rows and rows[0].startswith("NEEDS YOU") and rows[0].endswith("3")
        assert any("#12 Fix checkout total rounding" in r for r in rows)


async def test_home_reloads_after_a_reconnect(plugin, monkeypatch):
    """Pushes sent while the daemon was away are lost: Home loads again on reconnect."""
    import pepo.tui.app as appmod

    monkeypatch.setattr(appmod, "RETRY_S", 0.05)
    client = item_client()
    app = make_app(client)
    async with app.run_test(size=(160, 45)) as pilot:
        await ready(pilot)
        assert "Deploy window" not in "\n".join(home_rows(app))
        client.fail_connect = True
        app._on_drop()
        await pilot.pause(0.1)
        client.needs_you.append(
            NeedsYouEntry(key="q:late", kind="question", ref="q-late", title="Deploy window?",
                          source="scout", at=DEMO_NOW - M)
        )  # fmt: skip
        client.fail_connect = False
        rows = await wait_for_rows(pilot, app, "Deploy window?")
        assert "Deploy window?" in "\n".join(rows)


async def test_answering_an_item_keeps_its_view_open(plugin):
    """Hands-on check: Enter on a Home row opened the item, `A` answered it, and the center then
    showed another worktree's terminal. The item view stays open (now In progress) and keeps the
    focus while the daemon's events come in: the item leaves Needs you, the bot asks a
    permission, an agent in another worktree changes, and a hidden chat tab focuses its card."""
    from textual.containers import Vertical
    from textual.widgets import Input

    from pepo.tui.widgets.bot_home import HomeList

    client = item_client()
    rows = {i.uid: i for i in items()}

    def answer(p: dict[str, Any]) -> dict[str, Any]:
        rows["item_14"] = rows["item_14"].model_copy(
            update={"status": ItemStatus.WORKING, "ask": None}
        )
        return dump(rows["item_14"])

    async def slow_layout_set(p: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(0.05)  # a real daemon answers later than the fake
        return set_layout(p)

    set_layout = client.handlers["layout.set"]
    client.handlers["layout.set"] = slow_layout_set
    client.handlers["bot.item.answer"] = answer
    client.handlers["bot.item.show"] = lambda p: {"item": dump(rows["item_14"]), "events": []}

    class ChatLike(Vertical):
        def compose(self):
            yield Input(id="card-like")

    old = ext.REGISTRY.views.get("bot-chat")
    ext.register_view("bot-chat", lambda ctx: ChatLike())
    app = make_app(client)
    try:
        async with app.run_test(size=(160, 45)) as pilot:
            await ready(pilot)
            # the bot's chat was opened before (a hidden tab now), and wt-round was selected
            await app.open_view(ext.OpenView("bot-chat", "bc-home", title="scout"))
            await app.open_worktree("wt-round")
            ol = app.query_one(HomeList)
            # the chat had the focus and is hidden now: Textual moves the focus off it when the
            # chat's Hide message is handled, which on a slow machine came after ol.focus()
            for _ in patience():
                await pilot.pause(0.05)
                if not app.focused or not app.query_one(TabArea).in_hidden_view(app.focused):
                    break
            ol.focus()
            for _ in patience():
                await pilot.pause(0.05)
                if app.focused is ol:
                    break
            ol.highlighted = ol.get_option_index("n:item:item_14")
            await pilot.press("enter")
            for _ in patience():
                await pilot.pause(0.05)
                if (
                    app.query("#item-pane .question-card")
                    and app.state.layout_value.active_group == "item:item_14"
                ):
                    break
            assert app.state.layout_value.active_group == "item:item_14"
            area = app.query_one(TabArea)
            assert area.in_active_view(app.focused), app.focused  # not left in the Home list
            await pilot.press("A")
            await pilot.pause(0.2)
            assert any(m == "bot.item.answer" for m, _ in client.calls)

            await client.emit("bot.item.changed", {"item": dump(rows["item_14"]), "event": None})
            perm = NeedsYouEntry(key="perm:1", kind="permission", ref="r1", title="Permission · Bash",
                                 source="scout", bot_id="bot-scout", chat_id="bc-home", at=DEMO_NOW)  # fmt: skip
            client.needs_you = [e for e in client.needs_you if e.key != "item:item_14"] + [perm]
            await client.emit("needs_you.changed", {"entries": [dump(e) for e in client.needs_you]})
            a = next(x for x in client.agents if x.id == "a-round")
            await client.emit(
                "agent.status", {"agent": dump(a.model_copy(update={"last_text": "y"}))}
            )
            app.query_one("#card-like", Input).focus()  # the hidden chat focuses its new card
            for _ in range(10):
                await pilot.pause(0.05)
            assert app.state.layout_value.active_group == "item:item_14"
            assert area.in_active_view(app.focused), app.focused
            assert "● In progress" in str(app.query_one("#item-steps").render())
            assert not app.query("#item-pane .question-card")
    finally:
        if old is None:
            ext.REGISTRY.views.pop("bot-chat", None)
        else:
            ext.REGISTRY.views["bot-chat"] = old
