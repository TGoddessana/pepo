"""Lane P: the Bots home board (cards, a/d on a permission card, Enter, Just now, live entries,
no bots, narrow layout) and the sidebar faces."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest
from rich.text import Text
from textual.widgets import Static

from pepo.contracts.models import BotActivityEntry
from pepo.contracts.rpc import ErrorCode, RpcError, dump
from pepo.tui import fake_bots, glyphs
from pepo.tui.fake_client import DEMO_NOW, FakeClient
from pepo.tui.widgets.bot_home_board import (
    ActionButton,
    ActivityRow,
    BotCard,
    BotsBoard,
    last_line,
    phrase,
)
from tests.tui.view_host import ViewApp
from tests.waiting import patience

NOW = fake_bots.DEMO_NOW if hasattr(fake_bots, "DEMO_NOW") else DEMO_NOW
M = 60_000


@pytest.fixture(autouse=True)
def _utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def make_client(bots_on: bool = True) -> FakeClient:
    client = FakeClient({}, now_ms=NOW)
    fake_bots.install(client, now_ms=NOW, bots_on=bots_on)
    return client


def make_host(client: FakeClient) -> ViewApp:
    return ViewApp("bots", "home", client=client, now=lambda: NOW)


async def ready(pilot, app: ViewApp) -> BotsBoard:
    for _ in patience():
        await pilot.pause(0.05)
        boards = list(app.query(BotsBoard))
        if boards and boards[0]._loaded and boards[0].cards is not None:
            await pilot.pause(0.05)
            return boards[0]
    raise AssertionError("the board did not load")


def plain(w: Static) -> str:
    r = w.content
    return r.plain if isinstance(r, Text) else str(r)


def card(board: BotsBoard, bot_id: str) -> BotCard:
    return board.cards[bot_id]


def card_text(c: BotCard) -> str:
    return "\n".join(
        plain(s) for s in c.query(Static) if s.display and not isinstance(s, ActionButton)
    )


# ------------------------------------------------------------------ cards


async def test_cards_render_three_states():
    app = make_host(make_client())
    async with app.run_test(size=(120, 44)) as pilot:
        board = await ready(pilot, app)
        assert list(board.cards) == [fake_bots.SCOUT, fake_bots.MINA, fake_bots.HERALD]
        scout = card_text(card(board, fake_bots.SCOUT))
        assert "scout" in scout and "Reviews pull requests" in scout
        assert "● Working · 2m" in scout
        assert "Reading the README of poor-code#2" in scout
        assert "✓ Read the issue" in scout and "✓ Checked the README" in scout
        assert "▸ Writing the answer" in scout
        assert "Listens on GitHub poor-code · Slack #general" in scout
        mina = card_text(card(board, fake_bots.MINA))
        assert "● Needs you" in mina and "gh issue list --label bug" in mina
        assert card(board, fake_bots.MINA).has_class("-needs")
        assert card(board, fake_bots.MINA).query(".card-actions").first().display
        assert not card(board, fake_bots.SCOUT).query(".card-actions").first().display
        herald = card_text(card(board, fake_bots.HERALD))
        assert "○ Resting" in herald
        assert "Tidied its memory at" in herald and "archived 2 finished notes" in herald
        assert "Next run · " in herald and "Weekly summary" in herald
        assert "Listens on Telegram pepo group" in herald
        summary = plain(board.query_one(".board-summary", Static))
        assert summary == "1 working · 1 needs you · 1 resting"


async def test_summary_title():
    app = make_host(make_client())
    async with app.run_test(size=(120, 44)) as pilot:
        board = await ready(pilot, app)
        assert plain(board.query_one(".board-title", Static)) == "Your bots today"


# ------------------------------------------------------------------ allow / deny / enter


async def focus_card(pilot, board: BotsBoard, bot_id: str) -> None:
    card(board, bot_id).focus()
    await pilot.pause()


@pytest.mark.parametrize(("key", "decision"), [("a", "allow_once"), ("d", "deny")])
async def test_allow_and_deny_on_minas_card(key, decision):
    client = make_client()
    app = make_host(client)
    async with app.run_test(size=(120, 44)) as pilot:
        board = await ready(pilot, app)
        await focus_card(pilot, board, fake_bots.MINA)
        await pilot.press(key)
        await pilot.pause()
        calls = [p for m, p in client.calls if m == "chat.permission.respond"]
        assert calls == [
            {
                "chat_id": fake_bots.MINA_SESSION,
                "request_id": "req-mina-1",
                "decision": {"decision": decision},
            }
        ]


async def test_allow_does_nothing_on_other_cards():
    client = make_client()
    app = make_host(client)
    async with app.run_test(size=(120, 44)) as pilot:
        board = await ready(pilot, app)
        await focus_card(pilot, board, fake_bots.SCOUT)
        await pilot.press("a", "d")
        await pilot.pause()
        assert not [c for c in client.calls if c[0] == "chat.permission.respond"]


async def layout_tabs(client: FakeClient) -> list[tuple[str, str]]:
    res = await client.call("layout.get", {"key": "main"})
    value = (res.get("layout") or res).get("value") or {}
    return [(tb["kind"], tb["target"]) for g in value.get("groups", []) for tb in g["tabs"]]


async def test_enter_opens_the_chat_the_bot_works_in():
    client = make_client()
    app = make_host(client)
    async with app.run_test(size=(120, 44)) as pilot:
        board = await ready(pilot, app)
        await focus_card(pilot, board, fake_bots.SCOUT)
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert ("bot-chat", fake_bots.THREAD_SESSION) in await layout_tabs(client)


async def test_enter_on_a_resting_bot_opens_its_home_chat():
    client = make_client()
    client.handlers["bot.chat.open"] = lambda p: {
        "bot_chat": {
            "id": "bc-herald-home",
            "bot_id": fake_bots.HERALD,
            "chat_session_id": "chat-herald-home",
            "kind": "home",
            "created_at": NOW,
        },
        "chat": {"id": "chat-herald-home", "cwd": "/b", "created_at": NOW, "updated_at": NOW},
    }
    app = make_host(client)
    async with app.run_test(size=(120, 44)) as pilot:
        board = await ready(pilot, app)
        await focus_card(pilot, board, fake_bots.HERALD)
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert ("bot-chat", "chat-herald-home") in await layout_tabs(client)


async def test_arrows_move_between_cards():
    app = make_host(make_client())
    async with app.run_test(size=(120, 44)) as pilot:
        board = await ready(pilot, app)
        await focus_card(pilot, board, fake_bots.SCOUT)
        await pilot.press("right")
        assert app.focused is card(board, fake_bots.MINA)
        await pilot.press("right", "left")
        assert app.focused is card(board, fake_bots.MINA)


async def test_n_opens_new_bot():
    from pepo.tui.screens.new_bot import NewBotScreen

    app = make_host(make_client())
    async with app.run_test(size=(120, 44)) as pilot:
        board = await ready(pilot, app)
        await focus_card(pilot, board, fake_bots.SCOUT)
        await pilot.press("n")
        await pilot.pause()
        assert isinstance(app.screen, NewBotScreen)


# ------------------------------------------------------------------ Just now


def entry(kind: str, **kw: Any) -> BotActivityEntry:
    return BotActivityEntry(id=f"bact_{kind}", bot_id="b", kind=kind, at=NOW, **kw)  # type: ignore[arg-type]


def words(e: BotActivityEntry) -> str:
    return phrase(e)[0].plain


def test_phrases_for_every_kind():
    assert (
        words(
            entry(
                "asked",
                connector_kind="slack",
                place_label="#general",
                is_owner=True,
                quote="check the poor-code README",
            )
        )
        == 'was asked in Slack #general "check the poor-code README"'
    )
    assert (
        words(entry("asked", connector_kind="telegram", place_label="pepo group", who="Dana"))
        == "got a question from Dana in Telegram pepo group"
    )
    text, url = phrase(
        entry("posted", connector_kind="github", place_label="poor-code#3", url="https://x.dev/3")
    )
    assert text.plain == "answered on GitHub poor-code#3 [open]" and url == "https://x.dev/3"
    text, url = phrase(entry("posted", connector_kind="github", place_label="poor-code#3"))
    assert text.plain == "answered on GitHub poor-code#3" and url is None
    assert (
        words(entry("post_failed", connector_kind="slack", place_label="#ops", title="no access"))
        == 'could not post to Slack #ops "no access"'
    )
    assert (
        words(entry("suggested", count=1, title="Pick the repos to review"))
        == 'looked around and left 1 suggestion "Pick the repos to review"'
    )
    assert words(entry("suggested", count=3)) == "looked around and left 3 suggestions"
    assert (
        words(entry("tidied", title="Archived 2 notes")) == 'tidied its memory "Archived 2 notes"'
    )
    assert (
        words(entry("automation_done", title="Morning summary", ok=True))
        == 'left the result of "Morning summary" as a note'
    )
    assert (
        words(entry("automation_done", title="Morning summary", ok=False))
        == 'could not finish "Morning summary"'
    )
    assert words(entry("needs_you", title="Which repo?")) == "needs you: Which repo?"
    assert (
        words(entry("access_requested", who="Kim", connector_kind="slack", place_label="#dev"))
        == "Kim asked for access Slack #dev"
    )


def test_someone_elses_words_are_shortened_and_never_markup():
    long = "[bold red]boom[/] " + "x" * 300 + "\nsecond line"
    text, _ = phrase(entry("asked", who="[link=x]Eve[/]", quote=long, connector_kind="slack"))
    assert "[bold red]boom[/]" in text.plain and "[link=x]Eve[/]" in text.plain
    assert "\n" not in text.plain and len(text.plain) < 200
    assert text.plain.rstrip('"').endswith("...")


def test_last_line_in_words():
    e = entry("tidied", title="Archived 2 finished notes", count=2)
    assert last_line(e, NOW) == "Tidied its memory at 12:00 and archived 2 finished notes".replace(
        "12:00", time.strftime("%H:%M", time.localtime(NOW / 1000))
    )
    assert last_line(None, NOW) == "Waiting for its first job"


async def test_just_now_rows():
    app = make_host(make_client())
    async with app.run_test(size=(140, 44)) as pilot:
        board = await ready(pilot, app)
        rows = list(board.query(ActivityRow))
        assert len(rows) == 5
        lines = [" ".join(plain(s) for s in r.query(Static)) for r in rows]
        assert any(
            "scout" in ln and 'was asked in Slack #general "check the poor-code README"' in ln
            for ln in lines
        )
        assert any(
            "mina" in ln and "got a question from Dana in Telegram pepo group" in ln for ln in lines
        )
        assert any("answered on GitHub poor-code#3 [open]" in ln for ln in lines)
        assert any("herald" in ln and "left 1 suggestion" in ln for ln in lines)
        assert any('left the result of "Morning summary" as a note' in ln for ln in lines)
        hh = time.strftime("%H:%M", time.localtime((NOW - 2 * M) / 1000))
        assert lines[0].startswith(hh)


async def test_live_entry_appends_and_refreshes_overview():
    client = make_client()
    app = make_host(client)
    async with app.run_test(size=(140, 44)) as pilot:
        board = await ready(pilot, app)
        before = len(list(board.query(ActivityRow)))
        calls_before = len([c for c in client.calls if c[0] == "bot.overview"])
        new = BotActivityEntry(
            id="bact_new",
            bot_id=fake_bots.HERALD,
            kind="tidied",
            at=NOW + M,
            title="Archived 1 note",
        )
        await app._on_event("bot.activity.entry", 1, {"entry": dump(new)})
        await pilot.pause(0.1)
        rows = list(board.query(ActivityRow))
        assert len(rows) == before + 1
        assert rows[0].entry.id == "bact_new"
        await pilot.pause(0.6)
        assert len([c for c in client.calls if c[0] == "bot.overview"]) > calls_before


async def test_events_are_debounced_into_one_overview_call():
    client = make_client()
    app = make_host(client)
    async with app.run_test(size=(140, 44)) as pilot:
        board = await ready(pilot, app)
        n = len([c for c in client.calls if c[0] == "bot.overview"])
        for _ in range(5):
            await app._on_event("needs_you.changed", 1, {"count": 1, "entries": []})
        await pilot.pause(0.7)
        assert len([c for c in client.calls if c[0] == "bot.overview"]) == n + 1
        assert board.cards


# ------------------------------------------------------------------ no bots / old daemon


async def test_no_bots_shows_the_intro_and_new_bot():
    from pepo.tui.widgets.bot_intro import BotIntro

    client = make_client(bots_on=False)
    app = make_host(client)
    async with app.run_test(size=(120, 40)) as pilot:
        board = await ready(pilot, app)
        assert board.query_one("#board-empty").display
        assert not board.query_one("#board-grid").display
        assert list(board.query(BotIntro))
        hint = plain(board.query_one(".empty-hint", Static))
        assert "n" in hint and "New bot" in hint
        assert not list(board.query(BotCard))


async def test_daemon_without_v26_methods_still_shows_cards():
    client = make_client()

    def gone(p: dict[str, Any]) -> Any:
        raise RpcError(ErrorCode.METHOD_NOT_FOUND, "no such method")

    client.handlers["bot.overview"] = gone
    client.handlers["bot.activity.list"] = gone
    client.handlers["needs_you.list"] = lambda p: {
        "entries": [dump(e) for e in fake_bots.needs(NOW)]
    }
    app = make_host(client)
    async with app.run_test(size=(120, 44)) as pilot:
        board = await ready(pilot, app)
        assert board.legacy
        assert list(board.cards) == [fake_bots.SCOUT, fake_bots.MINA, fake_bots.HERALD]
        assert "● Needs you" in card_text(card(board, fake_bots.MINA))
        assert "● Working" in card_text(card(board, fake_bots.SCOUT))
        assert "○ Resting" in card_text(card(board, fake_bots.HERALD))
        assert not list(board.query(ActivityRow))


# ------------------------------------------------------------------ layout and glyphs


@pytest.mark.parametrize(("size", "cols"), [((160, 44), 3), ((100, 30), 2), ((60, 30), 2)])
async def test_layout_has_no_overflow(size, cols):
    app = make_host(make_client())
    async with app.run_test(size=size) as pilot:
        board = await ready(pilot, app)
        scroll = board.query_one("#board-scroll")
        assert scroll.virtual_size.width <= scroll.size.width, (
            scroll.virtual_size,
            scroll.size,
        )
        regions = [c.region for c in board.cards.values()]
        for r in regions:
            assert r.x >= scroll.region.x and r.right <= scroll.region.right, (r, scroll.region)
        assert len({r.y for r in regions}) == -(-3 // board.columns)
        if size[0] >= 100:
            assert board.columns >= 2


@pytest.mark.parametrize("size", [(160, 44), (100, 30)])
async def test_every_drawn_character_is_allowed(size):
    app = make_host(make_client())
    async with app.run_test(size=size) as pilot:
        board = await ready(pilot, app)
        seen: set[str] = set()
        for w in board.query(Static):
            seen.update(plain(w))
        box = set("─│╭╮╰╯┌┐└┘├┤┬┴┼━┃┏┓┗┛")
        bad = [c for c in glyphs.bad_chars("".join(seen)) if c not in box]
        assert bad == []
        # what Textual draws, line by line (borders aside)
        svg_lines = [
            "".join(seg.text for seg in strip) for strip in app.screen._compositor.render_strips()
        ]
        drawn = set("".join(svg_lines))
        assert [c for c in glyphs.bad_chars("".join(drawn)) if c not in box] == []


def test_i18n_strings_pass_glyph_check():
    import json
    from pathlib import Path

    import pepo.tui

    path = Path(pepo.tui.__file__).parent / "i18n" / "en.d" / "bots_home.json"
    for key, text in json.loads(path.read_text()).items():
        assert glyphs.bad_chars(text) == [], key


# ------------------------------------------------------------------ in the app


def make_app(*, demo: bool = False):
    from pepo.tui.app import PepoApp
    from pepo.tui.fake_client import FakeAttachFactory, demo_data

    client = FakeClient(demo_data() if demo else {}, now_ms=NOW)
    fake_bots.install(client, now_ms=NOW)
    return PepoApp(client=client, now=lambda: NOW, attach=FakeAttachFactory()), client


async def app_ready(pilot, app) -> None:
    await asyncio.wait_for(app.loaded.wait(), 5)
    for _ in patience():
        await pilot.pause(0.05)
        if app.query(BotCard):
            break
    await pilot.pause(0.1)


async def test_fresh_start_shows_the_board_instead_of_no_terminal():
    from pepo.tui.widgets.statusbar import StatusBar
    from pepo.tui.widgets.tabs import TabArea

    app, _ = make_app()
    async with app.run_test(size=(160, 44)) as pilot:
        await app_ready(pilot, app)
        area = app.query_one(TabArea)
        assert area.switcher.current == "tabs-board"
        assert len(app.query(BotCard)) == 3
        area.focus_active()
        await pilot.pause()
        assert isinstance(app.focused, BotCard)
        hints = [k for k, _ in app.query_one(StatusBar).hints]
        assert hints == ["Enter", "a", "n", "^K", "?"]


async def test_sidebar_row_and_palette_open_the_board_over_the_tabs():
    from pepo.tui.widgets.palette import collect
    from pepo.tui.widgets.sidebar import Sidebar, SidebarItem
    from pepo.tui.widgets.tabs import TabArea

    app, _ = make_app(demo=True)
    async with app.run_test(size=(160, 44)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        await pilot.pause(0.3)
        area = app.query_one(TabArea)
        assert area.switcher.current != "tabs-board"  # a terminal tab is open
        await app.on_sidebar_selected(Sidebar.Selected("nav-home", "", ""))
        await app_ready(pilot, app)
        assert area.switcher.current == "tabs-board"
        marked = [i.spec.key for i in app.query(SidebarItem) if i.is_open]
        assert marked == ["nav:home"]
        # picking a tab brings the terminal back
        await app.select_tab(area.group.tabs[0].id)
        await pilot.pause()
        assert area.switcher.current != "tabs-board"
        marked = [i.spec.key for i in app.query(SidebarItem) if i.is_open]
        assert marked == [f"wt:{app.state.layout_value.active_group}"]
        items = {i.key: i for i in collect(app)}
        assert items["act:bots-home"].title == "Bots home"
        await items["act:bots-home"].run(app)
        await pilot.pause(0.2)
        assert area.switcher.current == "tabs-board"


async def test_sidebar_rows_have_faces_and_state_words():
    from pepo.tui.plugins.bots import section_of

    app, client = make_app()
    base = client.handlers["bot.get"]

    def get(p):
        out = base(p)
        if out["bot"]["id"] == fake_bots.SCOUT:
            out["chat_status"] = {"chat-scout-home": "working"}
        return out

    client.handlers["bot.get"] = get
    async with app.run_test(size=(160, 44)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        await pilot.pause(0.2)
        sec = section_of(app)
        rows = {r.key: r for r in sec.rows(NOW)}
        header = rows["sec:bots"]
        assert header.kind == "bots-header" and header.selectable
        got = {
            k: (r.lines[0][0].plain, r.lines[0][1].plain)
            for k, r in rows.items()
            if k.startswith("bot:")
        }
        assert got == {
            "bot:bot-scout": ("(^_^) scout", "working"),
            "bot:bot-mina": ("(o_o) mina", "needs you"),
            "bot:bot-herald": ("(-_-) herald", "resting"),
        }
        assert rows["bot:bot-mina"].lines[0][1].style == "#e3b341"
        for r in rows.values():
            for left, right in r.lines:
                bad = glyphs.bad_chars(left.plain + right.plain)
                assert not set(bad) - set(glyphs.ICONS)  # section titles start with an icon


async def test_ascii_mode_draws_only_ascii_in_the_cards():
    glyphs.set_mode("ascii", "test")
    try:
        app = make_host(make_client())
        async with app.run_test(size=(140, 44)) as pilot:
            board = await ready(pilot, app)
            text = "".join(plain(w) for w in board.query(Static))
            assert [c for c in text if ord(c) > 127] == []
            assert "* Needs you" in text and "o Resting" in text and "v Read the issue" in text
    finally:
        glyphs.set_mode("unicode", "default")


# ------------------------------------------------------------------ snapshots (the whole app)


@pytest.mark.parametrize("size", [(160, 44), (100, 30)])
def test_board_snapshot(snap_compare, size):
    app, _ = make_app()

    async def run_before(pilot):
        await app_ready(pilot, app)
        app.query_one("TabArea").focus_active()
        await pilot.pause(0.2)

    assert snap_compare(app, terminal_size=size, run_before=run_before)
