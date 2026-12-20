"""Settings > Automations (docs/08 section 4, Workflows). orca: AutomationsSettingsPane.tsx ("How
Automations work", its three steps, "Open automations"; tmp/orca/src/renderer/src/components/
settings/automations/). orca's "Show automations button" has no pepo twin (no sidebar button).
"""

from __future__ import annotations

from typing import Any

from textual.app import ComposeResult

from pepo.tui.i18n import t
from pepo.tui.settings import SearchEntry, SectionSpec, SettingsContext, register_section
from pepo.tui.settings.fields import ActionRow, InfoLine
from pepo.tui.settings.rows import Group, SectionBody

STEPS = ("describe", "start", "review")


def show_automations(app: Any) -> None:
    """Leave the settings page and show the Home tab of the right panel, where Automations are."""
    from pepo.tui.widgets.panel import Panel

    panel = app.query_one(Panel)
    panel.select("home")
    if panel.has_class("-hidden"):
        app.action_toggle_panel()


class AutomationsSection(SectionBody):
    def __init__(self, ctx: SettingsContext, **kw: Any) -> None:
        super().__init__(
            ctx, t("settings.automations.title"), t("settings.automations.description"), **kw
        )

    def compose_rows(self) -> ComposeResult:
        yield Group(t("settings.automations.how"))
        yield InfoLine(t("settings.automations.how.description"), id="au-how")
        for n, step in enumerate(STEPS, 1):
            yield InfoLine(
                f"{n}. {t(f'settings.automations.step.{step}')}  "
                f"{t(f'settings.automations.step.{step}.description')}",
                classes="au-step",
            )
        yield ActionRow(
            t("settings.automations.open"),
            t("settings.automations.open.description"),
            [("open", t("settings.automations.open"))],
            ctx=self.ctx,
            on_press=self.press,
            id="au-open",
        )

    async def press(self, name: str) -> None:
        screen = self.screen
        show_automations(self.app)
        screen.dismiss(None)


def make(ctx: SettingsContext) -> AutomationsSection:
    return AutomationsSection(ctx)


def register() -> None:
    register_section(
        SectionSpec(
            "automations",
            "workflows",
            t("settings.automations.title"),
            t("settings.automations.description"),
            order=10,
            factory=make,
            search=(
                SearchEntry(
                    t("settings.automations.how"),
                    t("settings.automations.how.description"),
                    ("schedule", "runs", "automation"),
                ),
                SearchEntry(
                    t("settings.automations.open"),
                    t("settings.automations.open.description"),
                    ("schedules", "recent runs", "automations"),
                ),
            ),
        )
    )
