"""The settings page: a full screen over the app, like orca's (docs/08 section 3).

Left: a search field and the sections under orca's groups; right: the open section. Moving in the
list opens the section under the cursor. `/` searches, Esc clears the search, then closes.
Each section's body is mounted on first use and kept, so its rows keep their place.
"""

from __future__ import annotations

import logging
from typing import Any

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import ContentSwitcher, Input, OptionList, Static
from textual.widgets.option_list import Option

from pepo.tui.ext import CONNECTED
from pepo.tui.i18n import t
from pepo.tui.theme import TOKENS

from . import GROUPS, SectionSpec, SettingsContext, all_sections, error_text
from .fields import FIELDS_CSS
from .rows import ROWS_CSS
from .search import SearchResult, search

log = logging.getLogger("pepo.tui.settings")

GROUP_TITLES = dict(GROUPS)
HEADER_PREFIX = "group:"
# items sit under their group title, like the app sidebar
INDENT = "   "
RESULT_PREFIX = "result:"
# settings.changed: new values; bots and projects come and go, and each has a page
PAGE_TOPICS = ["settings.changed", "bot.changed", "project.changed", CONNECTED]
NARROW_BELOW = 90  # docs/08 section 3: under this only the list shows, Enter opens a section


class SettingsScreen(Screen[None]):
    DEFAULT_CSS = (
        ROWS_CSS
        + FIELDS_CSS
        + """
    SettingsScreen { background: $pane-main; layout: vertical; }
    SettingsScreen #st-top, SettingsScreen #st-bottom { height: 1; background: $pane-bar;
        padding: 0 1; color: $text-muted; }
    SettingsScreen #st-main { height: 1fr; }
    SettingsScreen #st-nav { width: 32; background: $pane-sidebar; padding-top: 1; }
    SettingsScreen #st-search { margin: 0 1 1 1; border: none; height: 1; padding: 0 1;
        background: $field; color: $field-text; }
    SettingsScreen #st-search:focus { background: $field-focus; }
    SettingsScreen #st-list { height: 1fr; border: none; background: $pane-sidebar;
        padding: 0; scrollbar-size-vertical: 1; }
    SettingsScreen #st-list:focus { border: none; }
    SettingsScreen #st-list > .option-list--option-disabled { color: $section-label; }
    SettingsScreen #st-list > .option-list--option-highlighted { background: $pane-row-focus;
        text-style: bold; }
    SettingsScreen #st-body { width: 1fr; }
    SettingsScreen #st-empty { padding: 1 3; color: $text-muted; }
    SettingsScreen.-narrow #st-nav { width: 1fr; }
    SettingsScreen.-narrow #st-body { display: none; }
    SettingsScreen.-narrow.-reading #st-nav { display: none; }
    SettingsScreen.-narrow.-reading #st-body { display: block; }
    """
    )
    BINDINGS = [
        Binding("escape", "back", show=False),
        Binding("slash", "search", show=False),
    ]

    def __init__(self, host: Any, section: str | None = None, entry: str | None = None) -> None:
        super().__init__()
        self.host = host
        self.ctx = SettingsContext(host)
        self.ctx.open_section = self.open_section
        self.want = section
        self.want_entry = entry
        self.specs: dict[str, SectionSpec] = {}
        self.results: dict[str, SearchResult] = {}  # option id -> result, while a query shows
        self.current: str | None = None
        self._off: Any = None

    @property
    def narrow(self) -> bool:
        return self.has_class("-narrow")

    @property
    def searching(self) -> bool:
        return bool(self.query_one("#st-search", Input).value.strip())

    def compose(self) -> ComposeResult:
        yield Static(
            Text.assemble((" pepo", "bold"), (f"  › {t('settings.title')}", "dim")), id="st-top"
        )
        with Horizontal(id="st-main"):
            with Vertical(id="st-nav"):
                yield Input(placeholder=t("settings.search"), id="st-search")
                yield OptionList(id="st-list")
            with ContentSwitcher(id="st-body"):
                yield Static("", id="st-empty")
        yield Static(t("settings.keys"), id="st-bottom")

    async def on_mount(self) -> None:
        self._off = self.host.add_listener(PAGE_TOPICS, self._on_event)
        self.set_class(self.size.width < NARROW_BELOW, "-narrow")
        self.rebuild()
        self.query_one("#st-list", OptionList).focus()
        self.run_worker(self._load(), group="settings-load", exclusive=True)
        # the page opens on the first real section, not on the checklist row at the top (v2.9)
        first = self.want or next(
            (s.id for s in self.specs.values() if s.factory and s.group != "top"), None
        )
        if first:
            # asked for by name (the palette): a narrow window shows the section itself
            await self.open_section(first, self.want_entry, reading=bool(self.want))

    def on_resize(self, event: events.Resize) -> None:
        narrow = event.size.width < NARROW_BELOW
        if narrow != self.narrow:
            self.set_class(narrow, "-narrow")
            if not narrow:
                self.remove_class("-reading")

    def on_unmount(self) -> None:
        if self._off:
            self._off()
            self._off = None

    async def _load(self) -> None:
        try:
            await self.ctx.load()
        except Exception as e:
            log.info("settings.get failed: %s", e)
            self.notify(t("settings.load_failed", detail=error_text(e)), severity="error")
            return
        self.rebuild()  # badges may depend on the settings

    def _on_event(self, topic: str, data: dict[str, Any]) -> None:
        if topic == CONNECTED:
            self.run_worker(self._load(), group="settings-load", exclusive=True)
        elif topic in ("bot.changed", "project.changed"):
            self.call_after_refresh(self.rebuild)
        elif data.get("settings"):
            self.ctx.take(data["settings"])

    # ------------------------------------------------------------------ the list

    def rebuild(self) -> None:
        """The list: sections under their groups, or, while a query is typed, ranked results
        ("Section › Setting", orca's SettingsSidebarSearch)."""
        if not self.is_attached:
            return
        query = self.query_one("#st-search", Input).value
        all_specs = all_sections(self.ctx)
        self.specs = {s.id: s for s in all_specs}
        lst = self.query_one("#st-list", OptionList)
        keep = self.current
        lst.clear_options()
        self.results = {}
        if query.strip():
            found = search(query, all_specs)
            for n, res in enumerate(found):
                rid = f"{RESULT_PREFIX}{n}"
                self.results[rid] = res
                lst.add_option(Option(Text(f"  {res.label}"), id=rid))
            if not found:
                lst.add_option(Option(Text(f"  {t('settings.no_results')}", "dim"), disabled=True))
            elif lst.highlighted is None:
                lst.highlighted = 0
            return
        group = None
        for spec in all_specs:
            if spec.group != group:
                group = spec.group
                title = GROUP_TITLES.get(group, group.upper())
                if title:  # the "top" place has no header
                    head = Text(f" {title}", style=f"bold {TOKENS['section-label']}")
                    lst.add_option(Option(head, id=f"{HEADER_PREFIX}{group}", disabled=True))
            lst.add_option(Option(self._label(spec), id=spec.id, disabled=spec.factory is None))
        if keep is not None:
            try:
                lst.highlighted = lst.get_option_index(keep)
            except Exception:
                # its page is gone (a bot or project was removed): the first one opens instead
                first = next((s.id for s in all_specs if s.factory), None)
                if first and keep not in self.specs:
                    self.run_worker(self.open_section(first), group="settings-open")

    def _label(self, spec: SectionSpec) -> Text:
        text = Text(f"{INDENT}{spec.title}")  # under its group's title, like the app sidebar
        if spec.phase and spec.factory is None:
            text.stylize(TOKENS["status-idle"])
            text.append(f"  {spec.phase}", style=TOKENS["status-idle"])
        badge = None
        if spec.badge is not None:
            try:
                badge = spec.badge(self.ctx)
            except Exception:
                log.exception("badge of %s failed", spec.id)
        if badge:
            text.append(f"  {badge}", style=f"bold {TOKENS['status-needs']}")
        return text

    def _target(self, option_id: str | None) -> tuple[str, str | None] | None:
        """(section id, entry title) an option stands for."""
        if not option_id or option_id.startswith(HEADER_PREFIX):
            return None
        res = self.results.get(option_id)
        if res is not None:
            return res.section.id, None if res.is_pane else res.entry.title
        return option_id, None

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        target = self._target(event.option.id)
        if target and target[0] != self.current:
            self.run_worker(self.open_section(target[0]), group="settings-open", exclusive=True)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        target = self._target(event.option.id)
        if target is None:
            return
        self.run_worker(self._enter(*target), group="settings-open", exclusive=True)

    async def _enter(self, sid: str, entry: str | None) -> None:
        """Enter on a list row: open it and move into it (a narrow window swaps to it)."""
        await self.open_section(sid, entry, reading=True)
        body = self._body(sid)
        if body is not None and not entry:
            first = next((w for w in body.query("*") if w.can_focus and w is not body), None)
            (first or body).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "st-search":
            event.stop()
            self.rebuild()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "st-search":
            return
        event.stop()
        lst = self.query_one("#st-list", OptionList)
        for i in range(lst.option_count):
            opt = lst.get_option_at_index(i)
            target = None if opt.disabled else self._target(opt.id)
            if target is not None:
                lst.highlighted = i
                self.run_worker(self._enter(*target), group="settings-open", exclusive=True)
                return

    # ------------------------------------------------------------------ the body

    def _body(self, sid: str) -> Widget | None:
        try:
            return self.query_one(f"#sec-{sid}")
        except Exception:
            return None

    async def open_section(
        self, sid: str, entry: str | None = None, *, reading: bool = False
    ) -> None:
        spec = self.specs.get(sid) or {s.id: s for s in all_sections(self.ctx)}.get(sid)
        if spec is None or spec.factory is None:
            return
        switcher = self.query_one("#st-body", ContentSwitcher)
        body = self._body(sid)
        if body is None:
            try:
                body = spec.factory(self.ctx)
            except Exception as e:
                log.exception("section %s failed", sid)
                self.notify(
                    t("settings.open_failed", section=spec.title, detail=error_text(e)),
                    severity="error",
                )
                return
            body.id = f"sec-{sid}"
            await switcher.mount(body)
        switcher.current = f"sec-{sid}"
        self.current = sid
        if reading and self.narrow:
            self.add_class("-reading")
        lst = self.query_one("#st-list", OptionList)
        if not self.searching:
            try:
                idx = lst.get_option_index(sid)
                if lst.highlighted != idx:
                    lst.highlighted = idx
            except Exception:
                pass
        if entry and hasattr(body, "focus_entry"):
            self.call_after_refresh(body.focus_entry, entry)

    # ------------------------------------------------------------------ keys

    def action_search(self) -> None:
        self.query_one("#st-search", Input).focus()

    def action_back(self) -> None:
        search = self.query_one("#st-search", Input)
        if search.value:
            search.value = ""
            self.query_one("#st-list", OptionList).focus()
            return
        if self.has_class("-reading"):  # a narrow window: back to the list
            self.remove_class("-reading")
            self.query_one("#st-list", OptionList).focus()
            return
        focused = self.focused
        if (
            focused is not None
            and focused is not self.query_one("#st-list")
            and focused is not search
        ):
            self.query_one("#st-list", OptionList).focus()
            return
        self.dismiss(None)


def open_settings(app: Any, section: str | None = None, entry: str | None = None) -> None:
    """Open the settings page (palette "Settings", or a section's own palette row)."""
    app.push_screen(SettingsScreen(app, section, entry))
