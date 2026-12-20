"""TUI extension points for P2 lanes, so they add screens without editing app.py (integrator file).

A lane adds a module `pepo/tui/plugins/<name>.py` with `register()`; `load_plugins()` imports every
module in that package once and calls it. Inside `register()`:

    from pepo.tui import ext
    ext.register_view("bot-chat", lambda ctx: BotChatView(ctx))     # a center tab kind
    ext.register_sidebar_section(BotsSection)                     # rows in the sidebar
    ext.register_home(lambda ctx: BotHome(ctx))                   # right panel Home tab
    ext.register_chat_addon(lambda ctx, chat_id: WorkerDock(ctx, chat_id))  # under a chat view
    palette.register_source(...)                                  # see widgets/palette.py
    # v2.3 (P3):
    ext.register_panel_tab("connectors", "panel.connectors", lambda ctx: Connectors(ctx), order=10)
    ext.register_home_section(AutomationsSection)                 # a block in the Home panel

Views get a `ViewContext`: the shared client, live events (`ctx.on_event`), and ways to open other
things (`ctx.open(OpenView(...))`, `ctx.open_agent(id)`). A view is a tab inside PepoApp; tests
also host one alone (tests/tui/view_host.py), so a view talks to its host only through Host.

Tab kinds are models.TabKind: terminal (core), agent-session, bot-chat, group-room, item, diff.
"""

from __future__ import annotations

import importlib
import logging
import pkgutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from textual.widget import Widget

    from pepo.tui.widgets.sidebar import RowSpec

log = logging.getLogger("pepo.tui.ext")

EventCallback = Callable[[str, dict[str, Any]], Awaitable[None] | None]

# Host-made topic (not a daemon event): the daemon connection came back after a drop. Pushes sent
# while it was away are lost, so a view listening for it reloads what it shows.
RECONNECTED = "tui.reconnected"
# Host-made topic: the daemon connection is up and the app has loaded its state, on the first
# connect and after every reconnect. A view mounted before that (the Home panel opens while the app
# still starts the daemon) loads on it; ViewContext.connected says whether it already happened.
CONNECTED = "tui.connected"


@dataclass
class OpenView:
    """Open (or focus) a center tab. `group` is the tab group: a worktree id puts the tab next to
    that worktree's terminals; default is a group of its own, `<kind>:<target>`."""

    kind: str
    target: str
    title: str | None = None
    group: str | None = None

    @property
    def group_id(self) -> str:
        return self.group or f"{self.kind}:{self.target}"

    @property
    def tab_id(self) -> str:
        return f"v-{self.kind}-{self.target}"


class Host(Protocol):
    """What a view may ask of the app hosting it (PepoApp, or a test host)."""

    client: Any

    def now(self) -> int: ...

    def add_listener(self, topics: list[str], cb: EventCallback) -> Callable[[], None]: ...

    async def open_view(self, ov: OpenView) -> None: ...

    async def open_agent(self, agent_id: str) -> None: ...


@dataclass
class ViewContext:
    host: Host
    target: str = ""

    @property
    def client(self) -> Any:
        """call(method, params) -> dict, like pepo.client.AsyncClient. Shared, already connected."""
        return self.host.client

    def now(self) -> int:
        return self.host.now()

    @property
    def connected(self) -> bool:
        """True once the host's client can take calls (a host without the flag always can)."""
        return bool(getattr(self.host, "connected", True))

    def on_event(self, topics: list[str], cb: EventCallback) -> Callable[[], None]:
        """Listen to pushed events (topic names from contracts.rpc.TOPICS, or "*" for all).
        Returns an unsubscribe function; call it in the widget's on_unmount."""
        return self.host.add_listener(topics, cb)

    async def open(self, ov: OpenView) -> None:
        await self.host.open_view(ov)

    async def open_agent(self, agent_id: str) -> None:
        await self.host.open_agent(agent_id)


ViewFactory = Callable[[ViewContext], "Widget"]
ChatAddonFactory = Callable[[ViewContext, str], "Widget | None"]


class SidebarSection(Protocol):
    """A block of sidebar rows (lane F: BOTS). One instance per app. Rows use RowSpec with a
    `kind` listed in `kinds` (e.g. "bot", "bot-chat", "worker") and keys unique to the section."""

    key: str
    order: int  # sections render in this order above PROJECTS
    kinds: set[str]

    async def load(self, client: Any) -> None: ...

    def apply_event(self, topic: str, data: dict[str, Any]) -> bool:
        """Fold one event in; True when rows changed."""
        ...

    def rows(self, now_ms: int) -> list[RowSpec]: ...

    def on_select(self, kind: str, ref: str) -> OpenView | None: ...

    # Optional methods (the app looks for them with getattr):
    #   toggle(kind, ref) -> None        a row with RowSpec.fold set was folded or unfolded
    #   add_items(app) -> list[AddItem]  entries for the menu of the "+" on the BOTS header


