"""SUGGESTIONS in the Home panel (v2.3, lane N; ext.register_home_section, order 20, after
Automations as in orca's Home): the newest new suggestions from Look around, at most
SUGGESTION_LIMITS["shown"] (orca: "Shown before Show N more", tmp/orca/src/shared/bots/
bot-look-around.ts:107-115).

Keys on a row: Enter or s = start (its ask goes to the bot's Home Chat as you), d = dismiss,
l = look now on that row's bot. With nothing suggested, one row per bot that looks around offers
"look now". Data: bot.suggestion.list + bot.suggestion.changed, bot.list + bot.changed.
"""

from __future__ import annotations

import logging
from typing import Any

from rich.text import Text

from pepo.contracts.connectors import SUGGESTION_LIMITS, Suggestion
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.tui import ext, glyphs
from pepo.tui.i18n import t
from pepo.tui.state import relative_time
from pepo.tui.theme import TOKENS

from .rows import two_sided

log = logging.getLogger("pepo.tui.suggestions")

DIM = TOKENS["section-label"]


async def _call_or(client: Any, method: str, params: dict[str, Any], default: Any) -> Any:
    try:
        return await client.call(method, params)
    except RpcError as e:
        if e.code == ErrorCode.METHOD_NOT_FOUND:
            return default
        raise


class SuggestionsSection:
    key = "suggestions"
    order = 20
    title_key = "people.suggestions.title"
    topics = ["bot.suggestion.changed", "bot.changed"]

    def __init__(self) -> None:
        self.items: dict[str, Suggestion] = {}
        self.bots: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------ data

    async def load(self, client: Any) -> None:
        res = await _call_or(
            client, "bot.suggestion.list", {"status": "new", "limit": 50}, {"suggestions": []}
        )
        bots = await _call_or(client, "bot.list", {}, {"bots": []})
        self.items = {s["id"]: Suggestion.model_validate(s) for s in res.get("suggestions", [])}
        self.bots = {b["id"]: b for b in bots.get("bots", [])}

    def apply_event(self, topic: str, data: dict[str, Any]) -> bool:
        if topic == "bot.suggestion.changed":
            s = Suggestion.model_validate(data["suggestion"])
            if data.get("removed") or s.status != "new":
                return self.items.pop(s.id, None) is not None
            self.items[s.id] = s
            return True
        if topic == "bot.changed":
            bot = data.get("bot") or {}
            if not bot.get("id"):
                return False
            if data.get("removed"):
                self.bots.pop(bot["id"], None)
                self.items = {k: v for k, v in self.items.items() if v.bot_id != bot["id"]}
            else:
                self.bots[bot["id"]] = bot
            return True
        return False

    def newest(self) -> list[Suggestion]:
        return sorted(self.items.values(), key=lambda s: (-s.created_at, s.id))

    def count(self) -> int:
        return len(self.items)

    def _bot_name(self, bot_id: str) -> str:
        return (self.bots.get(bot_id) or {}).get("name") or bot_id

    def _looking_bots(self) -> list[dict[str, Any]]:
        out = []
        for b in self.bots.values():
            la = b.get("look_around") or {}
            if la.get("on", True) and not b.get("paused"):
                out.append(b)
        return sorted(out, key=lambda b: b.get("name", ""))

    # ------------------------------------------------------------------ rows

    def rows(self, now_ms: int, width: int) -> list[ext.HomeRow]:
        shown = SUGGESTION_LIMITS["shown"]
        items = self.newest()
        out: list[ext.HomeRow] = []
        for s in items[:shown]:
            left = Text()
            left.append(f"{glyphs.g(glyphs.NEXT)} ", TOKENS["status-waiting"])
            left.append(s.title)
            meta = f"{self._bot_name(s.bot_id)} {glyphs.g(glyphs.SEP)} {relative_time(s.created_at, now_ms)}"
            out.append(ext.HomeRow(f"s:{s.id}", two_sided(left, Text(meta, DIM), width), s))
        if len(items) > shown:
            more = glyphs.sym(t("people.suggestions.more", n=len(items) - shown))
            out.append(ext.HomeRow("more", Text(f"  {more}", DIM), disabled=True))
        if items:
            out.append(
                ext.HomeRow(
                    "keys", Text(glyphs.sym(t("people.suggestions.keys")), DIM), disabled=True
                )
            )
            return out
        looking = self._looking_bots()
        if not looking:
            # no bots yet: the Home panel's own words; bots with Look around off: say so
            key = "people.suggestions.none" if self.bots else "items.home.suggestions_later"
            out.append(ext.HomeRow("none", Text(t(key), DIM), disabled=True))
            return out
        for b in looking[:shown]:
            la = b.get("look_around") or {}
            last = la.get("last_at")
            meta = (
                t("people.suggestions.looked", when=relative_time(last, now_ms))
                if last
                else t("people.suggestions.not_yet")
            )
            left = Text()
            left.append(f"{glyphs.g(glyphs.NEXT)} ", DIM)
            left.append(t("people.suggestions.look_now", bot=b.get("name", b["id"])))
            out.append(ext.HomeRow(f"b:{b['id']}", two_sided(left, Text(meta, DIM), width), b))
        return out

    # ------------------------------------------------------------------ actions

    def _notify(self, ctx: ext.ViewContext, text: str, error: bool = False) -> None:
        notify = getattr(ctx.host, "notify", None)
        if callable(notify):
            notify(text, severity="error" if error else "information")

    async def _do(self, ctx: ext.ViewContext, method: str, params: dict[str, Any], ok: str) -> None:
        try:
            await ctx.client.call(method, params)
        except RpcError as e:
            self._notify(ctx, e.message, error=True)
            return
        if ok:
            self._notify(ctx, ok)

    def _bot_of(self, row: ext.HomeRow) -> str | None:
        if isinstance(row.payload, Suggestion):
            return row.payload.bot_id
        if isinstance(row.payload, dict):
            return row.payload.get("id")
        return None

    async def on_select(self, ctx: ext.ViewContext, row: ext.HomeRow) -> None:
        if isinstance(row.payload, Suggestion):
            await self._start(ctx, row.payload)
        elif self._bot_of(row):
            await self._look(ctx, row)

    async def _start(self, ctx: ext.ViewContext, s: Suggestion) -> None:
        await self._do(
            ctx,
            "bot.suggestion.start",
            {"id": s.id},
            t("people.suggestions.started", bot=self._bot_name(s.bot_id)),
        )

    async def _look(self, ctx: ext.ViewContext, row: ext.HomeRow) -> None:
        bot_id = self._bot_of(row)
        if bot_id:
            await self._do(
                ctx,
                "bot.look-around.run",
                {"bot": bot_id},
                t("people.suggestions.looking", bot=self._bot_name(bot_id)),
            )

    async def on_key(self, ctx: ext.ViewContext, row: ext.HomeRow, key: str) -> bool:
        if key == "s" and isinstance(row.payload, Suggestion):
            await self._start(ctx, row.payload)
            return True
        if key == "d" and isinstance(row.payload, Suggestion):
            await self._do(ctx, "bot.suggestion.dismiss", {"id": row.payload.id}, "")
            return True
        if key == "l" and self._bot_of(row):
            await self._look(ctx, row)
            return True
        return False
