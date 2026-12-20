"""Settings > Agent Session Search (docs/11 section 3). orca: SessionHistorySettingsPane.tsx
("Search inside sessions", "Open in the sidebar" / "Open") and SessionSearchAdvancedSection.tsx
("Advanced", "Clear search data", its two descriptions and the confirm). orca's list of paired
computers has one line here: this computer.
"""

from __future__ import annotations

from typing import Any

from rich.text import Text
from textual.app import ComposeResult

from pepo.tui.i18n import t
from pepo.tui.screens.forms import Choice
from pepo.tui.screens.p5_dialogs import AskScreen
from pepo.tui.settings import SearchEntry, SectionSpec, SettingsContext, register_section
from pepo.tui.settings.fields import ActionRow
from pepo.tui.settings.rows import ChoiceRow, Group, SectionBody, SettingRow
from pepo.tui.theme import TOKENS

DAYS = (7, 30, 90, 365)


class SearchRow(SettingRow):
    """On / Off for searching inside sessions. It goes through sessions.set-search, which also
    starts (or drops) the index, not through a plain settings write."""

    def control(self) -> Any:
        return Choice([(t("settings.on"), "on"), (t("settings.off"), "off")], id="sh-enabled")

    def show(self, settings: Any) -> None:
        super().show(settings)
        choice = self.query_one(Choice)
        choice.index = 0 if settings.session_search_enabled else 1
        choice.refresh()

    def on_choice_changed(self, event: Choice.Changed) -> None:
        event.stop()
        self.run_worker(self._set(event.choice.value == "on"), group="sh-enabled")

    async def _set(self, on: bool) -> None:
        try:
            await self.ctx.call("sessions.set-search", {"enabled": on})
            await self.ctx.load()
            self.say(None)
        except Exception as e:
            self.say(e)
            self.show(self.ctx.settings)


class HistoryRow(ChoiceRow):
    def value_of(self, settings: Any) -> str:
        return str(settings.session_search_history_days or "all")

    def on_choice_changed(self, event: Choice.Changed) -> None:
        event.stop()
        self.run_worker(self._set(event.choice.value), group="sh-history")

    async def _set(self, value: str) -> None:
        params = {"all_history": True} if value == "all" else {"history_days": int(value)}
        try:
            await self.ctx.call("sessions.set-search", params)
            await self.ctx.load()
            self.say(None)
        except Exception as e:
            self.say(e)
            self.show(self.ctx.settings)


class SessionHistorySection(SectionBody):
    def __init__(self, ctx: SettingsContext, **kw: Any) -> None:
        super().__init__(ctx, t("sessions.title"), t("sessions.description"), **kw)
        self._off_events: Any = None

    def compose_rows(self) -> ComposeResult:
        yield SearchRow(
            "session_search_enabled",
            t("sessions.search_inside"),
            t("sessions.search_inside.description"),
            ctx=self.ctx,
            id="sh-search",
        )
        yield HistoryRow(
            "session_search_history_days",
            t("sessions.history"),
            [(t("sessions.history.all"), "all")]
            + [(t("sessions.history.days", days=d), str(d)) for d in DAYS],
            t("sessions.history.description"),
            ctx=self.ctx,
            id="sh-history",
        )
        yield ActionRow(
            t("sessions.rebuild.title"),
            t("sessions.rebuild.description"),
            [("rebuild", t("sessions.rebuild"))],
            ctx=self.ctx,
            on_press=self.press,
            id="sh-status",
        )
        yield ActionRow(
            t("sessions.open.title"),
            t("sessions.open.description"),
            [("open", t("sessions.open"))],
            ctx=self.ctx,
            on_press=self.press,
            id="sh-open",
        )
        yield Group(t("sessions.advanced"))
        yield ActionRow(
            t("sessions.clear"),
            t("sessions.clear.disabled"),
            [("clear", t("sessions.clear.button"))],
            ctx=self.ctx,
            on_press=self.press,
            id="sh-clear",
        )

    def on_mount(self) -> None:
        super().on_mount()
        self._off_events = self.ctx.host.add_listener(["sessions.index"], self._on_event)
        self.run_worker(self.reload(), group="sh-load", exclusive=True)

    def on_unmount(self) -> None:
        super().on_unmount()
        if self._off_events:
            self._off_events()
            self._off_events = None

    async def _on_event(self, topic: str, data: dict[str, Any]) -> None:
        if self.is_attached and isinstance(data.get("status"), dict):
            self.draw(data["status"])

    async def reload(self) -> None:
        try:
            status = await self.ctx.call("sessions.status")
        except Exception as e:
            if self.is_attached:
                self.query_one("#sh-status", ActionRow).error(e)
            return
        if self.is_attached:
            self.draw(status)

    def draw(self, st: dict[str, Any]) -> None:
        row = self.query_one("#sh-status", ActionRow)
        if st.get("scanning"):
            word, style = t("sessions.status.scanning"), TOKENS["status-waiting"]
        elif not st["enabled"]:
            word, style = t("sessions.status.off", sessions=st["sessions"]), "dim"
        else:
            word = t(
                "sessions.status.on",
                indexed=st["indexed_sessions"],
                sessions=st["sessions"],
                messages=st["indexed_messages"],
                size=st["size_bytes"] // 1024,
            )
            style = TOKENS["status-working"]
        row.state(Text(word + "  ", style=style))
        row.error(st.get("last_error"))
        clear = self.query_one("#sh-clear", ActionRow)
        words = t("sessions.clear.enabled" if st["enabled"] else "sessions.clear.disabled")
        clear.query_one(".r-desc").update(words)  # type: ignore[attr-defined]

    async def press(self, name: str) -> None:
        if name == "rebuild":
            self.draw({**(await self.ctx.call("sessions.reindex"))})
        elif name == "open":
            from pepo.tui.screens.sessions import SessionSearchScreen

            self.app.push_screen(SessionSearchScreen(self.ctx.host))
        elif name == "clear":
            self.app.push_screen(
                AskScreen(
                    t("sessions.clear.title"),
                    t(
                        "sessions.clear.enabled"
                        if self.ctx.settings.session_search_enabled
                        else "sessions.clear.disabled"
                    ),
                    t("sessions.clear.button"),
                ),
                self._cleared,
            )

    def _cleared(self, yes: bool | None) -> None:
        if yes:
            self.run_worker(self._clear(), group="sh-clear", exclusive=True)

    async def _clear(self) -> None:
        was_on = self.ctx.settings.session_search_enabled
        row = self.query_one("#sh-clear", ActionRow)
        try:
            status = await self.ctx.call("sessions.clear-index")
            await self.ctx.load()
        except Exception:
            row.error(t("sessions.clear.error"))
            return
        self.draw(status)
        self.app.notify(t("sessions.cleared_off" if was_on else "sessions.cleared"))


def make(ctx: SettingsContext) -> SessionHistorySection:
    return SessionHistorySection(ctx)


def register() -> None:
    register_section(
        SectionSpec(
            "session-history",
            "workflows",
            t("sessions.title"),
            t("sessions.description"),
            order=20,
            factory=make,
            search=(
                SearchEntry(
                    t("sessions.search_inside"),
                    t("sessions.search_inside.description"),
                    ("history", "search", "index", "transcript", "sessions", "resume"),
                ),
                SearchEntry(
                    t("sessions.clear"), t("sessions.clear.disabled"), ("delete", "index", "data")
                ),
            ),
        )
    )
