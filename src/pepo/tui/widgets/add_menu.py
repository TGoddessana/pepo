"""The small menu a sidebar "+" opens, next to the button. Enter, a click or the item's key picks;
Esc or a click anywhere else closes it."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import ModalScreen
from textual.widgets import OptionList
from textual.widgets.option_list import Option

from pepo.tui.theme import TOKENS

WIDTH = 24


@dataclass
class AddItem:
    """One thing a "+" can make. `key` is Textual's key name, `shown` what the menu prints."""

    id: str
    label: str
    key: str
    run: Callable[[Any], Any]  # run(app); may return a coroutine
    enabled: bool = True
    shown: str = ""


class AddMenu(ModalScreen[AddItem | None]):
    DEFAULT_CSS = """
    AddMenu { align: left top; }
    AddMenu > OptionList {
        width: 24; height: auto; max-height: 12; border: none; padding: 0; background: $button;
        scrollbar-size: 0 0;
    }
    AddMenu > OptionList:focus { border: none; }
    AddMenu > OptionList > .option-list--option { padding: 0 1; }
    AddMenu > OptionList:focus > .option-list--option-highlighted {
        background: $focus-bar 35%; color: $foreground;
    }
    """
    BINDINGS = [Binding("escape", "close", show=False)]

    def __init__(self, items: list[AddItem], right: int, top: int) -> None:
        super().__init__()
        self.items = items
        self.right = right
        self.top = top

    def compose(self) -> ComposeResult:
        options = []
        for it in self.items:
            key = it.shown or it.key
            line = Text(it.label.ljust(WIDTH - 2 - len(key)))
            line.append(key, TOKENS["section-label"])
            options.append(Option(line, id=it.id, disabled=not it.enabled))
        yield OptionList(*options)

    def on_mount(self) -> None:
        menu = self.query_one(OptionList)
        x = min(max(0, self.right - WIDTH), max(0, self.size.width - WIDTH))
        y = min(self.top, max(0, self.size.height - len(self.items)))
        menu.styles.offset = (x, y)
        menu.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(next(i for i in self.items if i.id == event.option.id))

    def on_key(self, event: events.Key) -> None:
        for it in self.items:
            if it.enabled and event.key == it.key:
                event.stop()
                self.dismiss(it)
                return

    def on_click(self, event: events.Click) -> None:
        if event.widget is self:
            event.stop()
            self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)
