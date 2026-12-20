"""The settings page's palette entries (docs/08 section 1): "Settings", and "Settings: <section>"
for each section that opens, so a search in the palette reaches a section in one step."""

from __future__ import annotations

from typing import Any

from pepo.tui.widgets.palette import PaletteItem, register_source


def palette_items(app: Any) -> list[PaletteItem]:
    from pepo.tui.settings import SettingsContext, all_sections
    from pepo.tui.settings.screen import open_settings

    items = [PaletteItem("act:settings", "Settings", "action", lambda a: open_settings(a))]
    for spec in all_sections(SettingsContext(app)):
        if spec.factory is None:
            continue
        items.append(
            PaletteItem(
                f"act:settings:{spec.id}",
                f"Settings: {spec.title}",
                "action",
                lambda a, sid=spec.id: open_settings(a, sid),
            )
        )
    return items


def register() -> None:
    register_source("settings", palette_items)
