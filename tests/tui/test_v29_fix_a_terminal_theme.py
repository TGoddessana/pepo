"""Fix A1: an open terminal tab takes the new colors when the app theme changes."""

from __future__ import annotations

from textual.app import App, ComposeResult

from pepo.tui.theme import PEPO_DARK, PEPO_LIGHT, THEMES
from pepo.tui.widgets.terminal import TerminalWidget


class ThemeApp(App):
    CSS = "TerminalWidget { background: $background; color: $foreground; }"

    def __init__(self) -> None:
        super().__init__()
        for th in THEMES:
            self.register_theme(th)
        self.theme = PEPO_DARK.name

    def compose(self) -> ComposeResult:
        yield TerminalWidget(20, 3, auto_resize=False, id="t")


def _row_bg(term: TerminalWidget):
    strip = term.render_line(1)
    return {seg.style.bgcolor.name if seg.style and seg.style.bgcolor else None for seg in strip}


async def test_terminal_repaints_with_the_new_theme():
    app = ThemeApp()
    async with app.run_test(size=(30, 6)) as pilot:
        term = app.query_one(TerminalWidget)
        term.feed(b"hi")
        await pilot.pause(0.1)
        before = _row_bg(term)
        assert before == {term.rich_style.bgcolor.name}
        app.theme = PEPO_LIGHT.name
        await pilot.pause(0.2)
        after = _row_bg(term)
        assert after == {term.rich_style.bgcolor.name}
        assert after != before
