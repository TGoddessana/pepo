"""Onboarding and the setup checklist in the app (docs/08 sections 7 and 8): the sidebar row,
and the palette entries "Onboarding" (show the first-run pages again, orca's Help > Onboarding) and
"Getting started" (the checklist window)."""

from __future__ import annotations

from typing import Any

from pepo.tui import ext
from pepo.tui.i18n import t
from pepo.tui.widgets.palette import PaletteItem, register_source


def palette_items(app: Any) -> list[PaletteItem]:
    return [
        PaletteItem(
            "act:onboarding", t("onb.palette"), "action", lambda a: a.shell.replay_onboarding()
        ),
        PaletteItem(
            "act:getting-started",
            t("check.getting_started"),
            "action",
            lambda a: a.shell.open_getting_started(),
        ),
    ]


def register() -> None:
    from pepo.tui.onboarding.sidebar import ChecklistSection

    ext.register_sidebar_section(ChecklistSection)
    register_source("onboarding", palette_items)
