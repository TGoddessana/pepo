"""Settings > Bots (Set Up) and one page per bot (BOTS group). docs/08 section 4.

Set Up > Bots: "Connectors" (every bot's connectors with their state, "Connect" opens the Connect
window). orca's "Ask before a new Home Chat" (BotsSettingsPane.tsx:44-92) is not here: pepo has no
"New Home Chat" action to ask before (see tui/confirm.py), so a switch would do nothing.

A bot's page: Soul and Memory (open SOUL.md / MEMORY.md in $EDITOR), Permissions, model, name,
Look around, Memory upkeep, stale days, people and access, pause and delete. Every row sends
bot.update with only what it changed; a refusal shows under the row and the old value comes back.
Raising the permission shows the warning the access view shows. orca: bots/BotGeneralSettings.tsx,
BotLookAroundSection.tsx, BotTidyUpSection.tsx (tmp/orca/src/renderer/src/components/settings/bots/).
"""

from __future__ import annotations

import asyncio
import logging
import re
from types import SimpleNamespace
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.widgets import Static

from pepo.contracts.connectors import KIND_LABEL
from pepo.contracts.models import Bot
from pepo.contracts.paths import PepoPaths
from pepo.tui.i18n import t
from pepo.tui.screens.connect import ConnectScreen
from pepo.tui.settings import (
    SearchEntry,
    SectionSpec,
    SettingsContext,
    editor,
    register_provider,
    register_section,
)
from pepo.tui.settings.fields import ActionRow, InfoLine, StackedChoiceRow, TextRow
from pepo.tui.settings.rows import ChoiceRow, Group, SectionBody, ToggleRow
from pepo.tui.theme import TOKENS

log = logging.getLogger("pepo.tui.settings")

PERMISSIONS = (("default", "ask"), ("acceptEdits", "accept_edits"), ("bypassPermissions", "full"))
EVERY = ("every-4h", "every-2h", "twice-daily", "mornings")
STALE_DAYS = (3, 5, 7, 14, 30)
ARMED_S = 4.0
# row key -> (bot.update field, patch key)
LOOK = {
    "look_on": "on",
    "look_every": "every",
    "look_weekdays": "weekdays_only",
    "look_focus": "focus",
}
TIDY = {"tidy_on": "on", "tidy_at": "at"}


# ---------------------------------------------------------------------------------- Set Up > Bots


class BotsSetUp(SectionBody):
    def __init__(self, ctx: SettingsContext, **kw: Any) -> None:
        super().__init__(ctx, t("settings.bots.title"), t("settings.bots.description"), **kw)
        self.connectors: list[dict[str, Any]] = []

    def compose_rows(self) -> ComposeResult:
        yield Group(t("settings.bots.connectors"))
        yield ActionRow(
            t("settings.bots.connectors"),
            t("settings.bots.connectors.description"),
            [("connect", t("settings.bots.connect"))],
            ctx=self.ctx,
            on_press=self.press,
            id="bs-connect",
        )
        yield InfoLine("", id="bs-list")

    def on_mount(self) -> None:
        self.run_worker(self.load(), group="bots-connectors", exclusive=True)

    async def load(self) -> None:
        try:
            res = await self.ctx.call("connectors.list", {})
            bots = await self.ctx.call("bot.list", {})
        except Exception as e:
            if self.is_attached:
                self.query_one("#bs-list", InfoLine).update(
                    t("settings.bots.unreadable", detail=getattr(e, "message", None) or e)
                )
            return
        names = {b["id"]: b["name"] for b in bots.get("bots", [])}
        states = {s["connector_id"]: s for s in res.get("statuses", [])}
        lines = []
        for c in sorted(res.get("connectors", []), key=lambda c: (c.get("created_at", 0), c["id"])):
            st = states.get(c["id"], {})
            state = t(f"connectors.state.{st.get('state') or 'off'}")
            kind = KIND_LABEL.get(c.get("kind", ""), c.get("kind", ""))
            label = c.get("label") or ""
            lines.append(
                f"  {names.get(c.get('bot_id'), '?')}  {kind}{'  ' + label if label else ''}"
                f"  {state}"
            )
        self.connectors = res.get("connectors", [])
        if self.is_attached:
            self.query_one("#bs-list", InfoLine).update(
                "\n".join(lines) if lines else t("settings.bots.none")
            )

    async def press(self, name: str) -> None:
        res = await self.ctx.call("bot.list", {})
        bots = sorted(
            ((b["name"], b["id"]) for b in res.get("bots", [])), key=lambda b: b[0].lower()
        )
        if not bots:
            raise RuntimeError(t("settings.bots.no_bot"))

        async def done(_result: Any) -> None:
            await self.load()

        self.app.push_screen(ConnectScreen(self.ctx.client, bots), done)


