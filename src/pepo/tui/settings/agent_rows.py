"""Rows for Settings > Agents: a choice that lists its options down the page, a cycling choice for
one agent, and a row with its control under the title (the options do not fit beside it).
Words: orca's (docs/08 section 4)."""

from __future__ import annotations

from typing import Any

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.widgets import Static

from pepo.contracts.rpc import Settings
from pepo.tui import glyphs
from pepo.tui.screens.forms import Choice

from . import SettingsContext
from .rows import ChoiceRow, SettingRow


class ColumnChoice(Choice):
    """Choice with one option per line: up / down (and left / right) pick."""

    DEFAULT_CSS = "ColumnChoice { height: auto; }"
    BINDINGS = [
        Binding("up", "step(-1)", show=False),
        Binding("down", "step(1)", show=False),
    ]

    def get_content_height(self, container: Any, viewport: Any, width: int) -> int:
        return len(self.options)

    def on_click(self, event: events.Click) -> None:
        if 0 <= event.y < len(self.options):
            self.pick(event.y)

    def render(self) -> Text:
        out = Text(no_wrap=True)
        for i, (label, _) in enumerate(self.options):
            on = i == self.index
            mark = glyphs.g(glyphs.DOT if on else glyphs.RING)
            out.append(f"{mark} {label}", style="bold" if on else "dim")
            if i < len(self.options) - 1:
                out.append("\n")
        return out


class CycleChoice(Choice):
    """Shows only the picked option, with arrows: left / right (or a click) go to the next."""

    def on_click(self, event: events.Click) -> None:
        self.pick((self.index + 1) % len(self.options))

    def render(self) -> Text:
        label = self.options[self.index][0]
        return Text(f"< {label} >", no_wrap=True)  # plain ASCII: arrows are banned (glyphs.py)


class BelowChoiceRow(ChoiceRow):
    """A ChoiceRow whose control sits under the title instead of beside it. Subclasses may
    override `wire` / `send` (a setting that is part of a dict, or one that resets)."""

    column = False

    def control(self) -> Any:
        cls = ColumnChoice if self.column else Choice
        return cls(self.options, id=f"c-{self.key}")

    def compose(self) -> ComposeResult:
        with Horizontal(classes="r-line"):
            yield Static(Text(self.title, style="bold"), classes="r-title")
        if self.description:
            yield Static(self.description, classes="r-desc", markup=False)
        yield self.control()
        yield Static("", classes="r-env", markup=False)
        yield Static("", classes="r-error", markup=False)

    def set_options(self, options: list[tuple[str, str]], settings: Settings) -> None:
        self.options = options
        choice = self.query_one(Choice)
        choice.options = options
        self.show(settings)
        choice.refresh(layout=True)  # its width follows the options: new ones must show


class ResettingChoiceRow(BelowChoiceRow):
    """A choice where one value means "back to the default": that sends `reset` instead."""

    default_value = "auto"

    async def send(self, value: Any) -> None:
        try:
            if value == self.default_value:
                await self.ctx.update({}, reset=[self.key])
            else:
                await self.ctx.update({self.key: value})
        except Exception as e:
            self.say(e)
            self.ctx.take(self.ctx.settings)
            return
        self.say(None)


class DictChoiceRow(SettingRow):
    """One entry of a dict setting (agent_permission_overrides): the whole dict is sent, with this
    entry set, or removed when the value is `none_value`."""

    none_value = "default"

    def __init__(
        self,
        key: str,
        entry: str,
        title: str,
        options: list[tuple[str, str]],
        *,
        ctx: SettingsContext,
        **kw: Any,
    ) -> None:
        self.entry = entry
        self.options = options
        super().__init__(key, title, "", ctx=ctx, **kw)

    def control(self) -> Any:
        return CycleChoice(self.options, id=f"c-{self.key}-{self.entry}")

    def show(self, settings: Settings) -> None:
        super().show(settings)
        choice = self.query_one(Choice)
        value = getattr(settings, self.key).get(self.entry, self.none_value)
        values = [v for _, v in self.options]
        if value in values:
            choice.index = values.index(value)
            choice.refresh()

    def on_choice_changed(self, event: Choice.Changed) -> None:
        event.stop()
        self.run_worker(self.send(event.choice.value), group=f"set-{self.key}-{self.entry}")

    async def send(self, value: Any) -> None:
        current = dict(getattr(self.ctx.settings, self.key))
        if value == self.none_value:
            current.pop(self.entry, None)
        else:
            current[self.entry] = value
        await super().send(current)


