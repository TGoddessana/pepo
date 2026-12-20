"""Parts the small windows share: a button you can click or focus, and a row of options (no Select:
it draws an arrow, glyphs rule 3). Their look is the canvas's (New bot boards, 2026-12-12)."""

from __future__ import annotations

from typing import Any

from rich.console import Console
from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Static

from pepo.tui import glyphs
from pepo.tui.theme import TOKENS

# one frame for every window: dimmed app behind, panel color, label and field styles
FORM_CSS = """
.form { width: 72; max-width: 95%; height: auto; max-height: 95%; background: $pane-panel;
    padding: 1 2; }
.form .f-head { height: 1; }
.form .f-title { text-style: bold; height: 1; width: 1fr; }
.form .f-label { color: $section-label; text-style: bold; height: 1; margin-top: 1; }
.form .f-text { height: auto; }
.form .f-dim { color: $text-muted; height: auto; }
.form .f-error { color: $status-failed; height: auto; }
.form .f-row { height: 1; margin-top: 1; }
.form .f-fill { width: 1fr; height: 1; color: $text-muted; }
.form Input { border: none; background: $pane-bar; height: 1; padding: 0 1; }
.form Input:focus { border: none; background: $pane-row-focus; }
"""


class FormButton(Static, can_focus=True):
    """A one-line button: its words and, dim, the key that does the same."""

    DEFAULT_CSS = """
    FormButton { width: auto; height: 1; padding: 0 1; margin-left: 2; background: $button; }
    FormButton.-first { margin-left: 0; }
    FormButton:hover, FormButton:focus { background: $pane-row-focus; text-style: bold; }
    FormButton.-main { background: $focus-bar; color: $pane-main; text-style: bold; }
    FormButton.-main:hover, FormButton.-main:focus { background: $status-waiting; }
    """
    BINDINGS = [Binding("enter,space", "press", show=False)]

    class Pressed(Message):
        def __init__(self, button: FormButton) -> None:
            self.button = button
            super().__init__()

        @property
        def control(self) -> FormButton:
            return self.button

    def __init__(self, label: str, key: str = "", *, main: bool = False, **kw: Any) -> None:
        super().__init__(**kw)
        self.set_class(main, "-main")
        self.set_label(label, key)

    def set_label(self, label: str, key: str = "") -> None:
        text = Text(label)
        if key:
            text.append(f" {key}", "" if self.has_class("-main") else "dim")
        self.update(text)

    def action_press(self) -> None:
        self.post_message(self.Pressed(self))

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.action_press()


class Choice(Widget, can_focus=True):
    """A row of options: left/right or a click picks one."""

    DEFAULT_CSS = """
    Choice { height: 1; }
    Choice:focus { background: $pane-row-focus; }
    """
    BINDINGS = [
        Binding("left", "step(-1)", show=False),
        Binding("right", "step(1)", show=False),
    ]
    GAP = 3

    class Changed(Message):
        def __init__(self, choice: Choice) -> None:
            self.choice = choice
            super().__init__()

        @property
        def control(self) -> Choice:
            return self.choice

    def __init__(self, options: list[tuple[str, str]], value: str | None = None, **kw: Any) -> None:
        super().__init__(**kw)
        self.options = options
        values = [v for _, v in options]
        self.index = values.index(value) if value in values else 0

    @property
    def value(self) -> str:
        return self.options[self.index][1]

    def pick(self, index: int) -> None:
        if index != self.index:
            self.index = index
            self.refresh()
            self.post_message(self.Changed(self))

    def action_step(self, delta: int) -> None:
        self.pick((self.index + delta) % len(self.options))

    def on_click(self, event: events.Click) -> None:
        at = 0
        for i, (label, _) in enumerate(self.options):
            width = 2 + Text(label).cell_len + self.GAP
            if at <= event.x < at + width:
                self.pick(i)
                return
            at += width

    def render(self) -> Text:
        out = Text(no_wrap=True)
        for i, (label, _) in enumerate(self.options):
            on = i == self.index
            mark = glyphs.g(glyphs.DOT if on else glyphs.RING)
            out.append(f"{mark} {label}" + " " * self.GAP, style="bold" if on else "dim")
        return out


# moved from the old orchestration window (screens/orchestration_settings.py, removed in v2.9)
class OptionRows(Widget, can_focus=True):
    """One choice per line with what it means; up/down or a click picks."""

    DEFAULT_CSS = """
    OptionRows { height: auto; }
    OptionRows:focus { background: $pane-row-focus; }
    """
    BINDINGS = [
        Binding("up", "step(-1)", show=False),
        Binding("down", "step(1)", show=False),
    ]

    class Changed(Message):
        def __init__(self, rows: OptionRows) -> None:
            super().__init__()
            self.rows = rows

    def __init__(self, options: list[tuple[str, str, str]], **kw: Any) -> None:
        super().__init__(**kw)
        self.options = options  # (value, label, what it means)
        self.value: str | None = None

    def set(self, value: str | None) -> None:
        self.value = value
        self.refresh()

    def pick(self, index: int) -> None:
        value = self.options[index][0]
        if self.value is not None and value != self.value:
            self.value = value
            self.refresh()
            self.post_message(self.Changed(self))

    def action_step(self, delta: int) -> None:
        values = [v for v, _, _ in self.options]
        if self.value in values:
            self.pick(max(0, min(len(values) - 1, values.index(self.value) + delta)))

    def on_click(self, event: events.Click) -> None:
        lines = [i for i, _ in self._lines(self._width())]
        if 0 <= event.y < len(lines):
            self.pick(lines[event.y])

    def _width(self) -> int:
        return max(20, self.content_region.width or self.size.width or 60)

    def _lines(self, width: int) -> list[tuple[int, Text]]:
        """(option, one drawn line): what an option means wraps under itself."""
        wide = max(len(label) for _, label, _ in self.options)
        out: list[tuple[int, Text]] = []
        for i, (value, label, words) in enumerate(self.options):
            on = value == self.value
            lead = Text(f"{glyphs.g(glyphs.DOT if on else glyphs.RING)} {label:<{wide}}  ")
            lead.stylize("bold" if on else "")
            body = Text(words, TOKENS["section-label"])
            for n, part in enumerate(body.wrap(Console(width=width), max(10, width - wide - 4))):
                part.rstrip()
                out.append((i, (lead if n == 0 else Text(" " * (wide + 4))) + part))
        return out

    def get_content_height(self, container: Any, viewport: Any, width: int) -> int:
        return len(self._lines(max(20, width)))

    def render(self) -> Text:
        return Text("\n").join(line for _, line in self._lines(self._width()))
