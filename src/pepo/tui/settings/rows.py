"""Rows every settings section uses, so they look and behave alike (docs/08 section 3).

- SectionBody: the scrolling body of one section, with its title and description on top. A
  section subclasses it, yields rows in compose_rows(), and redraws them in show(settings).
- Group: a bold grey label (orca's group title inside a pane).
- ToggleRow / ChoiceRow: one setting bound to one settings.json key. A change is sent at once with
  only that key; a refusal shows under the row and the old value comes back (as the orchestration
  window did before, orchestration_settings.py).

Words are orca's English (docs/08 section 4); a section passes them in.
"""

from __future__ import annotations

import logging
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Static

from pepo.contracts.rpc import Settings
from pepo.tui.i18n import t
from pepo.tui.screens.forms import Choice

from . import SettingsContext, error_text

log = logging.getLogger("pepo.tui.settings")

ROWS_CSS = """
SectionBody { height: 1fr; padding: 1 3 1 3; scrollbar-size-vertical: 1; }
SectionBody .s-title { text-style: bold; color: $section-title; height: 1; }
SectionBody .s-desc { color: $text-muted; height: auto; }
Group { color: $section-label; text-style: bold; height: 1; margin-top: 2; }
SettingRow { height: auto; margin-top: 1; }
SettingRow .r-line { height: 1; }
SettingRow .r-title { width: 1fr; height: 1; }
SettingRow .r-desc { color: $text-muted; height: auto; }
SettingRow .r-env { color: $status-needs; height: auto; display: none; }
SettingRow .r-env.-shown { display: block; }
SettingRow .r-error { color: $status-failed; height: auto; display: none; }
SettingRow .r-error.-shown { display: block; }
SettingRow Choice { width: auto; }
"""


class Group(Static):
    pass


class SettingRow(Vertical):
    """Title (and a control on the same line), a description, a line for an env override and a
    line for an error."""

    def __init__(
        self,
        key: str,
        title: str,
        description: str = "",
        *,
        ctx: SettingsContext,
        **kw: Any,
    ) -> None:
        super().__init__(**kw)
        self.key = key
        self.title = title
        self.description = description
        self.ctx = ctx

    def control(self) -> Widget | None:
        return None

    def compose(self) -> ComposeResult:
        with Horizontal(classes="r-line"):
            yield Static(Text(self.title, style="bold"), classes="r-title")
            ctl = self.control()
            if ctl is not None:
                yield ctl
        if self.description:
            yield Static(self.description, classes="r-desc", markup=False)
        yield Static("", classes="r-env", markup=False)
        yield Static("", classes="r-error", markup=False)

    def show(self, settings: Settings) -> None:
        env = settings.from_env.get(self.key)
        line = self.query_one(".r-env", Static)
        line.update(t("settings.env_wins", env=env) if env else "")
        line.set_class(bool(env), "-shown")

    def say(self, error: BaseException | None) -> None:
        line = self.query_one(".r-error", Static)
        line.update(t("settings.update_failed", detail=error_text(error)) if error else "")
        line.set_class(error is not None, "-shown")

    async def send(self, value: Any) -> None:
        try:
            await self.ctx.update({self.key: value})
        except Exception as e:
            log.info("settings.update %s failed: %s", self.key, e)
            self.say(e)
            self.ctx.take(self.ctx.settings)  # put the shown value back
            return
        self.say(None)


