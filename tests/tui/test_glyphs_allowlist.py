"""Glyph rules for the Bots screens (tui/glyphs.py, canvas note "glyphs").

(a) Strings: every i18n string passes glyphs.bad_chars. Scope: all of en.json and en.d/*.json
    except en.d/terminal.json, which is the embedded terminal's scroll indicator ("↑ n lines")
    and not a Bots screen (tests/tui/test_terminal_scroll.py pins its text).
(b) Drawing: tests/tui/glyphcheck.py renders a screen (FakeClient + fake_bots.install) and
    checks every drawn character: ASCII, the allowed symbols, Textual's border characters and
    data text only. Applied to the sidebar with bots, the right panel (Home), the bot chat view
    and the New bot screen. A check that fails only because another lane's screen is not rebuilt
    yet is xfail (non-strict) with the file named, so the lanes see it go green after the merge.
(c) ASCII mode (glyphs.set_mode("ascii") + apply_ascii_borders): the same screens draw nothing
    non-ASCII but data text.
"""

from __future__ import annotations

import asyncio
import json
import unicodedata
from pathlib import Path

import pytest
from textual.app import App

import pepo.tui
from pepo.tui import ext, fake_bots, glyphs
from pepo.tui.app import PepoApp
from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient, demo_data
from pepo.tui.plugins import bots as bots_plugin
from pepo.tui.plugins import bots_home as bots_home_plugin
from pepo.tui.plugins import chat as chat_plugin
from pepo.tui.widgets.bot_home_board import BotsBoard
from pepo.tui.widgets.panel import Panel
from pepo.tui.widgets.sidebar import Sidebar
from tests.tui.glyphcheck import (
    assert_glyph_safe,
    border_chars,
    drawn_lines,
    glyph_mode,
    stray_chars,
)
from tests.tui.view_host import ViewApp
from tests.waiting import patience

I18N = Path(pepo.tui.__file__).parent / "i18n"
SKIPPED_FILES = {"terminal.json"}  # see (a)
FILES = [I18N / "en.json", *sorted((I18N / "en.d").glob("*.json"))]


@pytest.fixture(autouse=True)
def _restore_glyph_state():
    """Glyph mode and Textual's border table are process globals: put them back after each test."""
    with glyph_mode("unicode"):
        yield


# ---------------------------------------------------------------------------------- (a) strings


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_i18n_strings_have_only_allowed_characters(path):
    if path.name in SKIPPED_FILES:
        pytest.skip("the terminal's scroll indicator, not a Bots screen")
    data = json.loads(path.read_text(encoding="utf-8"))
    bad = {k: glyphs.bad_chars(v) for k, v in data.items() if isinstance(v, str)}
    bad = {k: v for k, v in bad.items() if v}
    assert bad == {}, f"{path.name}: banned or unlisted characters"


def test_every_i18n_file_is_covered():
    names = {p.name for p in (I18N / "en.d").glob("*.json")}
    assert names == {p.name for p in FILES if p.parent.name == "en.d"}


def test_bad_chars_catches_the_banned_ones():
    assert glyphs.bad_chars("a ● ○ ✓ ✗ ▸ › · b") == []
    assert glyphs.bad_chars("• ‿ ↗ ◦ … ← → ↑ ↓ ◇ – 🙂") == list("•‿↗◦…←→↑↓◇–🙂")


def test_a_data_text_is_not_a_stray_character():
    # CJK and anything the test names as data
    assert stray_chars(["분석 봇 scout é"], data="é") == []
    assert [c for c, *_ in stray_chars(["a … b → c"])] == ["…", "→"]


def test_border_chars_follow_the_mode():
    assert "─" in border_chars() and "╭" in border_chars()
    with glyph_mode("ascii"):
        assert border_chars() <= set("+-|")  # scrollbar blocks are blanked too


# ---------------------------------------------------------------------------------- (b), (c) screens


def _client(*, bots_on: bool = True) -> FakeClient:
    c = FakeClient(demo_data(), now_ms=DEMO_NOW)
    fake_bots.install(c, now_ms=DEMO_NOW, bots_on=bots_on)
    return c


def _app(**kw) -> PepoApp:
    return PepoApp(client=_client(**kw), now=lambda: DEMO_NOW, attach=FakeAttachFactory())


@pytest.fixture
def bots_plugin_loaded():
    ext.reset_for_tests()
    ext.REGISTRY.loaded = True
    bots_plugin.register()
    bots_home_plugin.register()
    chat_plugin.register()
    yield
    ext.reset_for_tests()


async def _loaded(app: PepoApp, pilot) -> None:
    await asyncio.wait_for(app.loaded.wait(), 5)
    await pilot.pause(0.3)


async def sidebar_with_bots(ascii_mode: bool) -> None:
    app = _app()
    async with app.run_test(size=(160, 45)) as pilot:
        await _loaded(app, pilot)
        lines = "\n".join(drawn_lines(app, app.query_one(Sidebar)))
        assert "scout" in lines and "mina" in lines  # the bots are really drawn
        for emoji, plain in glyphs.ICONS.items():
            assert (plain if ascii_mode else emoji) in lines
        assert_glyph_safe(app, widget=app.query_one(Sidebar), ascii_mode=ascii_mode)


async def right_panel_home(ascii_mode: bool) -> None:
    app = _app()
    async with app.run_test(size=(200, 50)) as pilot:
        await _loaded(app, pilot)
        assert_glyph_safe(app, widget=app.query_one(Panel), ascii_mode=ascii_mode)


