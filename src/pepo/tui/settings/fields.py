"""More rows for sections (lane 1): a text field bound to a settings.json key, a title with
buttons, and plain lines. Same look and the same rules as rows.py: a change is sent at once with
only its own key, a refusal shows under the row and the old value comes back."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Input, Static, TextArea

from pepo.contracts.rpc import Settings
from pepo.tui.i18n import t
from pepo.tui.screens.forms import FormButton

from . import SettingsContext, error_text
from .rows import ChoiceRow, SettingRow

log = logging.getLogger("pepo.tui.settings")

FIELDS_CSS = """
SettingRow CommitInput { width: 36; border: none; background: $pane-bar; height: 1;
    padding: 0 1; }
SettingRow CommitInput:focus { border: none; background: $pane-row-focus; }
SettingRow CommitInput.-wide { width: 56; }
ActionRow .a-state { width: auto; height: 1; margin-right: 1; }
SettingRow CommitArea { height: 6; border: none; background: $pane-bar; padding: 0 1; }
SettingRow CommitArea:focus { border: none; background: $pane-row-focus; }
InfoLine { height: auto; color: $text-muted; padding: 0; }
"""


class CommitInput(Input):
    """An Input that says so when its text is done: Enter, or the cursor leaving it."""

    class Committed(Message):
        def __init__(self, field: CommitInput, value: str) -> None:
            super().__init__()
            self.field = field
            self.value = value

    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.shown = ""  # what the setting held when last drawn
        self._sent: str | None = None

    def commit(self) -> None:
        if self.value != self.shown and self.value != self._sent:
            self._sent = self.value
            self.post_message(self.Committed(self, self.value))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.commit()

    def on_blur(self, event: events.Blur) -> None:
        self.commit()

    def put(self, value: str) -> None:
        """Draw a value from the settings, unless the person is typing."""
        self.shown = value
        self._sent = None
        if not self.has_focus:
            self.value = value


class TextRow(SettingRow):
    """A text setting. Blank puts the default back (settings.update reset)."""

    def __init__(
        self,
        key: str,
        title: str,
        description: str = "",
        *,
        ctx: SettingsContext,
        placeholder: str = "",
        wide: bool = False,
        **kw: Any,
    ) -> None:
        super().__init__(key, title, description, ctx=ctx, **kw)
        self.placeholder = placeholder
        self.wide = wide

    def control(self) -> Widget | None:
        field = CommitInput(placeholder=self.placeholder, id=f"i-{self.key}")
        field.set_class(self.wide, "-wide")
        return field

    def value_of(self, settings: Settings) -> str:
        value = getattr(settings, self.key)
        return "" if value is None else str(value)

    def wire(self, text: str) -> tuple[dict[str, Any], list[str]]:
        """(changes, reset) for what was typed."""
        text = text.strip()
        return ({self.key: text}, []) if text else ({}, [self.key])

    def show(self, settings: Settings) -> None:
        super().show(settings)
        self.query_one(CommitInput).put(self.value_of(settings))

    def on_commit_input_committed(self, event: CommitInput.Committed) -> None:
        event.stop()
        self.run_worker(self.send_text(event.value), group=f"set-{self.key}")

    async def send_text(self, text: str) -> None:
        try:
            changes, reset = self.wire(text)
            await self.ctx.update(changes, reset)
        except Exception as e:
            log.info("settings.update %s failed: %s", self.key, e)
            self.say(e)
            self.ctx.take(self.ctx.settings)
            return
        self.say(None)


class ArgsRow(TextRow):
    """A list of arguments typed on one line (shell words, "-l" by default)."""

    def value_of(self, settings: Settings) -> str:
        import shlex

        args = getattr(settings, self.key)
        return "" if args is None else shlex.join(args)

    def wire(self, text: str) -> tuple[dict[str, Any], list[str]]:
        import shlex

        text = text.strip()
        if not text:
            return {}, [self.key]
        try:
            return {self.key: shlex.split(text)}, []
        except ValueError as e:
            raise ValueError(f"cannot read the arguments: {e}") from None


class CommitArea(TextArea):
    """A TextArea for a script: Enter is a new line; the text is done when the cursor leaves it or
    on Ctrl+S."""

    BINDINGS = [("ctrl+s", "commit", "Save")]

    class Committed(Message):
        def __init__(self, field: CommitArea, value: str) -> None:
            super().__init__()
            self.field = field
            self.value = value

    def __init__(self, *a: Any, **kw: Any) -> None:
        kw.setdefault("tab_behavior", "focus")
        super().__init__(*a, **kw)
        self.shown = ""
        self._sent: str | None = None

    def action_commit(self) -> None:
        self.commit()

    def commit(self) -> None:
        if self.text != self.shown and self.text != self._sent:
            self._sent = self.text
            self.post_message(self.Committed(self, self.text))

    def on_blur(self, event: events.Blur) -> None:
        self.commit()

    def put(self, value: str) -> None:
        self.shown = value
        self._sent = None
        if not self.has_focus:
            self.text = value


class ScriptRow(TextRow):
    """A multi-line script (a project's setup or archive script)."""

    def compose(self) -> ComposeResult:
        with Horizontal(classes="r-line"):
            yield Static(Text(self.title, style="bold"), classes="r-title")
        if self.description:
            yield Static(self.description, classes="r-desc", markup=False)
        yield CommitArea(id=f"i-{self.key}", classes="r-script")
        yield Static("", classes="r-env", markup=False)
        yield Static("", classes="r-error", markup=False)

    def show(self, settings: Settings) -> None:
        SettingRow.show(self, settings)
        self.query_one(CommitArea).put(self.value_of(settings))

    def wire(self, text: str) -> tuple[dict[str, Any], list[str]]:
        return {self.key: text.strip("\n")}, []

    def on_commit_area_committed(self, event: CommitArea.Committed) -> None:
        event.stop()
        self.run_worker(self.send_text(event.value), group=f"set-{self.key}")


class StackedChoiceRow(ChoiceRow):
    """A ChoiceRow whose options are long: they sit on their own line under the description."""

    def compose(self) -> ComposeResult:
        with Horizontal(classes="r-line"):
            yield Static(Text(self.title, style="bold"), classes="r-title")
        if self.description:
            yield Static(self.description, classes="r-desc", markup=False)
        ctl = self.control()
        assert ctl is not None
        yield ctl
        yield Static("", classes="r-env", markup=False)
        yield Static("", classes="r-error", markup=False)


class ActionRow(SettingRow):
    """A title, a description and one or more buttons; each press runs a callback and the row
    shows what went wrong. `state()` sets a short word before the buttons ("Installed"). It is a
    SettingRow without a key, so a search can put the cursor on it."""

    def __init__(
        self,
        title: str,
        description: str = "",
        buttons: list[tuple[str, str]] | None = None,
        *,
        ctx: SettingsContext,
        on_press: Callable[[str], Awaitable[None]] | None = None,
        on_show: Callable[[Settings], None] | None = None,
        **kw: Any,
    ) -> None:
        super().__init__("", title, description, ctx=ctx, **kw)
        self.buttons = buttons or []  # (name, label)
        self.on_press = on_press
        self.on_show = on_show
        self.busy = False
        self._state: str | Text = ""

    def compose(self) -> ComposeResult:
        with Horizontal(classes="r-line"):
            yield Static(Text(self.title, style="bold"), classes="r-title")
            yield Static(self._state, classes="a-state")
            for name, label in self.buttons:
                yield FormButton(label, id=f"b-{name}", classes=f"a-btn b-{name}")
        if self.description:
            yield Static(self.description, classes="r-desc", markup=False)
        yield Static("", classes="r-error", markup=False)

    def show(self, settings: Settings) -> None:
        if self.on_show is not None:
            self.on_show(settings)

    def state(self, text: str | Text) -> None:
        # a row that was just mounted has not composed its children yet (a slow machine shows
        # this): keep the word, and compose() puts it on screen
        self._state = text
        for label in self.query(".a-state").results(Static):
            label.update(text)

    def error(self, error: BaseException | str | None) -> None:
        line = self.query_one(".r-error", Static)
        if error is None:
            line.update("")
            line.set_class(False, "-shown")
            return
        text = error if isinstance(error, str) else error_text(error)
        line.update(t("settings.update_failed", detail=text))
        line.set_class(True, "-shown")

    def button(self, name: str) -> FormButton:
        return self.query_one(f"#b-{name}", FormButton)

    def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        if self.on_press is None or self.busy:
            return
        name = (event.button.id or "").removeprefix("b-")
        self.run_worker(self._run(name), group=f"act-{id(self)}")

    async def _run(self, name: str) -> None:
        assert self.on_press is not None
        self.busy = True
        self.error(None)
        try:
            await self.on_press(name)
        except Exception as e:
            log.info("%s %s failed: %s", self.title, name, e)
            if self.is_attached:
                self.error(e)
        finally:
            self.busy = False


class InfoLine(Static):
    """A dim line or paragraph of plain words."""

    def __init__(self, text: str | Text = "", **kw: Any) -> None:
        super().__init__(text, markup=False, **kw)
