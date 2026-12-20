"""Settings > Onboarding checklist (docs/08 section 8): the top row of the menu, "3/7", only while
the checklist is not done. Its page lists the seven steps; Enter on one opens the Getting started
window at that step. orca: settings-navigation-capability-sections.ts:172-195,
settings-setup-workflow-section-renderers.tsx:62-77, SettingsSetupGuideNavRow.tsx.
"""

from __future__ import annotations

from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from pepo.tui import glyphs
from pepo.tui.i18n import t
from pepo.tui.onboarding.checklist import STEPS
from pepo.tui.settings import (
    SearchEntry,
    SectionSpec,
    SettingsContext,
    register_provider,
)
from pepo.tui.settings.rows import SectionBody


def shell_of(ctx: SettingsContext) -> Any:
    return getattr(ctx.host, "shell", None)


def progress(ctx: SettingsContext) -> str | None:
    shell = shell_of(ctx)
    if shell is None:
        return None
    done, total = shell.checklist.count()
    return t("check.progress", done=done, total=total)


class SetupGuideSection(SectionBody):
    DEFAULT_CSS = """
    SetupGuideSection OptionList { height: auto; max-height: 14; border: none;
        background: $pane-main; padding: 0; margin-top: 1; }
    SetupGuideSection OptionList:focus { border: none; }
    SetupGuideSection OptionList > .option-list--option-highlighted { background: $pane-row-focus; }
    """

    def compose_rows(self) -> ComposeResult:
        yield Static("", id="sg-progress", markup=False)
        yield OptionList(id="sg-steps")

    def on_mount(self) -> None:
        super().on_mount()
        shell = shell_of(self.ctx)
        if shell is not None:
            self._off_skills = shell.on_skills
            shell.on_skills.append(self.draw)
        self.call_after_refresh(self.draw)

    def on_unmount(self) -> None:
        super().on_unmount()
        shell = shell_of(self.ctx)
        if shell is not None and self.draw in shell.on_skills:
            shell.on_skills.remove(self.draw)

    def show(self, settings: Any) -> None:
        self.draw()

    def draw(self) -> None:
        shell = shell_of(self.ctx)
        if shell is None or not self.is_attached:
            return
        done = shell.checklist.done()
        self.query_one("#sg-progress", Static).update(progress(self.ctx) or "")
        lst = self.query_one("#sg-steps", OptionList)
        keep = lst.highlighted
        lst.clear_options()
        part = None
        for step in STEPS:
            if step.part != part:
                part = step.part
                lst.add_option(
                    Option(Text(t(f"check.part.{part}"), style="bold dim"), disabled=True)
                )
            glyph = glyphs.g(glyphs.CHECK if done[step.id] else glyphs.RING)
            lst.add_option(Option(f"  {glyph} {t(f'check.{step.id}.name')}", id=step.id))
        if keep is not None:
            lst.highlighted = keep

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()  # a step is not a menu entry ("notifications" is also a section id)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        shell = shell_of(self.ctx)
        if shell is not None and event.option.id:
            shell.open_getting_started(event.option.id)

    def focus_entry(self, title: str) -> bool:
        self.query_one("#sg-steps", OptionList).focus()
        return True


def make(ctx: SettingsContext) -> SetupGuideSection:
    return SetupGuideSection(ctx, t("check.title"), t("fixb.guide.description"))


SPEC = SectionSpec(
    "setup-guide",
    "top",
    t("check.title"),
    t("fixb.guide.description"),
    order=0,
    factory=make,
    search=(
        SearchEntry(
            t("check.title"),
            t("check.search"),
            ("setup guide", "get started with pepo", "getting started"),
        ),
    ),
    badge=progress,
)


def provider(ctx: SettingsContext) -> list[SectionSpec]:
    """Only while there is something left to do (SettingsSetupGuideNavRow, docs/08 section 3)."""
    shell = shell_of(ctx)
    if shell is None or shell.checklist.all_done():
        return []
    return [SPEC]


def register() -> None:
    register_provider(provider)
