"""Lane P TUI plugin: the Bots home board (center view "bots") and its palette entry.

The board shows when no tab is open (TabArea.show_group), from the palette ("Bots home") and from
Enter on the BOTS header in the sidebar (BotsSection.on_select -> PepoApp.show_bots_board).
"""

from __future__ import annotations

from typing import Any

from pepo.tui import ext
from pepo.tui.i18n import t
from pepo.tui.widgets.palette import PaletteItem, register_source


def register() -> None:
    from pepo.tui.widgets.bot_home_board import make_board

    ext.register_view("bots", make_board)
    register_source("bots-home", palette_items)


def palette_items(app: Any) -> list[PaletteItem]:
    return [PaletteItem("act:bots-home", t("bots_home.palette"), "action", open_board)]


async def open_board(app: Any) -> None:
    await app.show_bots_board()