# ---------------------------------------------------------------------------------- one bot


def view_of(bot: Bot) -> SimpleNamespace:
    """The bot as the flat "settings" the shared rows read (key -> value)."""
    return SimpleNamespace(
        name=bot.name,
        model=bot.model or "",
        permission_mode=bot.permission_mode,
        stale_days=bot.stale_days if bot.stale_days is not None else 0,
        look_on=bot.look_around.on,
        look_every=bot.look_around.every,
        look_weekdays=bot.look_around.weekdays_only,
        look_focus=bot.look_around.focus,
        tidy_on=bot.tidy_up.on,
        tidy_at=bot.tidy_up.at,
        from_env={},
    )


class BotContext(SettingsContext):
    """A settings context whose "settings" are one bot, and whose update() is bot.update. The
    rows (ToggleRow, ChoiceRow, TextRow) work on it as they do on settings.json."""

    def __init__(self, host: Any, bot: Bot) -> None:
        super().__init__(host)
        self.bot = bot
        self.settings = view_of(bot)  # type: ignore[assignment]
        self.loaded = True

    def take_bot(self, bot: Bot) -> None:
        self.bot = bot
        self.take(view_of(bot))  # type: ignore[arg-type]

    def take(self, raw: Any) -> None:  # type: ignore[override]
        self.settings = raw
        self.loaded = True
        for cb in list(self._listeners):
            try:
                cb(raw)
            except Exception:
                log.exception("bot page listener failed")

    async def update(self, changes: dict[str, Any], reset: list[str] | None = None) -> Any:
        params: dict[str, Any] = {"bot": self.bot.id}
        for key, value in changes.items():
            if key in LOOK:
                params.setdefault("look_around", {})[LOOK[key]] = value
            elif key in TIDY:
                params.setdefault("tidy_up", {})[TIDY[key]] = value
            else:
                params[key] = value
        res = await self.call("bot.update", params)
        self.take_bot(Bot.model_validate(res))
        return self.settings


class NameRow(TextRow):
    def wire(self, text: str) -> tuple[dict[str, Any], list[str]]:
        text = text.strip()
        if not text:
            raise ValueError(t("settings.bot.name.required"))
        return {"name": text}, []


class ModelRow(TextRow):
    """Blank is "the agent's own default" (the model is sent as "")."""

    def wire(self, text: str) -> tuple[dict[str, Any], list[str]]:
        return {"model": text.strip()}, []


class FocusRow(TextRow):
    def wire(self, text: str) -> tuple[dict[str, Any], list[str]]:
        text = text.strip()
        if len(text) > 500:  # orca LOOK_AROUND_FOCUS_MAX_LENGTH
            raise ValueError(t("settings.bot.look.focus.long"))
        return {self.key: text}, []


class TidyAtRow(TextRow):
    def wire(self, text: str) -> tuple[dict[str, Any], list[str]]:
        text = text.strip()
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", text):
            raise ValueError(t("settings.bot.tidy.at.bad"))
        return {self.key: text}, []


class StaleRow(ChoiceRow):
    def value_of(self, settings: Any) -> str:
        return str(settings.stale_days)

    def wire(self, value: str) -> Any:
        return int(value)


class LookEveryRow(StackedChoiceRow):
    """The short choice, and under it the hours the preset looks at (orca's longer label)."""

    def show(self, settings: Any) -> None:
        super().show(settings)
        full = t(f"settings.bot.look.every.{settings.look_every}.full")
        self.query_one(".r-desc", Static).update(full)