class ChoiceRow(SettingRow):
    """One of a few values, picked with left / right (forms.Choice)."""

    def __init__(
        self,
        key: str,
        title: str,
        options: list[tuple[str, str]],
        description: str = "",
        *,
        ctx: SettingsContext,
        **kw: Any,
    ) -> None:
        self.options = options
        super().__init__(key, title, description, ctx=ctx, **kw)

    # options wider than this go under the title, so a long row never cuts the title
    BESIDE_MAX = 36

    def control(self) -> Widget | None:
        return Choice(self.options, id=f"c-{self.key}")

    def compose(self) -> ComposeResult:
        wide = sum(Text(label).cell_len + 2 + Choice.GAP for label, _ in self.options)
        if wide <= self.BESIDE_MAX:
            yield from super().compose()
            return
        yield Static(Text(self.title, style="bold"), classes="r-line r-title")
        if self.description:
            yield Static(self.description, classes="r-desc", markup=False)
        ctl = self.control()
        if ctl is not None:
            yield ctl
        yield Static("", classes="r-env", markup=False)
        yield Static("", classes="r-error", markup=False)

    def value_of(self, settings: Settings) -> str:
        return str(getattr(settings, self.key))

    def show(self, settings: Settings) -> None:
        super().show(settings)
        choice = self.query_one(Choice)
        values = [v for _, v in self.options]
        value = self.value_of(settings)
        if value in values:
            choice.index = values.index(value)  # not pick(): nothing was chosen here
            choice.refresh()

    def on_choice_changed(self, event: Choice.Changed) -> None:
        event.stop()
        self.run_worker(self.send(self.wire(event.choice.value)), group=f"set-{self.key}")

    def wire(self, value: str) -> Any:
        """The value settings.json gets for a picked option."""
        return value


class ToggleRow(ChoiceRow):
    """On / Off."""

    def __init__(
        self, key: str, title: str, description: str = "", *, ctx: SettingsContext, **kw: Any
    ) -> None:
        options = [(t("settings.on"), "on"), (t("settings.off"), "off")]
        super().__init__(key, title, options, description, ctx=ctx, **kw)

    def value_of(self, settings: Settings) -> str:
        return "on" if getattr(settings, self.key) else "off"

    def wire(self, value: str) -> Any:
        return value == "on"


class SectionBody(VerticalScroll):
    """One section's page. Subclasses yield their rows in compose_rows(); every SettingRow in it is
    redrawn from each new Settings, and a subclass can do more in show()."""

    def __init__(self, ctx: SettingsContext, title: str, description: str = "", **kw: Any) -> None:
        super().__init__(**kw)
        self.ctx = ctx
        self.title = title
        self.description = description
        self._off: Any = None

    def compose(self) -> ComposeResult:
        yield Static(self.title, classes="s-title", markup=False)
        if self.description:
            yield Static(self.description, classes="s-desc", markup=False)
        yield from self.compose_rows()

    def compose_rows(self) -> ComposeResult:
        return iter(())

    def on_mount(self) -> None:
        self._off = self.ctx.on_settings(self._redraw)
        if self.ctx.loaded:
            self.call_after_refresh(self._redraw, self.ctx.settings)

    def on_unmount(self) -> None:
        if self._off:
            self._off()
            self._off = None

    def _redraw(self, settings: Settings) -> None:
        if not self.is_attached:
            return
        for row in self.query(SettingRow):
            try:
                row.show(settings)
            except Exception:
                log.exception("settings row %s failed to draw", row.key)
        self.show(settings)

    def show(self, settings: Settings) -> None:
        """More drawing for a subclass."""

    def focus_entry(self, title: str) -> bool:
        """Put the cursor on the row with this title (a search result); False when none. Rows are
        SettingRows, and anything else with a `title` (a skill panel, an action row)."""
        for row in self.query("*"):
            if getattr(row, "title", None) == title and isinstance(row, Widget):
                ctl = next((w for w in row.query("*") if w.can_focus), None)  # Choice, Input ...
                (ctl or row).focus()
                self.scroll_to_widget(row, animate=False)
                return True
        # a result that is a heading or a button ("How to use it", "Send test notification"):
        # found by its words; a button takes the cursor, a heading is scrolled into view
        want = title.strip().casefold()
        for w in self.query(Static):
            if getattr(w, "disabled", False) or not w.display:
                continue
            try:
                words = str(w.render()).strip().casefold()
            except Exception:
                continue
            if not (isinstance(w, Group) or w.can_focus):
                continue
            if words == want or (w.can_focus and words.startswith(want + " ")):
                if w.can_focus:
                    w.focus()
                self.scroll_to_widget(w, animate=False)
                return True
        return False
