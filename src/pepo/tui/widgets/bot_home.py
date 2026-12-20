"""Right panel Home tab: NEEDS YOU (everything waiting on you, every bot and terminal agent), IN
PROGRESS, WAITING, one dim line folding Planned / Snoozed / Stale / Closed, and a Suggestions place.

Order follows orca's Home (docs/05 section 4: Needs you -> In progress -> Waiting -> folded rest ->
Automations -> Suggestions; folded groups become one dim summary line). Groups and their rules
come from pepo.bots.items (orca: tmp/orca/src/shared/bots/bot-item-groups.ts). Data: needs_you.list
+ needs_you.changed for the global list, bot.item.list + bot.item.changed for items.

Enter on a row opens it: an item -> the item view; a chat permission or question -> the bot chat
(or agent session) it came from; a terminal agent -> that agent.

v2.3: sections registered with ext.register_home_section (Automations, Suggestions ...) draw below
the item groups in their `order`; their rows go to the section's on_select / on_key.
"""

from __future__ import annotations

import logging
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from pepo.contracts.items import group_items, is_snoozed
from pepo.contracts.models import BotItem, NeedsYouEntry
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import (
    ITEM_DEFAULT_STALE_DAYS,
    ITEM_GROUP_ROWS,
    ITEM_GROUP_WORDS,
    ITEM_GROUPS_FOLDED_BY_DEFAULT,
    ITEM_LOOKS,
    LOOK_PERMISSION,
    LOOK_QUESTION,
    ItemGroup,
)
from pepo.tui import ext
from pepo.tui.i18n import t
from pepo.tui.plain import plain_text
from pepo.tui.state import RELATIVE_TIMES, relative_time
from pepo.tui.theme import TOKENS

from .rows import two_sided

log = logging.getLogger("pepo.tui.bot_home")

DIM = TOKENS["section-label"]
TOPICS = ["needs_you.changed", "bot.item.changed", "bot.changed"]


def needs_look(e: NeedsYouEntry) -> tuple[str, str]:
    look = LOOK_PERMISSION if e.kind in ("permission", "agent") else LOOK_QUESTION
    return look.glyph, TOKENS[look.color]


async def call_or(client: Any, method: str, params: dict[str, Any], default: Any) -> Any:
    """A call that tolerates methods the daemon does not serve yet (other lanes)."""
    try:
        return await client.call(method, params)
    except RpcError as e:
        if e.code == ErrorCode.METHOD_NOT_FOUND:
            return default
        raise


def _groups_key(groups: dict[ItemGroup, list[BotItem]]) -> tuple:
    return tuple((g, tuple(it.uid for it in rows)) for g, rows in sorted(groups.items()))


class HomeList(OptionList):
    DEFAULT_CSS = """
    HomeList { border: none; background: $pane-panel; height: 1fr; padding: 0; }
    HomeList:focus { border: none; }
    HomeList > .option-list--option-highlighted { background: $pane-row-focus; }
    HomeList > .option-list--option-disabled { color: $foreground; }
    """


