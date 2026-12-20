"""v2.9 lane 1: the settings page itself. docs/08 section 11 scenes 9 and 16: search like orca,
Enter opens the first result and puts the cursor on the setting; a narrow window shows only the
list; ASCII mode draws nothing broken."""

from __future__ import annotations

import pytest
from textual.widgets import Input, OptionList, Static

from pepo.tui.screens.forms import Choice
from pepo.tui.settings import SearchEntry, SectionSpec
from pepo.tui.settings.screen import SettingsScreen
from pepo.tui.settings.search import search
from tests.tui.glyphcheck import assert_glyph_safe, glyph_mode
from tests.tui.test_people import settle
from tests.tui.v29_lane1_support import (  # noqa: F401
    isolated_env,
    list_ids,
    make_app,
    make_client,
    open_section,
    updates,
)

# ---------------------------------------------------------------------------------- the scoring


def spec(title: str, description: str = "", *entries: SearchEntry) -> SectionSpec:
    return SectionSpec(
        title.lower(), "setup", title, description, factory=lambda ctx: None, search=entries
    )


def top(query: str, specs: list[SectionSpec]) -> list[tuple[str, int]]:
    return [(r.label, r.score) for r in search(query, specs)]


def test_orcas_tiers_pane_title_beats_setting_title_beats_description_beats_keyword():
    specs = [
        spec("Alpha", "has terminal in words", SearchEntry("Beta terminal setting")),
        spec("Terminal"),
        spec("Gamma", "", SearchEntry("Shell", "", ("terminal",))),
        spec("Delta", "", SearchEntry("terminal")),
    ]
    got = top("terminal", specs)
    # pane exact 900, setting exact 700, setting substring 600, description substring 400, keyword
    # exact 300
    assert got == [
        ("Terminal", 900),
        ("Delta › terminal", 700),
        ("Alpha › Beta terminal setting", 600),
        ("Alpha", 400),
        ("Gamma › Shell", 300),
    ]


def test_exact_prefix_substring_inside_a_tier():
    specs = [
        spec("Pane", "", SearchEntry("scroll")),
        spec("Pane2", "", SearchEntry("scroll to bottom")),
        spec("Pane3", "", SearchEntry("the scroll bar")),
    ]
    assert [s for _, s in top("scroll", specs) if s >= 600] == [700, 650, 600]


def test_several_words_match_inside_one_entry_at_100_and_short_words_must_be_whole():
    entry = SearchEntry("Scroll to bottom on input", "Typing or pasting while scrolled up")
    specs = [spec("Terminal", "", entry)]
    assert top("typing scrolled", specs) == [("Terminal › Scroll to bottom on input", 100)]
    assert top("on us", specs) == []  # "us" is short: must be a word, not the start of "up"
    assert top("bottom zzz", specs) == []


def test_one_result_per_title_and_at_most_50_and_phase_rows_are_not_found():
    many = [spec(f"Terminal {i}") for i in range(80)]
    assert len(search("terminal", many)) == 50
    twice = spec("Pane", "", SearchEntry("Same"), SearchEntry("Same"))
    assert [r.label for r in search("same", [twice])] == ["Pane › Same"]
    dim = SectionSpec("git", "workflows", "Git & Source Control", phase="P4")
    assert search("git", [dim]) == []
    assert search("   ", many) == []


# ---------------------------------------------------------------------------------- scene 9


async def test_search_scroll_finds_scrollback_first_and_enter_puts_the_cursor_on_it():
    client = make_client()
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        scr, _ = await open_section(app, pilot, "general")
        await pilot.press("slash")
        await pilot.press(*"scroll")
        await pilot.pause(0.1)
        lst = scr.query_one("#st-list", OptionList)
        labels = [str(lst.get_option_at_index(i).prompt).strip() for i in range(lst.option_count)]
        assert labels[:2] == [
            "Terminal › Scrollback rows",
            "Terminal › Scroll to bottom on input",
        ]
        await pilot.press("enter")
        await settle(pilot, lambda: scr.current == "terminal")
        await settle(pilot, lambda: isinstance(scr.focused, Choice))
        assert scr.focused.id == "c-terminal_scrollback_rows"
        # Esc clears the query first, then closes (docs/08 section 3)
        await pilot.press("escape")
        assert scr.query_one("#st-search", Input).value == ""
        assert [i for i in list_ids(scr) if i and i.startswith("result:")] == []
        await pilot.press("escape")
        await settle(pilot, lambda: not isinstance(app.screen, SettingsScreen))


