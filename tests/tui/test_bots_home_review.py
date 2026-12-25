"""Lane P review: bugs found in the Bots home board and the sidebar faces, each with its test."""

from __future__ import annotations

from pepo.tui import fake_bots
from pepo.tui.widgets.bot_home_board import BotCard
from tests.chat.conftest import wait_until
from tests.tui.test_bots_home import app_ready, make_app
from tests.waiting import patience


async def test_focus_leaves_the_board_when_a_tab_hides_it():
    """A tab that appears without the user moving the focus (another client, a CLI command) hides
    the board; its cards must not keep the keys (Enter would open a chat, n New bot, a/d answer a
    permission nobody sees)."""
    from pepo.tui.ext import OpenView
    from pepo.tui.state import LAYOUT, add_view_tab
    from pepo.tui.widgets.tabs import TabArea

    app, client = make_app()
    async with app.run_test(size=(160, 44)) as pilot:
        await app_ready(pilot, app)
        area = app.query_one(TabArea)
        mina = next(c for c in app.query(BotCard) if c.ov.bot_id == fake_bots.MINA)
        mina.focus()
        await pilot.pause()
        await app.save_layout(lambda v: add_view_tab(v, OpenView("bot-chat", "chat-x", title="x")))
        await app.apply_changes({LAYOUT})
        # the layout change reaches the screen a little later on a slow machine: wait for it
        await wait_until(lambda: area.switcher.current != "tabs-board")
        assert area.board is not None
        await wait_until(
            lambda: app.focused is None or area.board not in app.focused.ancestors_with_self
        )
        await pilot.press("a", "d")
        await pilot.pause(0.2)
        assert not [c for c in client.calls if c[0] == "chat.permission.respond"]


async def test_the_focused_sidebar_bot_row_keeps_its_state_word():
    """The focus bar took one column of the focused row only, which then lost "needs you" /
    "resting". Every row keeps that column now (test_sidebar.py)."""
    from pepo.tui.widgets.sidebar import Sidebar, SidebarItem

    app, _ = make_app()
    async with app.run_test(size=(160, 44)) as pilot:
        await app_ready(pilot, app)
        sb = app.query_one(Sidebar)
        items = list(sb.list.query(SidebarItem))
        keys = [it.spec.key for it in items]
        sb.list.index = keys.index(f"bot:{fake_bots.MINA}")
        sb.list.focus()
        await pilot.pause(0.1)
        mina = items[keys.index(f"bot:{fake_bots.MINA}")]
        assert mina.has_class("-highlight")
        line = mina.render().plain
        assert line.startswith("› (o_o) mina") and line.rstrip().endswith("needs you"), line


async def test_open_starts_the_system_opener_without_waiting(monkeypatch):
    """[open] must never block the app: webbrowser.open (Textual's App.open_url) waits for
    osascript on macOS and, without a display (ssh + tmux), runs a console browser like lynx in
    the terminal pepo draws in."""
    import sys
    import webbrowser

    from pepo.tui.widgets import bot_home_board
    from pepo.tui.widgets.bot_home_board import ActivityWords
    from tests.tui.test_bots_home import make_client, make_host, ready

    blocking: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **k: blocking.append(url) or True)
    started: list[tuple[str, ...]] = []

    class Proc:
        async def wait(self) -> int:
            return 0

    async def spawn(*args, **kw):
        started.append(args)
        return Proc()

    monkeypatch.setattr(bot_home_board.asyncio, "create_subprocess_exec", spawn)
    app = make_host(make_client())
    async with app.run_test(size=(140, 44)) as pilot:
        board = await ready(pilot, app)
        words = next(w for w in board.query(ActivityWords) if w.url)
        await pilot.click(words)
        for _ in patience():
            await pilot.pause(0.05)
            if started or blocking:
                break
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    assert blocking == []
    assert started == [(opener, words.url)]


async def test_open_without_an_opener_says_so(monkeypatch):
    import webbrowser

    from pepo.tui.widgets import bot_home_board
    from pepo.tui.widgets.bot_home_board import ActivityWords
    from tests.tui.test_bots_home import make_client, make_host, ready

    async def spawn(*args, **kw):
        raise FileNotFoundError(args[0])

    monkeypatch.setattr(webbrowser, "open", lambda *a, **k: True)  # never a real browser

    monkeypatch.setattr(bot_home_board.asyncio, "create_subprocess_exec", spawn)
    app = make_host(make_client())
    notes: list[str] = []
    monkeypatch.setattr(app, "notify", lambda msg, **kw: notes.append(str(msg)))
    async with app.run_test(size=(140, 44)) as pilot:
        board = await ready(pilot, app)
        words = next(w for w in board.query(ActivityWords) if w.url)
        await pilot.click(words)
        for _ in patience():
            await pilot.pause(0.05)
            if notes:
                break
    assert notes and words.url in notes[0]


