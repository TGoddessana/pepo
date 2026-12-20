"""One action drawn as its key badge and its words; a click asks for the same thing as the key."""

from __future__ import annotations

from typing import Any

from rich.text import Text
from textual import events
from textual.message import Message
from textual.widgets import Static


class KeyAct(Static):
    DEFAULT_CSS = """
    KeyAct { width: auto; height: 1; margin-right: 2; display: none; }
    KeyAct.-shown { display: block; }
    KeyAct:hover { background: $pane-row-focus; }
    """

    class Pressed(Message):
        def __init__(self, action: str) -> None:
            super().__init__()
            self.action = action

    def __init__(self, key: str, label: str, action: str, **kw: Any) -> None:
        super().__init__(**kw)
        self.action = action
        self.set_label(key, label)

    def set_label(self, key: str, label: str) -> None:
        text = Text(f" {key} ", style="bold reverse")
        text.append(f" {label}", "not bold not reverse")
        self.update(text)

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.post_message(self.Pressed(self.action))
