"""ASCII mode for the widgets lane S cleaned (suggestions, automations, item pane, group room):
their i18n hints and placeholders hold "·" and must go through glyphs.sym like the literals did,
or an ambiguous-width terminal still shifts those lines (tests/tui/glyphcheck.py)."""

from __future__ import annotations

import pytest

from pepo.tui import ext
from pepo.tui.fake_client import DEMO_NOW
from pepo.tui.widgets.suggestions import SuggestionsSection
from tests.tui.glyphcheck import assert_glyph_safe, drawn_lines, glyph_mode, stray_chars
from tests.tui.test_automations import automation_client
from tests.tui.test_group_room import MID_CHAIN, RoomClient
from tests.tui.test_items import item_client
from tests.tui.test_people import people_client
from tests.tui.view_host import ViewApp
from tests.waiting import patience


@pytest.fixture(autouse=True)
def _ascii():
    ext.reset_for_tests()
    with glyph_mode("ascii"):
        yield
    ext.reset_for_tests()


async def _settle(pilot, app, text: str) -> None:
    for _ in patience():
        await pilot.pause(0.02)
        if any(text in ln for ln in drawn_lines(app)):
            return
    raise AssertionError(f"{text!r} never drawn:\n" + "\n".join(drawn_lines(app)))


async def test_suggestion_rows():
    sec = SuggestionsSection()
    await sec.load(people_client())
    lines = [r.prompt.plain for r in sec.rows(DEMO_NOW, 60)]
    assert any("more" in ln for ln in lines) and any("dismiss" in ln for ln in lines)
    assert stray_chars(lines, ascii_mode=True) == []


async def test_automation_view():
    from pepo.tui.plugins import automations as plugin_auto

    plugin_auto.register()
    app = ViewApp("automation", "auto_1", client=automation_client(), now=lambda: DEMO_NOW)
    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot, app, "run now")
        assert_glyph_safe(app, ascii_mode=True)


async def test_item_pane():
    from pepo.tui.plugins import items as plugin_items

    plugin_items.register()
    app = ViewApp(
        "item", "item_14", client=item_client(), layout_key="tmux:work", now=lambda: DEMO_NOW
    )
    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot, app, "question 2 of 2")
        # item_pane.NBSP (U+2800, a blank braille indent under option descriptions) predates
        # the glyph rules; it draws nothing but is not ASCII (reported, not changed here)
        assert_glyph_safe(app, ascii_mode=True, allow="\u2800")


async def test_group_room():
    app = ViewApp("group-room", "grp-release", client=RoomClient(MID_CHAIN), layout_key="main")
    async with app.run_test(size=(120, 30)) as pilot:
        await _settle(pilot, app, "wake a bot")
        assert_glyph_safe(app, ascii_mode=True)
