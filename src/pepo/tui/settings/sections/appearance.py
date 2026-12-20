"""Settings > Appearance (docs/08 section 4, Interface): the theme and the glyph set.

orca: AppearancePane.tsx ("Theme": System / Dark / Light, appearance-search.ts:17-35 for the
words). pepo has no font, size or opacity (the terminal's), so the page holds the theme and, for
a terminal that draws pepo's symbols too wide, the glyph set (tui/glyphs.py, tui/termwidth.py).
The change itself is applied by the app (tui/shell.py) as soon as settings.changed arrives.
"""

from __future__ import annotations

from typing import Any

from textual.app import ComposeResult
from textual.widgets import Static

from pepo.contracts.rpc import Settings
from pepo.tui import glyphs, termtheme
from pepo.tui.i18n import t
from pepo.tui.settings import SearchEntry, SectionSpec, SettingsContext, register_section
from pepo.tui.settings.rows import ChoiceRow, Group, SectionBody


def glyph_reason(reason: str) -> str:
    """glyphs.reason() in words."""
    if reason.startswith("measured: "):
        return t("appearance.glyphs.why.measured", what=reason[len("measured: ") :])
    known = {"setting", "env", "default", "no answer"}
    return t(f"appearance.glyphs.why.{reason.replace(' ', '_')}") if reason in known else reason


class AppearanceSection(SectionBody):
    DEFAULT_CSS = """
    AppearanceSection .ap-note { color: $text-muted; height: auto; }
    """

    def compose_rows(self) -> ComposeResult:
        yield Group(t("appearance.group.interface"))
        yield ChoiceRow(
            "theme",
            t("appearance.theme.title"),
            [(t(f"appearance.theme.{v}"), v) for v in ("system", "dark", "light")],
            t("appearance.theme.description"),
            ctx=self.ctx,
        )
        yield Static("", id="ap-theme-note", classes="ap-note", markup=False)
        yield ChoiceRow(
            "glyphs",
            t("appearance.glyphs.title"),
            [(t(f"appearance.glyphs.{v}"), v) for v in ("auto", "unicode", "ascii")],
            t("appearance.glyphs.description"),
            ctx=self.ctx,
        )
        yield Static("", id="ap-glyph-note", classes="ap-note", markup=False)

    def on_mount(self) -> None:
        super().on_mount()
        # after the app's own listener (tui/shell.py), which applies the change first
        self._off_events = self.ctx.host.add_listener(["settings.changed"], self._on_changed)

    def on_unmount(self) -> None:
        super().on_unmount()
        off = getattr(self, "_off_events", None)
        if off:
            off()

    def _on_changed(self, topic: str, data: dict[str, Any]) -> None:
        if self.is_attached and self.ctx.loaded:
            self.show(self.ctx.settings)

    def show(self, settings: Settings) -> None:
        shell = getattr(self.ctx.host, "shell", None)
        theme = ""
        if settings.theme == "system":
            seen = termtheme.choose(termtheme.last_answer())
            theme = (
                t("appearance.theme.following", seen=seen)
                if termtheme.last_answer() is not None
                else t("appearance.theme.no_answer")
            )
        glyph = t("appearance.glyphs.in_use", mode=glyphs.mode(), why=glyph_reason(glyphs.reason()))
        note = getattr(shell, "glyph_note", "")
        if note:
            glyph += " " + note
        self.query_one("#ap-theme-note", Static).update(theme)
        self.query_one("#ap-glyph-note", Static).update(glyph)


def make(ctx: SettingsContext) -> AppearanceSection:
    return AppearanceSection(ctx, t("appearance.title"), t("appearance.description"))


def register() -> None:
    register_section(
        SectionSpec(
            "appearance",
            "interface",
            t("appearance.title"),
            t("appearance.description"),
            order=10,
            factory=make,
            search=(
                SearchEntry(
                    t("appearance.theme.title"),
                    t("appearance.theme.description"),
                    ("dark", "light", "system", "match terminal"),
                ),
                SearchEntry(
                    t("appearance.glyphs.title"),
                    t("appearance.glyphs.description"),
                    ("unicode", "ascii", "symbols", "characters", "borders"),
                ),
            ),
        )
    )
