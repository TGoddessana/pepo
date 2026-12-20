"""v2.9 lane 1: Settings > Terminal > "Scroll to bottom on input" in the terminal widget."""

from __future__ import annotations

from textual import events
from textual.app import ComposeResult

from pepo.tui.app import PepoApp
from pepo.tui.fake_client import DEMO_NOW, FakeClient, demo_data
from pepo.tui.theme import THEMES
from pepo.tui.widgets.terminal import TerminalView
from tests.tui.test_terminal import wait_until
from tests.tui.test_terminal_scroll import (
    SHELL_LIKE,
    HistoryAttach,
    ScrollApp,
    echo_child,
    got,
    wheel,
)


async def test_typing_keeps_your_place_when_scroll_to_bottom_on_input_is_off():
    app = ScrollApp(echo_child(SHELL_LIKE))
    async with app.run_test(size=(40, 10)) as pilot:
        term = app.query_one(TerminalView).term
        assert await wait_until(pilot, lambda: "line 99" in got(term))
        term.scroll_on_input = False
        await wheel(pilot, term, up=True)
        assert await wait_until(pilot, lambda: term.scroll_back == 3)
        term.focus()
        await pilot.press("a")
        assert await wait_until(pilot, lambda: "got 61" in got(term))  # the key still arrived
        # and the view stayed where it was (the echo is one more line below it)
        assert term.scroll_back >= 3
        term.on_paste(events.Paste("x"))
        assert term.scroll_back >= 3
        term.scroll_on_input = True
        await pilot.press("b")
        assert term.scroll_back == 0


class SettingsApp(ScrollApp):
    """A host with a client, as PepoApp is: its terminals read the setting and follow changes."""

    CSS_PATH = PepoApp.CSS_PATH  # WorkerStrip draws with the pepo theme

    def __init__(self, argv, client):
        super().__init__(argv)
        for th in THEMES:  # before the stylesheet is parsed: it uses $pane-main and friends
            self.register_theme(th)
        self.theme = THEMES[0].name
        self.client = client
        self.listeners: list = []

    def add_listener(self, topics, cb):
        entry = (topics, cb)
        self.listeners.append(entry)
        return lambda: self.listeners.remove(entry)

    def compose(self) -> ComposeResult:
        async def attach(tid, cols, rows):
            c = HistoryAttach(self.argv, cols, rows)
            self.conns.append(c)
            return c

        yield TerminalView("local", attach=attach, id="tv")


async def test_a_terminal_reads_the_setting_and_follows_a_change():
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    client.settings.terminal_scroll_on_input = False
    app = SettingsApp(echo_child("hello\r\n"), client)
    async with app.run_test(size=(40, 10)) as pilot:
        term = app.query_one(TerminalView).term
        assert await wait_until(pilot, lambda: term.scroll_on_input is False)
        assert ("settings.get", {}) in client.calls
        for topics, cb in app.listeners:
            if "settings.changed" in topics:
                cb("settings.changed", {"settings": {"terminal_scroll_on_input": True}})
        assert term.scroll_on_input is True
    # the view stopped listening when it went away
    assert [t for t, _ in app.listeners if t == ["settings.changed"]] == []