async def test_a_search_with_no_match_says_so_and_a_pane_result_opens_the_pane():
    client = make_client()
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        scr, _ = await open_section(app, pilot, "general")
        await pilot.press("slash")
        await pilot.press(*"zzzz")
        await pilot.pause(0.1)
        lst = scr.query_one("#st-list", OptionList)
        assert "No settings found" in str(lst.get_option_at_index(0).prompt)
        search_box = scr.query_one("#st-search", Input)
        search_box.value = "automations"
        await pilot.pause(0.1)
        await pilot.press("enter")
        await settle(pilot, lambda: scr.current == "automations")


# ---------------------------------------------------------------------------------- scene 16


@pytest.mark.parametrize("mode", ["unicode", "ascii"])
async def test_a_narrow_window_shows_the_list_then_a_section_and_esc_goes_back(mode):
    with glyph_mode(mode):
        client = make_client()
        app = make_app(client)
        async with app.run_test(size=(80, 24)) as pilot:
            await app.loaded.wait()
            from pepo.tui.settings.screen import open_settings

            open_settings(app)
            await settle(pilot, lambda: isinstance(app.screen, SettingsScreen))
            scr = app.screen
            await pilot.pause(0.3)
            assert scr.has_class("-narrow") and not scr.has_class("-reading")
            assert (
                not scr.query_one("#st-body").display or scr.query_one("#st-body").size.width == 0
            )
            assert scr.query_one("#st-nav").size.width >= 70  # the list takes the window
            assert_glyph_safe(app, ascii_mode=mode == "ascii")
            # move down to Terminal and Enter: the section is shown full width
            lst = scr.query_one("#st-list", OptionList)
            lst.highlighted = lst.get_option_index("terminal")
            await pilot.pause(0.2)
            assert not scr.has_class("-reading")  # moving does not swap the view
            await pilot.press("enter")
            await settle(pilot, lambda: scr.has_class("-reading"))
            await pilot.pause(0.2)
            assert scr.query_one("#st-body").size.width >= 70
            assert not scr.query_one("#st-nav").display
            assert_glyph_safe(app, ascii_mode=mode == "ascii")
            await pilot.press("escape")  # back to the list
            await pilot.pause(0.1)
            assert not scr.has_class("-reading") and scr.query_one("#st-nav").display
            await pilot.press("escape")  # and out
            await settle(pilot, lambda: not isinstance(app.screen, SettingsScreen))


async def test_widening_the_window_shows_both_again():
    client = make_client()
    app = make_app(client)
    async with app.run_test(size=(80, 24)) as pilot:
        scr, _ = await open_section(app, pilot, "terminal")
        assert scr.has_class("-narrow") and scr.has_class("-reading")
        await pilot.resize_terminal(130, 40)
        await pilot.pause(0.3)
        assert not scr.has_class("-narrow") and not scr.has_class("-reading")
        assert scr.query_one("#st-nav").display and scr.query_one("#st-body").display


async def test_the_top_group_has_no_header_and_comes_first():
    from pepo.tui.settings import SectionSpec, register_section

    client = make_client()
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.loaded.wait()
        register_section(
            SectionSpec(
                "onboarding-checklist",
                "top",
                "Onboarding checklist",
                factory=lambda c: Static("x"),
            )
        )
        try:
            from pepo.tui.settings.screen import open_settings

            open_settings(app)
            await settle(pilot, lambda: isinstance(app.screen, SettingsScreen))
            await pilot.pause(0.2)
            ids = list_ids(app.screen)
            # a "top" section is first (this one, or the Setup checklist row when it shows), and
            # no "group:top" header comes before it
            assert ids[0] in ("onboarding-checklist", "setup-guide")
            tops = ids[: ids.index("group:ai")]
            assert "group:top" not in ids and set(tops) <= {"onboarding-checklist", "setup-guide"}
        finally:
            from pepo.tui.settings import REGISTRY

            REGISTRY.sections.pop("onboarding-checklist", None)


# ---------------------------------------------------------------------------------- scene 16, all


@pytest.mark.parametrize("mode", ["unicode", "ascii"])
async def test_every_section_of_lane_1_draws_no_stray_characters_in_a_narrow_window(mode):
    from pepo.tui.fake_bots import SCOUT

    with glyph_mode(mode):
        client = make_client()
        app = make_app(client)
        async with app.run_test(size=(80, 24)) as pilot:
            scr, _ = await open_section(app, pilot, "general")
            for sid in (
                "general",
                "integrations",
                "automations",
                "terminal",
                "advanced",
                "bots",
                f"bot-{SCOUT}",
                f"project-{client.projects[0].id}",
            ):
                await scr.open_section(sid, reading=True)
                await pilot.pause(0.4)
                assert scr.current == sid
                assert_glyph_safe(app, ascii_mode=mode == "ascii")
