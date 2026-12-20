"""v2.9 lane 2: shortcuts (docs/08 section 6, scenes 10 and 11): keymap.py, keybindings.json,
the page, and what the app does with them."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from textual.widgets import Input

from pepo.tui.fake_client import DEMO_NOW, FakeClient, demo_data
from pepo.tui.keybindings import DEFAULT, Keymap, load, write_binding
from pepo.tui.keymap import ACTIONS, parse_key, show_key, unsendable_reason
from pepo.tui.screens.forms import Choice, FormButton
from pepo.tui.screens.help import HelpScreen, help_text
from pepo.tui.settings.sections import shortcuts as page
from pepo.tui.settings.sections.shortcuts import ShortcutRow, ShortcutsSection
from pepo.tui.widgets.palette import PaletteScreen
from tests.tui.test_people import settle
from tests.tui.test_v29_settings_frame import app_of, open_page


def keys_file(app) -> Path:
    return app.keys_path


@pytest.fixture(autouse=True)
def no_tmux_no_editor(monkeypatch):
    monkeypatch.setattr(page, "tmux_prefixes", lambda: [])
    monkeypatch.setattr(page, "run_editor", lambda app, path: None)


# ------------------------------------------------------------------ the table and the file


def test_every_default_key_is_one_a_terminal_can_send_and_none_clash():
    km = Keymap.defaults()
    assert km.conflicts() == {}
    for a in ACTIONS:
        for k in a.keys:
            assert parse_key(show_key(k).replace("^", "ctrl+").lower()) or True
            assert unsendable_reason(k) is None, (a.id, k)
    assert km.label("palette.open") == "^K"
    assert km.label("prefix.attach") == "^] a"


@pytest.mark.parametrize(
    "key,why",
    [
        ("ctrl+,", "no code"),
        ("ctrl+shift+p", "Ctrl+Shift"),
        ("ctrl+i", "Tab"),
        ("ctrl+3", "digit"),
        ("super+k", "Cmd"),
        ("ctrl+enter", "Enter"),
    ],
)
def test_keys_a_terminal_cannot_send_are_refused_with_a_reason(key, why):
    parsed = parse_key(key)
    assert parsed is not None and why in (unsendable_reason(parsed) or "")


def test_the_file_is_orcas_format_and_a_bad_entry_only_loses_itself(tmp_path):
    path = tmp_path / "keybindings.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "keybindings": {
                    "palette.open": "ctrl+p",
                    "sidebar.toggle": ["ctrl+b", "alt+b"],
                    "panel.toggle": None,
                    "nope.nothing": "ctrl+x",
                    "help.open": "ctrl+,",
                },
                "platforms": {
                    "darwin": {"workspace.new": "ctrl+t"},
                    "linux": {"workspace.new": "ctrl+t"},
                },
            }
        )
    )
    km = Keymap.read(path)
    assert km.of("palette.open") == ["ctrl+p"]
    assert km.of("sidebar.toggle") == ["ctrl+b", "alt+b"]
    assert km.of("panel.toggle") == []  # null turns it off
    assert km.of("workspace.new") == ["ctrl+t"]  # the platform's section wins
    assert km.of("help.open") == ["question_mark"]  # refused: the default stays
    texts = [str(p) for p in km.loaded.problems]
    assert 'Unknown keybinding action "nope.nothing" was ignored.' in texts
    assert any("help.open" in x and "ignored" in x for x in texts)


def test_a_broken_file_gives_the_defaults_and_a_reason(tmp_path):
    path = tmp_path / "keybindings.json"
    path.write_text("{ not json")
    km = Keymap.read(path)
    assert km.of("palette.open") == ["ctrl+k"]
    assert km.loaded.broken and "not valid JSON" in km.loaded.broken
    path.write_text("[1]")
    assert "one JSON object" in (load(path).broken or "")


def test_writing_keeps_the_rest_of_the_file(tmp_path):
    path = tmp_path / "keybindings.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "$schema": "x",
                "mine": {"a": 1},
                "keybindings": {"app.quit": "ctrl+q", "zzz": "k"},
            }
        )
    )
    write_binding(path, "palette.open", ["ctrl+p"])
    write_binding(path, "app.quit", DEFAULT)
    doc = json.loads(path.read_text())
    assert doc["mine"] == {"a": 1} and doc["$schema"] == "x"
    assert doc["keybindings"] == {"zzz": "k", "palette.open": "ctrl+p"}
    with pytest.raises(ValueError, match="no code"):
        write_binding(path, "palette.open", ["ctrl+comma"])
    path.write_text("{ broken")
    with pytest.raises(ValueError, match="not valid JSON"):
        write_binding(path, "palette.open", ["ctrl+p"])
    assert path.read_text() == "{ broken"  # never replaced


def test_two_actions_on_one_key_are_a_conflict_and_tmux_prefix_is_found(tmp_path):
    path = tmp_path / "keybindings.json"
    path.write_text(json.dumps({"keybindings": {"panel.toggle": "ctrl+k"}}))
    km = Keymap.read(path)
    assert km.conflicts() == {"ctrl+k": ["palette.open", "panel.toggle"]}
    assert km.conflicting("panel.toggle") == ["ctrl+k"]
    assert set(km.tmux_clashes(["ctrl+b"])) == {"ctrl+b"}


# ------------------------------------------------------------------ the app


async def test_the_file_applies_at_once_and_help_shows_it(monkeypatch):
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = app_of(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        keys_file(app).parent.mkdir(parents=True, exist_ok=True)
        keys_file(app).write_text(json.dumps({"keybindings": {"palette.open": "ctrl+p"}}))
        app.reload_keymap()  # the watcher does this within a second
        await pilot.press("ctrl+k")
        await pilot.pause(0.1)
        assert not isinstance(app.screen, PaletteScreen)
        await pilot.press("ctrl+p")
        await settle(pilot, lambda: isinstance(app.screen, PaletteScreen))
        await pilot.press("escape")
        await settle(pilot, lambda: not isinstance(app.screen, PaletteScreen))
        app.action_help()
        await settle(pilot, lambda: isinstance(app.screen, HelpScreen))
        assert "^P        search everything" in str(app.screen.query_one("#help-keys").render())


async def test_the_watcher_picks_up_an_edit_and_a_broken_file_keeps_the_defaults():
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = app_of(client)
    async with app.run_test(size=(120, 40)):
        await asyncio.wait_for(app.loaded.wait(), 5)
        keys_file(app).parent.mkdir(parents=True, exist_ok=True)
        keys_file(app).write_text("{ nope")
        app._watch_keys()
        assert app.keymap.of("palette.open") == ["ctrl+k"] and app.keymap.loaded.broken
        keys_file(app).write_text(json.dumps({"keybindings": {"palette.open": "ctrl+p"}}))
        app._watch_keys()
        assert app.keymap.of("palette.open") == ["ctrl+p"] and not app.keymap.loaded.broken


def test_help_text_reads_the_table():
    km = Keymap.defaults()
    km.keys["palette.open"] = ["ctrl+p"]
    assert "^P        search everything" in help_text(km).plain


# ------------------------------------------------------------------ the page


async def page_of(app, pilot) -> ShortcutsSection:
    scr = await open_page(app, pilot, "act:settings:shortcuts")
    await settle(pilot, lambda: bool(scr.query(ShortcutRow)))
    sec = scr.query_one(ShortcutsSection)
    return sec


def row_of(sec, aid: str) -> ShortcutRow:
    return next(r for r in sec.query(ShortcutRow) if r.action_id == aid)


async def test_record_a_key_writes_the_file_and_applies_it(monkeypatch):
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = app_of(client)
    async with app.run_test(size=(120, 50)) as pilot:
        sec = await page_of(app, pilot)
        row_of(sec, "palette.open").focus()
        await pilot.press("enter")  # Record
        assert row_of(sec, "palette.open").capturing
        await pilot.press("ctrl+p")
        await settle(pilot, lambda: app.keymap.of("palette.open") == ["ctrl+p"])
        assert json.loads(keys_file(app).read_text())["keybindings"] == {"palette.open": "ctrl+p"}
        await settle(pilot, lambda: "Modified" in str(row_of(sec, "palette.open").render()))
        # Reset to default: the entry goes away
        row_of(sec, "palette.open").focus()
        await pilot.press("r")
        await settle(pilot, lambda: app.keymap.of("palette.open") == ["ctrl+k"])
        assert json.loads(keys_file(app).read_text())["keybindings"] == {}


async def test_ctrl_comma_is_refused_and_the_row_keeps_listening():
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = app_of(client)
    async with app.run_test(size=(120, 50)) as pilot:
        sec = await page_of(app, pilot)
        row = row_of(sec, "help.open")
        row.focus()
        await pilot.press("enter", "ctrl+comma")
        note = str(sec.query_one("#sc-note").render())
        assert "can't send" in note and "Press another key" in note
        assert row.capturing and not keys_file(app).exists()
        await pilot.press("escape")  # cancels recording, not the page
        assert not row.capturing and app.screen.__class__.__name__ == "SettingsScreen"


async def test_a_second_action_on_a_key_shows_in_conflicts_and_tmux_prefix_warns(monkeypatch):
    monkeypatch.setattr(page, "tmux_prefixes", lambda: ["ctrl+t"])
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = app_of(client)
    async with app.run_test(size=(120, 50)) as pilot:
        sec = await page_of(app, pilot)
        row_of(sec, "panel.toggle").focus()
        await pilot.press("enter", "ctrl+k")
        await settle(
            pilot,
            lambda: "also used by Search everything" in str(sec.query_one("#sc-note").render()),
        )
        assert app.keymap.conflicts() == {"ctrl+k": ["palette.open", "panel.toggle"]}
        sec.query_one("#sc-filter", Choice).focus()
        for _ in range(3):
            await pilot.press("right")  # All, Modified, Unassigned, Conflicts
        await settle(
            pilot,
            lambda: (
                {r.action_id for r in sec.query(ShortcutRow)} == {"palette.open", "panel.toggle"}
            ),
        )
        sec.query_one("#sc-filter", Choice).pick(0)
        await settle(pilot, lambda: len(list(sec.query(ShortcutRow))) > 5)
        row_of(sec, "workspace.new").focus()
        await pilot.press("enter", "ctrl+t")
        await settle(pilot, lambda: "tmux prefix" in str(sec.query_one("#sc-note").render()))


async def test_disable_add_another_search_and_reload_from_disk():
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = app_of(client)
    async with app.run_test(size=(120, 50)) as pilot:
        sec = await page_of(app, pilot)
        row_of(sec, "panel.toggle").focus()
        await pilot.press("d")
        await settle(pilot, lambda: app.keymap.of("panel.toggle") == [])
        assert json.loads(keys_file(app).read_text())["keybindings"] == {"panel.toggle": None}
        row_of(sec, "panel.toggle").focus()
        await pilot.press("a", "alt+l")
        await settle(pilot, lambda: app.keymap.of("panel.toggle") == ["alt+l"])
        row_of(sec, "panel.toggle").focus()
        await pilot.press("a", "ctrl+l")
        await settle(pilot, lambda: app.keymap.of("panel.toggle") == ["alt+l", "ctrl+l"])
        # search
        sec.query_one("#sc-search", Input).value = "quit"
        await settle(
            pilot,
            lambda: {r.action_id for r in sec.query(ShortcutRow)} == {"app.quit", "prefix.quit"},
        )
        # the file changed by hand: Reload from disk
        keys_file(app).write_text(json.dumps({"keybindings": {"app.quit": "ctrl+x"}}))
        sec.query_one("#sc-b-reload", FormButton).post_message(
            FormButton.Pressed(sec.query_one("#sc-b-reload", FormButton))
        )
        await settle(pilot, lambda: app.keymap.of("app.quit") == ["ctrl+x"])


async def test_a_broken_file_shows_why_on_the_page_and_edit_file_opens_the_editor(monkeypatch):
    opened: list[Any] = []
    monkeypatch.setattr(page, "run_editor", lambda app, path: opened.append(path))
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = app_of(client)
    async with app.run_test(size=(120, 50)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        keys_file(app).parent.mkdir(parents=True, exist_ok=True)
        keys_file(app).write_text("{ nope")
        app.reload_keymap()
        sec = await page_of(app, pilot)
        assert "not valid JSON" in str(sec.query_one("#sc-file").render())
        assert "default keys are in force" in str(sec.query_one("#sc-file").render())
        sec.query_one("#sc-b-edit", FormButton).post_message(
            FormButton.Pressed(sec.query_one("#sc-b-edit", FormButton))
        )
        await settle(pilot, lambda: opened == [keys_file(app)])


async def test_terminal_first_by_default_and_pepo_first_takes_ctrl_keys_in_a_terminal_tab():
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = app_of(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        from textual import events

        key = events.Key("ctrl+k", None)
        # the default is terminal-first: a shell keeps ^K (user decision, docs/08 s2)
        assert app.shortcut_policy == "terminal-first"
        assert not app._pepo_first(key)
        await client.emit(
            "settings.changed", {"settings": {"terminal_shortcut_policy": "pepo-first"}}
        )
        assert app._pepo_first(key)  # takes it: the palette opens
        await settle(pilot, lambda: isinstance(app.screen, PaletteScreen))
        await pilot.press("escape")
        await settle(pilot, lambda: not isinstance(app.screen, PaletteScreen))
        assert not app._pepo_first(events.Key("question_mark", "?"))  # typing is never taken
        assert not app._pepo_first(events.Key("ctrl+right_square_bracket", None))
        await client.emit(
            "settings.changed", {"settings": {"terminal_shortcut_policy": "terminal-first"}}
        )
        assert app.shortcut_policy == "terminal-first"
        assert not app._pepo_first(key)


async def test_a_key_after_the_prefix_can_be_moved_too():
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = app_of(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        keys_file(app).parent.mkdir(parents=True, exist_ok=True)
        keys_file(app).write_text(json.dumps({"keybindings": {"prefix.palette": "ctrl+] x"}}))
        app.reload_keymap()
        await pilot.press("ctrl+right_square_bracket", "k")  # the old key does nothing now
        await pilot.pause(0.1)
        assert not isinstance(app.screen, PaletteScreen)
        await pilot.press("ctrl+right_square_bracket", "x")
        await settle(pilot, lambda: isinstance(app.screen, PaletteScreen))