class BotHome(Vertical):
    DEFAULT_CSS = """
    BotHome { height: 1fr; background: $pane-panel; padding: 0 0 0 1; }
    BotHome #home-summary { color: $text-muted; height: auto; padding: 1 1 1 0; }
    """
    BINDINGS = [Binding("enter", "open", show=False)]

    def __init__(self, ctx: ext.ViewContext, **kw: Any) -> None:
        super().__init__(id="bot-home", **kw)
        self.add_class(RELATIVE_TIMES)
        self.ctx = ctx
        self.entries: list[NeedsYouEntry] = []
        self.items: dict[str, BotItem] = {}
        self.stale_days: dict[str, int | None] = {}
        self.refs: dict[str, tuple[str, Any]] = {}  # option id -> (kind, payload)
        self._groups_key: Any = None  # which items were in which group when drawn
        self._off: Any = None
        self.sections: list[Any] = []
        for make in ext.load_plugins().home_sections:
            try:
                self.sections.append(make())
            except Exception:
                log.exception("home section failed to start")
        self.sections.sort(key=lambda sec: (sec.order, sec.key))

    def compose(self) -> ComposeResult:
        yield Static("", id="home-summary")
        yield HomeList(id="home-list")

    async def on_mount(self) -> None:
        topics = [*TOPICS, ext.CONNECTED, *(tp for sec in self.sections for tp in sec.topics)]
        self._off = self.ctx.on_event(list(dict.fromkeys(topics)), self._on_event)
        # The app mounts Home at once, often before it has a daemon connection (after `pepo daemon
        # stop` it starts the daemon first): then the load waits for ext.CONNECTED, which also
        # comes after every reconnect, since pushes sent while the daemon was away are lost.
        if self.ctx.connected:
            self.call_after_refresh(self._first_load)

    def on_unmount(self) -> None:
        if self._off:
            self._off()

    async def _first_load(self) -> None:
        try:
            await self.load()
        except Exception:
            log.exception("bot home failed to load")

    async def load(self) -> None:
        client = self.ctx.client
        needs = await call_or(client, "needs_you.list", {}, {"entries": []})
        items = await call_or(
            client, "bot.item.list", {"include_closed": True, "limit": 100}, {"items": []}
        )
        bots = await call_or(client, "bot.list", {}, {"bots": []})
        self.entries = [NeedsYouEntry.model_validate(plain_text(e)) for e in needs["entries"]]
        self.items = {i["uid"]: BotItem.model_validate(i) for i in items["items"]}
        self.stale_days = {
            b["id"]: b.get("stale_days", ITEM_DEFAULT_STALE_DAYS) for b in bots["bots"]
        }
        for sec in self.sections:
            try:
                await sec.load(client)
            except Exception:
                log.exception("home section %s failed to load", sec.key)
        self.render_rows()

    async def _on_event(self, topic: str, data: dict[str, Any]) -> None:
        if topic == ext.CONNECTED:
            await self._first_load()
            return
        changed = False
        for sec in self.sections:
            if topic in sec.topics:
                try:
                    changed = bool(sec.apply_event(topic, data)) or changed
                except Exception:
                    log.exception("home section %s failed on %s", sec.key, topic)
        if topic not in TOPICS:
            if changed:
                self.render_rows()
            return
        if topic == "needs_you.changed":
            self.entries = [
                NeedsYouEntry.model_validate(plain_text(e)) for e in data.get("entries", [])
            ]
        elif topic == "bot.item.changed":
            it = BotItem.model_validate(data["item"])
            self.items[it.uid] = it
        elif topic == "bot.changed":
            bot = data.get("bot") or {}
            if bot.get("id"):
                if data.get("removed"):
                    self.items = {
                        u: i for u, i in self.items.items() if i.owner_bot_id != bot["id"]
                    }
                else:
                    self.stale_days[bot["id"]] = bot.get("stale_days", ITEM_DEFAULT_STALE_DAYS)
        self.render_rows()

    # ------------------------------------------------------------ rows

    def _width(self) -> int:
        w = self.query_one(HomeList).content_region.width
        return max(20, (w or self.size.width or 37) - 1)

    def render_rows(self) -> None:
        now = self.ctx.now()
        width = self._width()
        ol = self.query_one(HomeList)
        keep = ol.highlighted_option.id if ol.highlighted_option is not None else None
        ol.clear_options()
        self.refs = {}
        groups = self._groups(now)
        self._groups_key = _groups_key(groups)
        working = len(groups[ItemGroup.WORKING])
        summary = t("items.home.summary", needs=len(self.entries), working=working)
        self.query_one("#home-summary", Static).update(summary)

        def label(key: str, count: int, first: bool = False) -> None:
            row = two_sided(Text(t(key).upper(), style=f"bold {DIM}"), Text(str(count), DIM), width)
            if not first:
                ol.add_option(Option(Text(""), disabled=True))
            ol.add_option(Option(row, disabled=True))

        label("items.home.needs_you", len(self.entries), first=True)
        if not self.entries:
            ol.add_option(Option(Text(t("items.home.nothing_needs_you"), DIM), disabled=True))
        for e in sorted(self.entries, key=lambda e: (-e.at, e.key)):
            self._add(ol, f"n:{e.key}", self._needs_row(e, now, width), ("needs", e))

        for group in (ItemGroup.WORKING, ItemGroup.WAITING):
            rows = groups[group]
            label(ITEM_GROUP_WORDS[group], len(rows))
            for it in rows[:ITEM_GROUP_ROWS]:
                self._add(ol, f"i:{it.uid}", self._item_row(it, now, width), ("item", it))
            if len(rows) > ITEM_GROUP_ROWS:
                more = t("items.home.more", n=len(rows) - ITEM_GROUP_ROWS)
                ol.add_option(Option(Text(f"  {more}", DIM), disabled=True))

        folded = [
            t("items.home.folded", word=t(ITEM_GROUP_WORDS[g]).lower(), n=len(groups[g]))
            for g in ItemGroup
            if g in ITEM_GROUPS_FOLDED_BY_DEFAULT and groups[g]
        ]
        if folded:
            ol.add_option(Option(Text(""), disabled=True))
            ol.add_option(Option(Text(" · ".join(folded), DIM), disabled=True))
        for sec in self.sections:
            if getattr(sec, "hidden", False):  # v2.13: a block with nothing to show yet
                continue
            label(sec.title_key, sec.count())
            try:
                rows = sec.rows(now, width)
            except Exception:
                log.exception("home section %s failed to draw", sec.key)
                rows = []
            for row in rows:
                if row.disabled:
                    ol.add_option(Option(row.prompt, disabled=True))
                else:
                    self._add(ol, f"s:{sec.key}:{row.id}", row.prompt, ("section", (sec, row)))
        if not any(sec.key == "suggestions" for sec in self.sections):
            label("items.home.suggestions", 0)
            ol.add_option(Option(Text(t("items.home.suggestions_later"), DIM), disabled=True))
        if keep is not None and keep in self.refs:
            ol.highlighted = ol.get_option_index(keep)

    def _groups(self, now: int) -> dict[ItemGroup, list[BotItem]]:
        return group_items(
            self.items.values(), lambda b: self.stale_days.get(b, ITEM_DEFAULT_STALE_DAYS), now
        )

    def refresh_times(self) -> None:
        """The app's 30 s tick: rewrite in place only the rows whose time text moved, so the
        highlight, focus and scroll stay. An item that changed group with time (went stale, a
        snooze ended) needs the full render."""
        if not self.is_mounted or self._groups_key is None:
            return
        now = self.ctx.now()
        if _groups_key(self._groups(now)) != self._groups_key:
            self.render_rows()
            return
        width = self._width()
        ol = self.query_one(HomeList)
        for oid, (kind, payload) in self.refs.items():
            if kind == "section":
                continue
            row = (
                self._item_row(payload, now, width)
                if kind == "item"
                else self._needs_row(payload, now, width)
            )
            if ol.get_option(oid).prompt != row:
                ol.replace_option_prompt(oid, row)

    def _needs_row(self, e: NeedsYouEntry, now: int, width: int) -> Text:
        glyph, color = needs_look(e)
        left = Text()
        left.append(f"{glyph} ", color)
        left.append(e.title)
        meta = e.source or ""
        if e.kind == "item":
            meta = relative_time(e.at, now)
        return two_sided(left, Text(meta, DIM), width)

    def _item_row(self, it: BotItem, now: int, width: int) -> Text:
        look = ITEM_LOOKS[it.status]
        left = Text()
        left.append(f"{look.glyph} ", TOKENS[look.color])
        left.append(f"#{it.number} {it.title}")
        if it.status == "waiting" and it.wait_text:
            meta = t("items.home.until", what=it.wait_text)
        elif is_snoozed(it, now):
            meta = t("items.group.snoozed").lower()
        else:
            meta = relative_time(it.last_activity_at, now)
        return two_sided(left, Text(meta, DIM), width)

    def _add(self, ol: OptionList, oid: str, prompt: Text, ref: tuple[str, Any]) -> None:
        self.refs[oid] = ref
        ol.add_option(Option(prompt, id=oid))

    # ------------------------------------------------------------ open

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if event.option.id:
            self.run_worker(self.open_ref(event.option.id))

    async def on_key(self, event: Any) -> None:
        """v2.3: a letter on a section row goes to that section (run now, dismiss ...)."""
        ol = self.query_one(HomeList)
        opt = ol.highlighted_option
        if opt is None or not opt.id or event.key == "enter":
            return
        ref = self.refs.get(opt.id)
        if ref is None or ref[0] != "section":
            return
        sec, row = ref[1]
        if await sec.on_key(self.ctx, row, event.key):
            event.stop()
            event.prevent_default()

    async def action_open(self) -> None:
        ol = self.query_one(HomeList)
        if ol.highlighted_option is not None and ol.highlighted_option.id:
            await self.open_ref(ol.highlighted_option.id)

    async def open_ref(self, oid: str) -> None:
        ref = self.refs.get(oid)
        if ref is None:
            return
        kind, payload = ref
        if kind == "section":
            sec, row = payload
            await sec.on_select(self.ctx, row)
            return
        if kind == "item":
            await self.ctx.open(ext.OpenView("item", payload.uid, title=f"#{payload.number}"))
            return
        e: NeedsYouEntry = payload
        if e.kind == "item":
            await self.ctx.open(ext.OpenView("item", e.ref, title=e.title.split(" ")[0]))
        elif e.kind == "access":  # v2.3 lane N: tui/widgets/access.py
            await self.ctx.open(ext.OpenView("access", e.ref, title=e.source or "access"))
        elif e.kind in ("permission", "question", "connector"):
            if e.bot_id and e.chat_id:
                await self.ctx.open(ext.OpenView("bot-chat", e.chat_id, title=e.source))
            elif e.chat_id:
                await self.ctx.open(ext.OpenView("agent-session", e.chat_id, title=e.source))
            elif e.agent_session_id:
                await self.ctx.open_agent(e.agent_session_id)
        else:
            await self.ctx.open_agent(e.agent_session_id or e.ref)