async def test_a_steady_stream_of_events_still_refreshes_the_board():
    """A working bot sends chat events every few hundred ms (tool_use, tool_result, text). The
    debounce restarted its timer on each one, so the board did not refresh until the bot went
    quiet: the Working card's steps stood still for the whole turn."""
    from tests.tui.test_bots_home import make_client, make_host, ready

    client = make_client()
    app = make_host(client)
    async with app.run_test(size=(140, 44)) as pilot:
        await ready(pilot, app)
        n = len([c for c in client.calls if c[0] == "bot.overview"])
        for _ in range(12):  # 1.2 s of events, 100 ms apart
            await app._on_event("needs_you.changed", 1, {"count": 1, "entries": []})
            await pilot.pause(0.1)
        during = len([c for c in client.calls if c[0] == "bot.overview"]) - n
        assert 1 <= during <= 6, during


async def test_two_activity_redraws_at_once_do_not_double_the_rows():
    """A live bot.activity.entry redraws Just now in its own worker while a load redraws it too;
    both removed the old rows and then both mounted theirs."""
    import asyncio

    from pepo.contracts.models import BotActivityEntry
    from pepo.tui.widgets.bot_home_board import ActivityRow
    from tests.tui.test_bots_home import NOW, make_client, make_host, ready

    app = make_host(make_client())
    async with app.run_test(size=(140, 44)) as pilot:
        board = await ready(pilot, app)
        first = list(board.activity)
        extra = BotActivityEntry(
            id="bact_extra", bot_id=fake_bots.HERALD, kind="tidied", at=NOW + 60_000
        )
        board.activity = [extra, *first]
        one = asyncio.ensure_future(board.render_activity())
        await asyncio.sleep(0)
        board.activity = first[:2]
        two = asyncio.ensure_future(board.render_activity())
        await asyncio.gather(one, two)
        await pilot.pause(0.1)
        assert [r.entry.id for r in board.query(ActivityRow)] == [e.id for e in first[:2]]


async def test_a_load_cancelled_while_it_rebuilds_the_cards_does_not_break_the_next():
    """Loads run as an exclusive worker: a newer load cancels a running one. Cancelled between
    dropping the cards and mounting the new ones, the board kept its old order, so the next load
    with that order looked the cards up in an empty dict (KeyError, the app exits on a worker
    error)."""
    import asyncio

    from tests.tui.test_bots_home import make_client, make_host, ready

    app = make_host(make_client())
    async with app.run_test(size=(140, 44)) as pilot:
        board = await ready(pilot, app)
        three = list(board.overviews)
        board.overviews = three[:2]
        task = asyncio.ensure_future(board.render_all())
        for _ in patience():
            await asyncio.sleep(0)
            if len(board.cards) == 2:  # the new cards are made, mounting them awaits
                break
        assert len(board.cards) == 2
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        board.overviews = three
        await board.render_all()
        await pilot.pause(0.1)
        assert list(board.cards) == [ov.bot_id for ov in three]
        assert len(list(board.query(BotCard))) == 3


async def test_keys_on_a_card_while_the_daemon_is_gone_do_not_crash_the_app():
    """The connection dropped (client.call raises DaemonNotRunning, a ConnectionError): a, d and
    Enter on a card caught only RpcError, so the action raised and Textual quit the app."""
    from pepo.client.client import DaemonNotRunning
    from tests.tui.test_bots_home import focus_card, make_client, make_host, ready

    client = make_client()
    app = make_host(client)
    notes: list[str] = []
    app.notify = lambda msg, **kw: notes.append(str(msg))  # type: ignore[method-assign]
    async with app.run_test(size=(140, 44)) as pilot:
        board = await ready(pilot, app)

        def gone(p):
            raise DaemonNotRunning("connection closed")

        for m in ("chat.permission.respond", "bot.chat.open", "bot.get"):
            client.handlers[m] = gone
        await focus_card(pilot, board, fake_bots.MINA)
        await pilot.press("a")
        await pilot.pause(0.1)
        await focus_card(pilot, board, fake_bots.HERALD)
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert app.is_running
        assert app.return_code is None
        assert len(notes) == 2, notes