class PermissionRow(ChoiceRow):
    """A change sends permission_mode; the page shows the access warning for Full access."""


class BotPage(SectionBody):
    def __init__(self, host_ctx: SettingsContext, bot: Bot, **kw: Any) -> None:
        self.bctx = BotContext(host_ctx.host, bot)
        super().__init__(
            self.bctx,
            bot.name,
            t("settings.bot.description", agent=bot.agent),
            **kw,
        )
        self.paths = PepoPaths.from_env()
        self._off_bot: Any = None
        self._armed: dict[str, float] = {}

    @property
    def bot(self) -> Bot:
        return self.bctx.bot

    def compose_rows(self) -> ComposeResult:
        bot, ctx = self.bot, self.bctx
        yield Group(t("settings.bot.group.bot"))
        yield NameRow(
            "name", t("settings.bot.name"), t("settings.bot.name.description"), ctx=ctx, wide=True
        )
        yield ActionRow(
            t("settings.bot.soul"),
            t("settings.bot.soul.description"),
            [("soul", t("settings.bot.open", file="SOUL.md"))],
            ctx=ctx,
            on_press=self.press,
            id="bp-soul",
        )
        yield ActionRow(
            t("settings.bot.memory"),
            t("settings.bot.memory.description"),
            [("memory", t("settings.bot.open", file="MEMORY.md"))],
            ctx=ctx,
            on_press=self.press,
            id="bp-memory",
        )
        yield Group(t("settings.bot.group.agent"))
        yield ModelRow(
            "model",
            t("settings.bot.model"),
            t("settings.bot.model.description", agent=bot.agent),
            ctx=ctx,
            placeholder=t("settings.bot.model.default"),
            wide=True,
        )
        yield PermissionRow(
            "permission_mode",
            t("settings.bot.permissions"),
            [(t(f"settings.bot.permissions.{word}"), mode) for mode, word in PERMISSIONS],
            t("settings.bot.permissions.description"),
            ctx=ctx,
        )
        yield InfoLine("", id="bp-warning")
        yield Group(t("settings.bot.look"))
        yield ToggleRow(
            "look_on", t("settings.bot.look"), t("settings.bot.look.description"), ctx=ctx
        )
        yield LookEveryRow(
            "look_every",
            t("settings.bot.look.every"),
            [(t(f"settings.bot.look.every.{e}"), e) for e in EVERY],
            t("settings.bot.look.every.every-4h.full"),
            ctx=ctx,
        )
        yield ToggleRow("look_weekdays", t("settings.bot.look.weekdays"), ctx=ctx)
        yield FocusRow(
            "look_focus",
            t("settings.bot.look.focus"),
            t("settings.bot.look.focus.description"),
            ctx=ctx,
            placeholder=t("settings.bot.look.focus.example"),
            wide=True,
        )
        yield ActionRow(
            t("settings.bot.look.now"),
            "",
            [("look", t("settings.bot.look.now"))],
            ctx=ctx,
            on_press=self.press,
            on_show=self.show_runs,
            id="bp-look",
        )
        yield Group(t("settings.bot.tidy"))
        yield ToggleRow(
            "tidy_on", t("settings.bot.tidy"), t("settings.bot.tidy.description"), ctx=ctx
        )
        yield TidyAtRow(
            "tidy_at", t("settings.bot.tidy.at"), t("settings.bot.tidy.at.description"), ctx=ctx
        )
        yield ActionRow(
            t("settings.bot.tidy.now"),
            "",
            [("tidy", t("settings.bot.tidy.now"))],
            ctx=ctx,
            on_press=self.press,
            id="bp-tidy",
        )
        yield StaleRow(
            "stale_days",
            t("settings.bot.stale"),
            [(t("settings.bot.stale.days", days=d), str(d)) for d in STALE_DAYS],
            t("settings.bot.stale.description"),
            ctx=ctx,
        )
        yield Group(t("settings.bot.people"))
        yield InfoLine("", id="bp-people")
        yield ActionRow(
            t("settings.bot.only_me"),
            t("settings.bot.only_me.description"),
            [("only_me", t("settings.bot.only_me.button"))],
            ctx=ctx,
            on_press=self.press,
            id="bp-only-me",
        )
        yield Group(t("settings.bot.group.danger"))
        yield ActionRow(
            t("settings.bot.pause"),
            t("settings.bot.pause.description"),
            [("pause", t("settings.bot.pause.button"))],
            ctx=ctx,
            on_press=self.press,
            id="bp-pause",
        )
        yield ActionRow(
            t("settings.bot.delete"),
            t("settings.bot.delete.description"),
            [("delete", t("settings.bot.delete.button"))],
            ctx=ctx,
            on_press=self.press,
            id="bp-delete",
        )

    def on_mount(self) -> None:
        self._off_bot = self.bctx.host.add_listener(["bot.changed"], self._on_bot_event)

    def on_unmount(self) -> None:
        if self._off_bot:
            self._off_bot()
            self._off_bot = None

    def _on_bot_event(self, topic: str, data: dict[str, Any]) -> None:
        raw = data.get("bot") or {}
        if raw.get("id") == self.bot.id and not data.get("removed"):
            self.bctx.take_bot(Bot.model_validate(raw))

    # ------------------------------------------------------------------ drawing

    def show(self, settings: Any) -> None:
        bot = self.bot
        self.show_runs(settings)
        warn = self.query_one("#bp-warning", InfoLine)
        if bot.permission_mode == "bypassPermissions":
            # the words the access view shows for a bot that never asks (bot_access.json)
            warn.update(
                f"! {t('bot_access.warning', computer=t('bot_access.computer'))}\n"
                f"  {t('bot_access.row.computer')}\n"
                f"  {t('bot_access.row.no_approvals')}\n"
                f"  {t('bot_access.full_access', name=bot.name)}\n"
                f"  {t('bot_access.trust')}"
            )
        elif bot.permission_mode == "dontAsk":
            warn.update(f"! {t('bot_access.row.may_skip_approvals')}")
        else:
            warn.update("")
        people = ", ".join(m.name or m.id for m in bot.members)
        self.query_one("#bp-people", InfoLine).update(
            t("settings.bot.people.list", people=people)
            if people
            else t("settings.bot.people.only_you")
        )
        self.query_one("#bp-only-me", ActionRow).display = bool(bot.members)
        pause = self.query_one("#bp-pause", ActionRow)
        pause.title = t("settings.bot.resume" if bot.paused else "settings.bot.pause")
        pause.button("pause").set_label(
            t("settings.bot.resume.button" if bot.paused else "settings.bot.pause.button")
        )
        pause.state(
            Text(t("settings.bot.paused"), style=TOKENS["status-needs"]) if bot.paused else ""
        )
        tidy = self.query_one("#bp-tidy", ActionRow)
        tidy.state(Text(self.when(bot.tidy_up.last_at, "settings.bot.tidy.last"), style="dim"))

    def show_runs(self, settings: Any) -> None:
        if not self.is_attached:
            return
        look = self.query_one("#bp-look", ActionRow)
        look.state(
            Text(self.when(self.bot.look_around.last_at, "settings.bot.look.last"), style="dim")
        )

    def when(self, at: int | None, key: str) -> str:
        if not at:
            return t(f"{key}.never")
        import time

        ago = max(0, int(time.time() * 1000) - at) // 60_000
        words = (
            t("settings.bot.ago.minutes", n=ago)
            if ago < 60
            else t("settings.bot.ago.hours", n=ago // 60)
            if ago < 1440
            else t("settings.bot.ago.days", n=ago // 1440)
        )
        return t(key, ago=words)

    # ------------------------------------------------------------------ buttons

    def armed(self, name: str) -> bool:
        """Press twice within a few seconds (no blocking dialog, like removing an automation)."""
        loop = asyncio.get_running_loop()
        was = self._armed.get(name)
        if was is not None and loop.time() - was <= ARMED_S:
            self._armed.pop(name, None)
            return True
        self._armed[name] = loop.time()
        return False

    async def press(self, name: str) -> None:
        bot = self.bot
        if name in ("soul", "memory"):
            file = "SOUL.md" if name == "soul" else "MEMORY.md"
            editor.open_file(self.app, self.paths.bot_home(bot.folder) / file)
        elif name == "look":
            await self.ctx.call("bot.look-around.run", {"bot": bot.id})
        elif name == "tidy":
            await self.ctx.call("bot.tidy-up.run", {"bot": bot.id})
        elif name == "pause":
            res = await self.ctx.call("bot.pause", {"bot": bot.id, "paused": not bot.paused})
            self.bctx.take_bot(Bot.model_validate(res))
        elif name == "only_me":
            row = self.query_one("#bp-only-me", ActionRow)
            if not self.armed(name):
                people = ", ".join(m.name or m.id for m in bot.members)
                row.state(
                    Text(
                        t("settings.bot.only_me.again", people=people), style=TOKENS["status-needs"]
                    )
                )
                return
            row.state("")
            res = await self.ctx.call("bot.update", {"bot": bot.id, "members": []})
            self.bctx.take_bot(Bot.model_validate(res))
        elif name == "delete":
            row = self.query_one("#bp-delete", ActionRow)
            if not self.armed(name):
                row.state(
                    Text(
                        t("settings.bot.delete.again", name=bot.name), style=TOKENS["status-needs"]
                    )
                )
                return
            row.state("")
            await self.ctx.call("bot.delete", {"bot": bot.id, "purge": False})


def entries(bot: Bot) -> tuple[SearchEntry, ...]:
    def e(key: str, *kw: str, **fmt: Any) -> SearchEntry:
        desc = t(f"{key}.description", **fmt) if f"{key}.description" in _have() else ""
        return SearchEntry(t(key), desc, kw)

    return (
        e("settings.bot.name", "rename"),
        e("settings.bot.soul", "soul.md", "identity", "purpose"),
        e("settings.bot.memory", "memory.md", "facts"),
        e("settings.bot.model", "agent", agent=bot.agent),
        e("settings.bot.permissions", "approval", "full access", "accept edits", "ask"),
        e("settings.bot.look", "look around", "suggestions"),
        e("settings.bot.look.every", "how often", "hours"),
        e("settings.bot.look.weekdays", "weekdays only"),
        e("settings.bot.look.focus", "look for"),
        e("settings.bot.look.now", "run"),
        e("settings.bot.tidy", "memory upkeep", "tidy up", "memory"),
        e("settings.bot.tidy.at", "nightly", "time"),
        e("settings.bot.tidy.now", "run"),
        e("settings.bot.stale", "old items", "days"),
        e("settings.bot.only_me", "people", "members", "access"),
        e("settings.bot.pause", "resume", "stop"),
        e("settings.bot.delete", "remove"),
    )


def _have() -> dict[str, str]:
    from pepo.tui.i18n import _table

    return _table("en")


def bot_specs(ctx: SettingsContext) -> list[SectionSpec]:
    """One page per bot, from the bots the sidebar already knows."""
    from pepo.tui.plugins.bots import section_of

    section = section_of(ctx.host)
    if section is None:
        return []
    specs: list[SectionSpec] = []
    for i, bot in enumerate(section.sorted_bots()):
        specs.append(
            SectionSpec(
                f"bot-{bot.id}",
                "bots",
                bot.name,
                t("settings.bot.description", agent=bot.agent),
                order=i,
                factory=lambda c, bot=bot: BotPage(c, section.bots.get(bot.id, bot)),
                search=entries(bot),
            )
        )
    return specs


def make(ctx: SettingsContext) -> BotsSetUp:
    return BotsSetUp(ctx)


def register() -> None:
    register_section(
        SectionSpec(
            "bots",
            "setup",
            t("settings.bots.title"),
            t("settings.bots.description"),
            order=40,
            factory=make,
            search=(
                SearchEntry(
                    t("settings.bots.connectors"),
                    t("settings.bots.connectors.description"),
                    ("slack", "telegram", "discord", "connect", "service"),
                ),
            ),
        )
    )
    register_provider(bot_specs)
