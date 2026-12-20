"""The settings page (docs/08-settings.html): a registry of sections, the context a section works
with, and rows every section shares.

A section is one module in pepo.tui.settings.sections with a register() that calls
register_section (or register_provider for one page per bot / per project). The page
(pepo.tui.settings.screen.SettingsScreen) lists them under orca's groups, in orca's order
(tmp/orca/src/renderer/src/components/settings/navigation/settings-navigation-foundations.ts:16-55).
A section with `phase` and no factory is a dim row for a feature still to come (P4, P5).
"""

from __future__ import annotations

import importlib
import logging
import pkgutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from textual.widget import Widget

from pepo.contracts.rpc import Settings

log = logging.getLogger("pepo.tui.settings")

# orca's order; "Projects" comes after the groups (SettingsSidebar.tsx ~L337)
GROUPS: tuple[tuple[str, str], ...] = (
    ("top", ""),  # above the groups, no header: the Onboarding checklist row
    ("ai", "AI CAPABILITIES"),
    ("setup", "SET UP"),
    ("workflows", "WORKFLOWS"),
    ("interface", "INTERFACE"),
    ("advanced", "ADVANCED"),
    ("bots", "BOTS"),
    ("projects", "PROJECTS"),
)
GROUP_ORDER = {g: i for i, (g, _) in enumerate(GROUPS)}


@dataclass(frozen=True)
class SearchEntry:
    """One setting a search can find (orca searchEntries: title, description, keywords)."""

    title: str
    description: str = ""
    keywords: tuple[str, ...] = ()


@dataclass(frozen=True)
class SectionSpec:
    id: str
    group: str  # a GROUPS id
    title: str
    description: str = ""
    order: int = 50  # within the group
    factory: Callable[[SettingsContext], Widget] | None = None
    phase: str | None = None  # "P4": a dim row, nothing opens
    search: tuple[SearchEntry, ...] = ()
    # a short pill after the title ("Update available"), or None
    badge: Callable[[SettingsContext], str | None] | None = None


@dataclass
class _Registry:
    sections: dict[str, SectionSpec] = field(default_factory=dict)
    providers: list[Callable[[SettingsContext], list[SectionSpec]]] = field(default_factory=list)
    loaded: bool = False


REGISTRY = _Registry()


def register_section(spec: SectionSpec) -> None:
    REGISTRY.sections[spec.id] = spec


def register_provider(provider: Callable[[SettingsContext], list[SectionSpec]]) -> None:
    """Sections that come and go (one per bot, one per project); called on every rebuild."""
    if provider not in REGISTRY.providers:
        REGISTRY.providers.append(provider)


def load_sections() -> None:
    """Import every pepo.tui.settings.sections.<name> and call its register() (once)."""
    if REGISTRY.loaded:
        return
    REGISTRY.loaded = True
    import pepo.tui.settings.sections as pkg

    for mod in sorted(pkgutil.iter_modules(pkg.__path__), key=lambda m: m.name):
        if mod.name.startswith("_"):
            continue
        try:
            m = importlib.import_module(f"pepo.tui.settings.sections.{mod.name}")
            reg = getattr(m, "register", None)
            if reg:
                reg()
        except Exception:
            log.exception("settings section %s failed to load", mod.name)


def all_sections(ctx: SettingsContext) -> list[SectionSpec]:
    load_sections()
    found = dict(REGISTRY.sections)
    for provider in REGISTRY.providers:
        try:
            for spec in provider(ctx):
                found[spec.id] = spec
        except Exception:
            log.exception("settings provider failed")
    return sorted(found.values(), key=lambda s: (GROUP_ORDER.get(s.group, 99), s.order, s.title))


class SettingsContext:
    """What a section gets: the app's client, the current settings, and one way to change them.

    update() sends only the given keys (settings.update) and returns the new settings; it raises
    what the daemon said, so a section can show it next to the row and put the old value back.
    Every listener added with on_settings() hears each new Settings, from here or elsewhere."""

    def __init__(self, host: Any) -> None:
        self.host = host
        self.settings: Settings = Settings()
        self.loaded = False
        self._listeners: list[Callable[[Settings], Any]] = []
        self.open_section: Callable[[str, str | None], Awaitable[None]] | None = None

    @property
    def client(self) -> Any:
        return self.host.client

    async def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        return await self.host.client.call(method, params or {})

    def on_settings(self, cb: Callable[[Settings], Any]) -> Callable[[], None]:
        self._listeners.append(cb)

        def off() -> None:
            if cb in self._listeners:
                self._listeners.remove(cb)

        return off

    def take(self, raw: dict[str, Any] | Settings) -> None:
        self.settings = raw if isinstance(raw, Settings) else Settings.model_validate(raw)
        self.loaded = True
        for cb in list(self._listeners):
            try:
                cb(self.settings)
            except Exception:
                log.exception("settings listener failed")

    async def load(self) -> Settings:
        self.take(await self.call("settings.get"))
        return self.settings

    async def update(self, changes: dict[str, Any], reset: list[str] | None = None) -> Settings:
        params: dict[str, Any] = dict(changes)
        if reset:
            params["reset"] = reset
        res = await self.call("settings.update", params)
        self.take(res)
        return self.settings


def error_text(error: BaseException) -> str:
    return getattr(error, "message", None) or str(error) or type(error).__name__
