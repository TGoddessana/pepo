"""Lane J's TUI plugin: the Automations Home section, the automation view and a palette entry."""

from __future__ import annotations

from typing import Any

from pepo.tui import ext


def open_new(app: Any) -> None:
    from pepo.tui.widgets.automations_form import NewAutomationScreen

    app.push_screen(NewAutomationScreen(ext.ViewContext(app)))


def _palette(app: Any) -> list[Any]:
    from pepo.tui.i18n import t
    from pepo.tui.widgets.palette import PaletteItem

    return [PaletteItem("automations:new", t("automations.palette.new"), "action", open_new)]


def register() -> None:
    from pepo.tui.widgets.automations import AutomationsSection, AutomationView
    from pepo.tui.widgets.palette import register_source

    ext.register_home_section(AutomationsSection)
    ext.register_view("automation", lambda ctx: AutomationView(ctx))
    register_source("automations", _palette)
