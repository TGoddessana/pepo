"""Lane H TUI plugin: the "group-room" view, the GROUPS sidebar section, palette entries (open a
room, new room)."""

from __future__ import annotations

import logging
from typing import Any

from rich.text import Text

from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.tui import ext
from pepo.tui.i18n import t
from pepo.tui.theme import TOKENS
from pepo.tui.widgets.add_menu import AddItem
from pepo.tui.widgets.group_room import (
    TURN_LOOKS,
    GroupRoomView,
    NewGroupScreen,
    bot_names,
)
from pepo.tui.widgets.palette import PaletteItem, register_source
from pepo.tui.widgets.sidebar import RowSpec

log = logging.getLogger("pepo.tui.groups")

VIEW = "group-room"
DIM = TOKENS["section-label"]


def open_room(group: dict[str, Any]) -> ext.OpenView:
    return ext.OpenView(VIEW, group["id"], title=f"# {group['name']}")


class GroupsSection:
    """The rooms, listed under the bots in BOTS: "(2) name", its busiest member state on the
    right."""

    key = "groups"
    order = 1
    kinds = {"group"}

    def __init__(self) -> None:
        self.groups: dict[str, dict[str, Any]] = {}

    async def load(self, client: Any) -> None:
        try:
            res = await client.call("bot.group.list", {})
        except RpcError as e:
            if e.code != ErrorCode.METHOD_NOT_FOUND:
                raise
            return
        self.groups = {g["id"]: g for g in res.get("groups", [])}

    def add_items(self, app: Any) -> list[AddItem]:
        from pepo.tui.plugins.bots import section_of

        bots = section_of(app)
        enough = bots is None or len(bots.bots) >= 2  # a room of one bot is just its chat
        return [AddItem("group", t("group.new_short"), "g", new_room, enabled=enough)]

    def apply_event(self, topic: str, data: dict[str, Any]) -> bool:
        if topic != "bot.group.message":
            return False
        g = data.get("group")
        if not g or self.groups.get(g["id"]) == g:
            return False
        self.groups[g["id"]] = g
        return True

    def rows(self, now_ms: int) -> list[RowSpec]:
        out: list[RowSpec] = []
        for g in sorted(self.groups.values(), key=lambda g: g["name"].lower()):
            turns = {m.get("turn") for m in g.get("members", [])}
            busy = next((s for s in ("working", "reserved") if s in turns), None)
            if busy:
                glyph, color = TURN_LOOKS[busy]
                right = Text(f"{glyph} {t(f'group.turn.{busy}')}", TOKENS[color])
            else:
                right = Text(t("group.row"), DIM)
            left = Text(f"({len(g.get('members', []))})".ljust(6), DIM)  # as wide as a bot's face
            left.append(g["name"], TOKENS["speaker-you"])
            out.append(
                RowSpec(
                    f"group:{g['id']}",
                    "group",
                    ref=g["id"],
                    lines=[(left, right)],
                    opens=(open_room(g).group_id,),
                )
            )
        return out

    def on_select(self, kind: str, ref: str) -> ext.OpenView | None:
        g = self.groups.get(ref)
        return open_room(g) if g else ext.OpenView(VIEW, ref)


def _section(app: Any) -> GroupsSection | None:
    for sec in getattr(getattr(app, "state", None), "sections", []) or []:
        if isinstance(sec, GroupsSection):
            return sec
    return None


async def new_room(app: Any) -> None:
    """Palette action: the new-room modal, then open the room."""
    names = sorted((await bot_names(app.client)).values(), key=str.lower)

    async def opened(group: dict[str, Any] | None) -> None:
        if group is None:
            return
        sec = _section(app)
        if sec is not None:
            sec.groups[group["id"]] = group
        await app.open_view(open_room(group))

    app.push_screen(NewGroupScreen(app.client, names), opened)


def palette_items(app: Any) -> list[PaletteItem]:
    items = [PaletteItem("group:new", t("group.new"), "action", new_room)]
    sec = _section(app)
    for g in sec.groups.values() if sec else []:
        ov = open_room(g)
        items.append(
            PaletteItem(
                f"group:{g['id']}",
                f"# {g['name']}",
                "group",
                lambda a, ov=ov: a.open_view(ov),
                meta=t("group.bots", n=len(g.get("members", []))),
            )
        )
    return items


def register() -> None:
    ext.register_view(VIEW, lambda ctx: GroupRoomView(ctx))
    ext.register_sidebar_section(GroupsSection)
    register_source("groups", palette_items)