def test_a_resting_card_says_the_day_of_an_older_last_activity():
    """A resting card said "Tidied its memory at 23:41" for the day before: read as tonight."""
    import time as _time

    from pepo.contracts.models import BotActivityEntry
    from pepo.tui.widgets.bot_home_board import last_line
    from tests.tui.test_bots_home import NOW

    yesterday = NOW - 30 * 3_600_000  # another day in every time zone
    e = BotActivityEntry(id="bact_t", bot_id="b", kind="tidied", at=yesterday)
    line = last_line(e, NOW)
    assert _time.strftime("%d %b", _time.localtime(yesterday / 1000)) in line, line
    today = BotActivityEntry(id="bact_u", bot_id="b", kind="tidied", at=NOW - 60_000)
    assert last_line(today, NOW) == "Tidied its memory at " + _time.strftime(
        "%H:%M", _time.localtime((NOW - 60_000) / 1000)
    )


async def test_down_from_the_last_card_shows_just_now_at_100x30():
    """At 100x30 Just now is below the cards and the scroll area takes no focus: with the keys
    alone it could not be seen. Down on a card with none below scrolls to the end."""
    from pepo.tui.widgets.bot_home_board import ActivityRow, BotsBoard

    app, _ = make_app()
    async with app.run_test(size=(100, 30)) as pilot:
        await app_ready(pilot, app)
        board = app.query_one(BotsBoard)
        scroll = board.query_one("#board-scroll")
        board.cards[fake_bots.MINA].focus()
        await pilot.pause(0.1)
        await pilot.press("down")  # nothing right below mina: the shorter last row's card
        await pilot.pause(0.1)
        assert app.focused is board.cards[fake_bots.HERALD]
        rows = list(board.query(ActivityRow))
        assert rows and rows[-1].region.y >= scroll.region.bottom  # out of view
        await pilot.press("down")
        await pilot.pause(0.2)
        assert scroll.scroll_y == scroll.max_scroll_y > 0
        assert app.focused is board.cards[fake_bots.HERALD]
        await pilot.press("up")  # to the card above, as before
        await pilot.pause(0.1)
        assert app.focused is board.cards[fake_bots.SCOUT]
        await pilot.press("up")
        await pilot.pause(0.2)
        assert scroll.scroll_y == 0


async def test_notifications_show_outside_words_as_they_are():
    """The daemon's error text and a connector's url went into App.notify with markup on:
    "[req-1]" vanished and "[/b]" raised MarkupError when the toast was drawn."""
    from pepo.contracts.rpc import ErrorCode, RpcError
    from tests.tui.test_bots_home import focus_card, make_client, make_host, ready

    client = make_client()
    app = make_host(client)
    notes: list[tuple[str, dict]] = []
    app.notify = lambda msg, **kw: notes.append((str(msg), kw))  # type: ignore[method-assign]

    def refused(p):
        raise RpcError(ErrorCode.NOT_FOUND, "no open request [req-mina-1] a[/b]c")

    client.handlers["chat.permission.respond"] = refused
    async with app.run_test(size=(140, 44)) as pilot:
        board = await ready(pilot, app)
        await focus_card(pilot, board, fake_bots.MINA)
        await pilot.press("a")
        await pilot.pause(0.1)
    assert len(notes) == 1
    msg, kw = notes[0]
    assert "[req-mina-1] a[/b]c" in msg
    assert kw.get("markup") is False


async def test_every_call_the_board_makes_fits_the_contract():
    """chat.permission.respond takes decision as a PermissionDecision object. The board sent the
    bare string, which FakeClient took and a real daemon refused ("invalid params"), found in the
    hands-on run: a on mina's card answered nothing."""
    from pepo.contracts.rpc import METHODS
    from tests.tui.test_bots_home import focus_card, make_client, make_host, ready

    client = make_client()
    app = make_host(client)
    async with app.run_test(size=(140, 44)) as pilot:
        board = await ready(pilot, app)
        await focus_card(pilot, board, fake_bots.MINA)
        await pilot.press("d")
        await pilot.pause(0.1)
        await focus_card(pilot, board, fake_bots.SCOUT)
        await pilot.press("enter")
        await pilot.pause(0.2)
    assert any(m == "chat.permission.respond" for m, _ in client.calls)
    for method, params in client.calls:
        if method in METHODS:
            METHODS[method][0].model_validate(params)  # raises on a shape the daemon refuses