@dataclass
class HomeRow:
    """One row of a Home section. `id` must be unique within the section; payload goes back to
    the section's on_select. disabled rows are text only (hints, "Show N more")."""

    id: str
    prompt: Any  # rich Text
    payload: Any = None
    disabled: bool = False


class HomeSection(Protocol):
    """v2.3: a block of the right panel Home under the item groups, in `order` (orca's Home order:
    ... -> Automations (10) -> Suggestions (20)). One instance per BotHome. It gets the shared
    client in load(), folds pushed events of `topics` in apply_event (True = re-render), and
    draws rows. The BotHome draws the label line (t(title_key) upper case, count())."""

    key: str
    order: int
    title_key: str
    topics: list[str]

    async def load(self, client: Any) -> None: ...

    def apply_event(self, topic: str, data: dict[str, Any]) -> bool: ...

    def count(self) -> int: ...

    def rows(self, now_ms: int, width: int) -> list[HomeRow]: ...

    async def on_select(self, ctx: ViewContext, row: HomeRow) -> None: ...

    async def on_key(self, ctx: ViewContext, row: HomeRow, key: str) -> bool:
        """Keys on a highlighted row of this section (e.g. "r" run now, "d" dismiss).
        True when handled."""
        ...


@dataclass
class PanelTab:
    tab_id: str
    title_key: str
    factory: ViewFactory
    order: int = 50  # Home is 0; P4 placeholders follow every registered tab


@dataclass
class Registry:
    views: dict[str, ViewFactory] = field(default_factory=dict)
    sections: list[Callable[[], SidebarSection]] = field(default_factory=list)
    home: ViewFactory | None = None
    chat_addons: list[ChatAddonFactory] = field(default_factory=list)
    panel_tabs: list[PanelTab] = field(default_factory=list)  # v2.3
    home_sections: list[Callable[[], HomeSection]] = field(default_factory=list)  # v2.3
    loaded: bool = False


REGISTRY = Registry()


def register_view(kind: str, factory: ViewFactory) -> None:
    REGISTRY.views[kind] = factory


def register_sidebar_section(factory: Callable[[], SidebarSection]) -> None:
    if factory not in REGISTRY.sections:
        REGISTRY.sections.append(factory)


def register_home(factory: ViewFactory) -> None:
    REGISTRY.home = factory


def register_chat_addon(factory: ChatAddonFactory) -> None:
    if factory not in REGISTRY.chat_addons:
        REGISTRY.chat_addons.append(factory)


def register_panel_tab(tab_id: str, title_key: str, factory: ViewFactory, order: int = 50) -> None:
    """v2.3: a right panel tab (Connectors, People ...). The app mounts factory(ViewContext) in it."""
    REGISTRY.panel_tabs = [p for p in REGISTRY.panel_tabs if p.tab_id != tab_id]
    REGISTRY.panel_tabs.append(PanelTab(tab_id, title_key, factory, order))
    REGISTRY.panel_tabs.sort(key=lambda p: (p.order, p.tab_id))


def register_home_section(factory: Callable[[], HomeSection]) -> None:
    """v2.3: a section in the Home panel (see HomeSection)."""
    if factory not in REGISTRY.home_sections:
        REGISTRY.home_sections.append(factory)


def view_factory(kind: str) -> ViewFactory | None:
    load_plugins()
    return REGISTRY.views.get(kind)


def load_plugins() -> Registry:
    """Import every pepo.tui.plugins.<name> and call its register() (once per process).
    A broken plugin is logged and skipped so one lane cannot take the whole TUI down."""
    if REGISTRY.loaded:
        return REGISTRY
    REGISTRY.loaded = True
    try:
        import pepo.tui.plugins as pkg
    except ImportError:
        return REGISTRY
    for mod in sorted(pkgutil.iter_modules(pkg.__path__), key=lambda m: m.name):
        if mod.name.startswith("_"):
            continue
        try:
            m = importlib.import_module(f"pepo.tui.plugins.{mod.name}")
            reg = getattr(m, "register", None)
            if reg:
                reg()
        except Exception:
            log.exception("tui plugin %s failed to load", mod.name)
    return REGISTRY


def reset_for_tests() -> None:
    global REGISTRY
    REGISTRY.views.clear()
    REGISTRY.sections.clear()
    REGISTRY.home = None
    REGISTRY.chat_addons.clear()
    REGISTRY.panel_tabs.clear()
    REGISTRY.home_sections.clear()
    REGISTRY.loaded = False
