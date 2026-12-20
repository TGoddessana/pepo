"""Lane F TUI plugin: BOTS in the sidebar, and palette entries for each bot and "New bot".

Selecting a bot or one of its chats opens ext.OpenView("bot-chat", <chat session id>), which lane
E's chat view renders. "New bot" (palette) opens the three-step New bot screen
(screens/new_bot.py), which calls bot.create and opens the new bot's Home Chat.
"""

from __future__ import annotations

from typing import Any

from pepo.tui import ext
from pepo.tui.i18n import t
from pepo.tui.theme import TOKENS
from pepo.tui.widgets.bot_tree import BotsSection
from pepo.tui.widgets.palette import PaletteItem, register_source


def register() -> None:
    ext.register_sidebar_section(BotsSection)
    register_source("bots", palette_items)


def section_of(app: Any) -> BotsSection | None:
    state = getattr(app, "state", None)
    for sec in getattr(state, "sections", None) or []:
        if isinstance(sec, BotsSection):
            return sec
    return None


def palette_items(app: Any) -> list[PaletteItem]:
    items = [PaletteItem("act:new-bot", t("bots.palette.new_bot"), "action", open_new_bot, meta="")]
    sec = section_of(app)
    if sec is None:
        return items
    for bot in sec.sorted_bots():
        look, _ = sec.bot_look(bot)
        items.append(
            PaletteItem(
                f"bot:{bot.id}",
                bot.name,
                "bot",
                lambda a, ref=bot.id: open_bot(a, ref),
                meta=t(look.word),
                glyph=look.glyph,
                glyph_color=TOKENS[look.color],
            )
        )
    return items


async def open_bot(app: Any, bot_id: str) -> None:
    """Open a bot's Home Chat, creating it on first use."""
    res = await app.client.call("bot.chat.open", {"bot": bot_id})
    bot = (await app.client.call("bot.get", {"bot": bot_id}))["bot"]
    sec = section_of(app)
    if sec is not None:
        sec.apply_event("bot.changed", {"bot": bot, "chats": _open_chats(sec, bot, res)})
    await app.open_view(ext.OpenView("bot-chat", res["chat"]["id"], title=bot["name"]))


def _open_chats(sec: BotsSection, bot: dict[str, Any], opened: dict[str, Any]) -> list[Any]:
    known = [c.model_dump(mode="json") for c in sec.chats.get(bot["id"], [])]
    if all(c["id"] != opened["bot_chat"]["id"] for c in known):
        known.insert(0, opened["bot_chat"])
    return known


def open_new_bot(app: Any) -> None:
    """The New bot window. It creates the bot itself; when it closes with a bot, the sidebar
    learns it and its Home Chat opens."""
    from pepo.tui.screens.new_bot import NewBotResult, NewBotScreen

    def done(res: NewBotResult | None) -> None:
        if res is None:
            return
        bot = dict(res.bot)
        sec = section_of(app)
        if sec is not None:
            # chats the daemon already reported for the bot stay; with no "chats" key apply_event
            # keeps what it has
            event: dict[str, Any] = {"bot": bot}
            if res.opened is not None:
                bot["home_chat_id"] = res.opened["bot_chat"]["id"]
                event["chats"] = _open_chats(sec, bot, res.opened)
            sec.apply_event("bot.changed", event)
            sec.expanded.add(bot["id"])
        if res.opened is not None:
            view = ext.OpenView("bot-chat", res.opened["chat"]["id"], title=bot["name"])
            app.run_worker(app.open_view(view))

    app.push_screen(NewBotScreen(app.client), done)