class EnabledRow(ChoiceRow):
    """One agent's On / Off: disabled_agents is a list, so the whole list is sent. The row's
    description says what was found (name of the command, version, path)."""

    def __init__(
        self,
        agent: str,
        title: str,
        *,
        ctx: SettingsContext,
        on: str = "On",
        off: str = "Off",
        **kw: Any,
    ) -> None:
        self.agent = agent
        super().__init__("disabled_agents", title, [(on, "on"), (off, "off")], "...", ctx=ctx, **kw)

    def control(self) -> Any:
        return Choice(self.options, id=f"c-enabled-{self.agent}")

    def value_of(self, settings: Settings) -> str:
        return "off" if self.agent in settings.disabled_agents else "on"

    def wire(self, value: str) -> Any:
        return value

    def set_detail(self, text: str) -> None:
        self.query_one(".r-desc", Static).update(text)

    async def send(self, value: Any) -> None:
        rest = [a for a in self.ctx.settings.disabled_agents if a != self.agent]
        await super().send(rest if value == "on" else [*rest, self.agent])


class TextRow(SettingRow):
    """A line of text for one agent (its Command, its Arguments): Enter saves, empty puts the
    default back; leaving the line saves too. Nothing is sent when the text did not change."""

    DEFAULT_CSS = """
    TextRow Input { border: none; height: 1; padding: 0 1; background: $field; color: $field-text; }
    TextRow Input:focus { background: $field-focus; }
    """

    def __init__(
        self,
        key: str,
        entry: str,
        title: str,
        placeholder: str,
        *,
        ctx: SettingsContext,
        **kw: Any,
    ) -> None:
        self.entry = entry
        self.placeholder = placeholder
        self.saved = ""
        super().__init__(key, title, "", ctx=ctx, **kw)

    def compose(self) -> ComposeResult:
        from textual.widgets import Input

        yield Static(Text(self.title, style="bold"), classes="r-title")
        yield Input(placeholder=self.placeholder, id=f"t-{self.key}-{self.entry}")
        yield Static("", classes="r-env", markup=False)
        yield Static("", classes="r-error", markup=False)

    def text_of(self, settings: Settings) -> str:
        value = getattr(settings, self.key).get(self.entry)
        if isinstance(value, list):  # Arguments: shown as typed in a shell
            import shlex

            return shlex.join(value)
        return value or ""

    def show(self, settings: Settings) -> None:
        from textual.widgets import Input

        super().show(settings)
        self.saved = self.text_of(settings)
        box = self.query_one(Input)
        if not box.has_focus:
            box.value = self.saved

    def wire(self, text: str) -> Any:
        return text

    async def commit(self, text: str) -> None:
        text = text.strip()
        if text == self.saved:
            return
        current = dict(getattr(self.ctx.settings, self.key))
        if text:
            current[self.entry] = self.wire(text)
        else:
            current.pop(self.entry, None)
        await super().send(current)

    def on_input_submitted(self, event: Any) -> None:
        event.stop()
        self.run_worker(self.commit(event.value), group=f"set-{self.key}-{self.entry}")

    def on_descendant_blur(self, event: Any) -> None:
        from textual.widgets import Input

        box = self.query_one(Input)
        if box.value.strip() != self.saved:
            self.run_worker(self.commit(box.value), group=f"set-{self.key}-{self.entry}")


class ArgsRow(TextRow):
    """Arguments: words typed as in a shell, kept as a list (settings agent_default_args)."""

    def wire(self, text: str) -> Any:
        import shlex

        try:
            return shlex.split(text)
        except ValueError:  # an unclosed quote: keep the words as they are
            return text.split()


class NumberRow(ChoiceRow):
    """A whole number in a range, stepped with left / right (settings nested_worker_max_depth)."""

    def __init__(
        self,
        key: str,
        title: str,
        low: int,
        high: int,
        description: str = "",
        *,
        ctx: SettingsContext,
        **kw: Any,
    ) -> None:
        super().__init__(
            key, title, [(str(n), str(n)) for n in range(low, high + 1)], description, ctx=ctx, **kw
        )

    def control(self) -> Any:
        return CycleChoice(self.options, id=f"c-{self.key}")

    def wire(self, value: str) -> Any:
        return int(value)
