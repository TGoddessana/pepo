"""Lane G's TUI plugin: the bot Home panel, the item view and the Activity inbox."""

from __future__ import annotations

from typing import Any

from pepo.tui import ext


def open_inbox(app: Any) -> None:
    from pepo.tui.widgets.inbox import InboxScreen

    app.push_screen(InboxScreen(ext.ViewContext(app)))


def _palette(app: Any) -> list[Any]:
    from pepo.tui.i18n import t
    from pepo.tui.widgets.palette import PaletteItem

    return [PaletteItem("items:activity", t("items.inbox.palette"), "action", open_inbox)]


def register() -> None:
    from pepo.tui.widgets.bot_home import BotHome
    from pepo.tui.widgets.item_pane import ItemPane
    from pepo.tui.widgets.palette import register_source

    ext.register_home(lambda ctx: BotHome(ctx))
    ext.register_view("item", lambda ctx: ItemPane(ctx))
    register_source("activity", _palette)