async def bot_chat_view(ascii_mode: bool) -> None:
    app = ViewApp(
        "bot-chat",
        fake_bots.THREAD_SESSION,
        client=_client(),
        layout_key="main",
        now=lambda: DEMO_NOW,
    )
    async with app.run_test(size=(140, 50)) as pilot:
        for _ in patience():
            await pilot.pause(0.05)
            if any("poor-code" in ln or "GitHub" in ln for ln in drawn_lines(app)):
                break
        await pilot.pause(0.2)
        assert any("scout" in ln for ln in drawn_lines(app)), "the chat did not load"
        assert_glyph_safe(app, ascii_mode=ascii_mode)


async def new_bot_screen(ascii_mode: bool) -> None:
    app = _app(bots_on=False)
    async with app.run_test(size=(160, 45)) as pilot:
        await _loaded(app, pilot)
        bots_plugin.open_new_bot(app)
        await pilot.pause(0.3)
        assert type(app.screen).__name__ == "NewBotScreen"
        # the window only: the terminal behind it draws what its program prints
        window = app.screen.children[0]
        assert_glyph_safe(app, widget=window, ascii_mode=ascii_mode)
        await pilot.press("ctrl+t")
        await pilot.pause(0.3)
        assert type(app.screen).__name__ == "BotTemplatesScreen"
        assert_glyph_safe(app, widget=app.screen.children[0], ascii_mode=ascii_mode)


async def bots_home_board(ascii_mode: bool) -> None:
    app = _app()
    async with app.run_test(size=(160, 45)) as pilot:
        await _loaded(app, pilot)
        await app.show_bots_board()
        for _ in patience():
            await pilot.pause(0.05)
            boards = list(app.query(BotsBoard))
            if boards and boards[0].cards:
                break
        await pilot.pause(0.2)
        board = app.query_one(BotsBoard)
        assert "herald" in "\n".join(drawn_lines(app, board))  # the cards are really drawn
        assert_glyph_safe(app, widget=board, ascii_mode=ascii_mode)


# Each screen is checked in both modes. Unicode mode: only ASCII, the allowed symbols and
# Textual's borders. ASCII mode: nothing but ASCII (and data text), through glyphs.sym and the
# AsciiFilter every app installs (tui/glyphs.py).
SCREENS = {
    "sidebar_with_bots": sidebar_with_bots,
    "right_panel_home": right_panel_home,
    "bots_home_board": bots_home_board,
    "bot_chat_view": bot_chat_view,
    "new_bot_screen": new_bot_screen,
}


@pytest.mark.parametrize("name", SCREENS)
async def test_screen_draws_only_allowed_characters(name, bots_plugin_loaded):
    await SCREENS[name](False)


@pytest.mark.parametrize("name", SCREENS)
async def test_screen_in_ascii_mode_draws_only_ascii(name, bots_plugin_loaded):
    with glyph_mode("ascii"):
        await SCREENS[name](True)


def test_glyph_state_is_restored_between_tests():
    from textual import _border

    assert glyphs.mode() == "unicode"
    assert _border.BORDER_CHARS["round"][0][0] == "╭"


# ---------------------------------------------------------------------------------- the helper


def test_section_icons_are_two_cells_in_both_modes():
    # the same width everywhere: one code point, East Asian Width W, no variation selector
    from rich.cells import cell_len

    for emoji, plain in glyphs.ICONS.items():
        assert len(emoji) == 1 and unicodedata.east_asian_width(emoji) == "W"
        assert cell_len(emoji) == 2 and plain.isascii() and len(plain) == 2
        assert glyphs.bad_chars(emoji)  # still not for other strings


def test_an_emoji_is_never_data():
    # emoji are East Asian Width W like CJK, but a widget must not draw them (canvas rule 4)
    assert [c for c, *_ in stray_chars(["ok 🙂 🚀 done"])] == ["🙂", "🚀"]
    assert stray_chars(["분석 봇 「scout」。"]) == []  # CJK letters and punctuation stay data
    assert stray_chars(["a 🙂 b"], data="🙂") == []  # unless the test names it as data


class _Boxes(App):
    CSS = """
    Horizontal { height: 5; }
    #left { width: 12; }
    #right { width: 20; border: round $accent; }
    """

    def compose(self):
        from textual.containers import Horizontal
        from textual.widgets import Static

        with Horizontal():
            yield Static("분석 봇 데이터", id="left")
            yield Static("right side", id="right")


async def _boxes_lines() -> list[str]:
    from textual.widgets import Static

    app = _Boxes()
    async with app.run_test(size=(40, 6)) as pilot:
        await pilot.pause()
        return drawn_lines(app, app.query_one("#right", Static))


async def test_widget_crop_counts_cells_not_characters():
    # CJK left of the widget takes 2 cells per character: the crop must still hit the widget
    lines = await _boxes_lines()
    assert lines[0].startswith("╭") and lines[0].endswith("╮")
    assert "right side" in lines[1] and "봇" not in "".join(lines)


async def test_glyph_mode_is_not_fooled_by_textual_box_cache():
    # textual._border.get_box is an lru_cache: a box drawn in one mode must not be reused in the
    # other, in either direction
    assert (await _boxes_lines())[0][0] == "╭"
    with glyph_mode("ascii"):
        assert (await _boxes_lines())[0][0] == "+"
    assert (await _boxes_lines())[0][0] == "╭"
