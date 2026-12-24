"""The pepo TUI. `run()` is what bare `pepo` calls.

One Textual app, inside a tmux pane or not: sidebar | tabs (pyte terminal widgets) | panel.
(Contracts v2.0 removed the tmux layout mode that split a tmux window into panes.)

The app talks to the daemon only through pepo.client (or anything with the same call / subscribe /
connect surface, e.g. tui/fake_client.FakeClient) and pepo.contracts.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import Static

from pepo.contracts.ids import now_ms
from pepo.contracts.models import LayoutState, LayoutValue
from pepo.contracts.paths import PepoPaths
from pepo.contracts.rpc import TOPICS as ALL_TOPICS
from pepo.contracts.rpc import ErrorCode, RpcError, dump
from pepo.tui import agent_choices, glyphs, shell
from pepo.tui.ext import CONNECTED, RECONNECTED, OpenView, ViewContext, load_plugins
from pepo.tui.i18n import t
from pepo.tui.keybindings import Keymap, Watcher, keybindings_path
from pepo.tui.keymap import ACTIONS, BY_ID, PREFIX, canonical, show_key
from pepo.tui.layout_store import LayoutConflict, aupdate_layout
from pepo.tui.project_names import setup_policy
from pepo.tui.project_names import shown as project_title
from pepo.tui.screens.help import HelpScreen
from pepo.tui.screens.new_project import NewProjectScreen
from pepo.tui.screens.new_workspace import NewWorkspace, NewWorkspaceScreen
from pepo.tui.state import (
    LAYOUT,
    SIDEBAR,
    STATUS,
    TABS,
    TOPICS,
    TuiState,
    add_view_tab,
    select_tab,
)
from pepo.tui.theme import THEMES
from pepo.tui.widgets.add_menu import AddItem, AddMenu
from pepo.tui.widgets.palette import PaletteItem, PaletteScreen, collect
from pepo.tui.widgets.panel import Panel
from pepo.tui.widgets.sidebar import BOARD, Sidebar
from pepo.tui.widgets.statusbar import StatusBar, TitleBar
from pepo.tui.widgets.tabs import TabArea, TabStrip
from pepo.tui.widgets.terminal import PREFIX_KEY, AttachFactory, TerminalView, TerminalWidget
from pepo.tui.widgets.worker_strip import WorkerStrip

log = logging.getLogger("pepo.tui")

# docs/05 narrow windows
PANEL_MIN = 140
SIDEBAR_NARROW_BELOW = 100
SIDEBAR_HIDE_BELOW = 80
RETRY_S = 3.0


def ensure_daemon_running() -> str | None:
    """Start the daemon if lane A's launcher is there. Returns an error text or None."""
    try:
        launcher = importlib.import_module("pepo.daemon.launcher")
    except ImportError:
        return None
    try:
        launcher.ensure_daemon()
    except Exception as e:  # the app still opens and shows the daemon as offline
        return str(e) or type(e).__name__
    return None


class MainRow(Horizontal):
    """sidebar | tabs | panel. Its width drives the inline breakpoints (docs/05 narrow)."""

    def on_resize(self, event: events.Resize) -> None:
        reflow = getattr(self.app, "_reflow_inline", None)
        if reflow is not None:
            reflow(event.size.width)


class MainScreen(Screen):
    """The app's own screen. When a dialog over it closes, focus is back where it was without
    a focus event, so the key hints are read again here: with a terminal focused they must
    say the prefix keys, because every other key goes to the terminal."""

    def on_screen_resume(self) -> None:
        refresh = getattr(self.app, "_refresh_status", None)
        if refresh is not None:
            refresh()


class PepoApp(App, inherit_bindings=False):
    CSS_PATH = str(Path(__file__).parent / "theme.tcss")

    def get_default_screen(self) -> Screen:
        return MainScreen(id="_default")

    ENABLE_COMMAND_PALETTE = False  # S3: Ctrl+P must reach the child
    TITLE = "pepo"
    CSS = """
    #main { height: 1fr; }
    #main > Sidebar.narrow { width: 28; }
    #main > Sidebar.-hidden, #main > Panel.-hidden { display: none; }
    #offline { height: auto; color: $status-failed; background: $pane-bar; padding: 0 1;
        display: none; }
    #offline.-shown { display: block; }
    """
    # Only the keys that cannot be changed. Every other key comes from tui/keymap.py and
    # PEPO_HOME/keybindings.json (apply_keymap): ctrl+k palette, ctrl+n new workspace, ctrl+b
    # sidebar, ctrl+l panel, ? help, ctrl+q quit by default.
    BINDINGS = [
        Binding(PREFIX_KEY, "prefix", show=False, priority=True),
        Binding("tab", "app.focus_next", show=False),
        Binding("shift+tab", "app.focus_previous", show=False),
    ]

    def __init__(
        self,
        *,
        client: Any = None,
        layout_key: str = "main",
        now: Callable[[], int] | None = None,
        attach: AttachFactory | None = None,
        start_daemon: bool = True,
        pepo_argv: list[str] | None = None,
    ) -> None:
        super().__init__()
        glyphs.install_ascii_filter(self)  # ASCII mode (tui/glyphs.py) covers every widget
        self.client = client
        self.now = now or now_ms
        self.attach = attach
        self.start_daemon = start_daemon
        self.pepo_argv = pepo_argv or [sys.executable, "-m", "pepo.cli.main"]
        self.state = TuiState(layout_key=layout_key)
        self.connected = False
        self._was_connected = False  # a later connect is a reconnect (views reload)
        self.prefix_pending = False
        # the keys in force: defaults with PEPO_HOME/keybindings.json laid over them (keymap.py)
        self.keys_path = keybindings_path(PepoPaths.from_env().home)
        self.keymap = Keymap.read(self.keys_path)
        self.keys_watch = Watcher(self.keys_path)
        self.shortcut_policy = "terminal-first"  # settings terminal_shortcut_policy (docs/08 s2)
        self._keymap_listeners: list[Callable[[Keymap], Any]] = []
        self.overlay = {"sidebar": False, "panel": False}
        self._layout_lock = asyncio.Lock()
        self.loaded = asyncio.Event()
        self._listeners: list[tuple[frozenset[str], Any]] = []
        # Counts the user's keys and mouse presses: a focus change with no input since an event
        # began was not the user's doing (see _keep_center_focus).
        self._input_seq = 0
        self._good_focus: Widget | None = None  # last focus that was not in a hidden tab
        # before the stylesheet is parsed: theme.tcss uses $pane-main and friends
        for th in THEMES:
            self.register_theme(th)
        self.theme = THEMES[0].name
        shell.attach(self)  # v2.9: theme, glyph and onboarding follow the settings

    def copy_to_clipboard(self, text: str) -> None:
        """OSC 52 (Textual) plus the platform tool, so copying works in a tmux pane whatever
        tmux's set-clipboard is (tui/clipboard.py)."""
        super().copy_to_clipboard(text)
        from pepo.tui.clipboard import copy_local

        copy_local(text)

    def get_driver_class(self) -> Any:
        # tmux pane keys: modifyOtherKeys request/reset and both extended formats (tui/driver.py)
        from textual.drivers.linux_driver import LinuxDriver

        from pepo.tui.driver import PepoDriver

        cls = super().get_driver_class()
        return PepoDriver if cls is LinuxDriver else cls

    def on_app_focus(self, event: events.AppFocus) -> None:
        self.shell.focus_changed(True)  # v2.9: "Suppress while focused" (pepo.notify.policy)

    def on_app_blur(self, event: events.AppBlur) -> None:
        self.shell.focus_changed(False)

    # ------------------------------------------------------------------ compose

    def compose(self) -> ComposeResult:
        yield TitleBar(id="title")
        yield Static("", id="offline")
        with MainRow(id="main"):
            yield Sidebar(id="sidebar")
            yield TabArea(attach=self.attach, id="tabs")
            yield Panel(id="panel")
        yield StatusBar(id="status")

    def on_mount(self) -> None:
        shell.start(self)
        reg = load_plugins()
        self.state.sections = [make() for make in reg.sections]
        if reg.home is not None:
            self.call_after_refresh(self._mount_home, reg.home)
        for tab in reg.panel_tabs:  # v2.3: plugin panel tabs (ext.register_panel_tab)
            self.call_after_refresh(self._mount_panel_tab, tab.tab_id, tab.factory)
        # draw the empty skeleton (section labels, status) before the daemon answers
        self.run_worker(self.apply_changes({SIDEBAR, STATUS}), group="skeleton")
        # the method, not a coroutine: a worker that never starts leaves nothing un-awaited
        self.run_worker(self._connect, exclusive=True, group="connect")
        self.set_interval(30, self._tick)
        self.apply_keymap()
        self.set_interval(1.0, self._watch_keys)
        if self.start_daemon:  # the real app, not the demo or a test's
            self.run_worker(self._tell_new_version, group="updates")
            self.set_interval(6 * 3600, self._tell_new_version)

    async def on_unmount(self) -> None:
        """Quitting: close the daemon connection ourselves. Left open, asyncio's teardown cancels
        its read loop, which reports a drop to a stopped app (`_connect` never awaited)."""
        await self.shell.stop()  # the focus key back to False while the daemon is still there
        client, self.connected = self.client, False
        if client is not None:
            try:
                await client.close()
            except Exception:
                log.debug("closing the daemon connection failed", exc_info=True)

    # ------------------------------------------------------------------ daemon connection

    async def _connect(self) -> None:
        if self.client is None:
            from pepo.client import AsyncClient

            if self.start_daemon:
                err = await asyncio.to_thread(ensure_daemon_running)
                if err:
                    log.warning("daemon start failed: %s", err)
            self.client = AsyncClient(client="tui")
        while True:
            try:
                await self.client.connect(self._on_event, on_close=self._on_drop)
                await self.client.subscribe(sorted(set(TOPICS) | set(ALL_TOPICS)))
                break
            except (ConnectionError, OSError):
                self._set_offline(True)
                await asyncio.sleep(RETRY_S)
        self.connected = True
        self._set_offline(False)
        self._tell_version_skew()
        await self.load_all()
        await self._dispatch(CONNECTED, {})
        if self._was_connected:
            await self._dispatch(RECONNECTED, {})
        self._was_connected = True

    def _tell_version_skew(self) -> None:
        """Once per run: the daemon is another pepo version than this app (after an upgrade)."""
        from pepo.tui.version_skew import notice

        text = notice(getattr(self.client, "hello", None))
        if text and not getattr(self, "_skew_told", False):
            self._skew_told = True
            self.notify(text, severity="warning", timeout=15)

    async def _tell_new_version(self) -> None:
        """Once per run: a newer release exists (pepo.updates asks GitHub at most once a day)."""
        from pepo import __version__, updates
        from pepo.contracts.paths import PepoPaths
        from pepo.tui.i18n import t

        paths = PepoPaths.from_env()
        if getattr(self, "_update_told", False) or not updates.checks_enabled(paths):
            return
        if updates.detect().method == "source":
            return
        latest = await asyncio.to_thread(updates.cached_latest, paths)
        if latest and updates.newer(latest, __version__):
            self._update_told = True
            self.notify(t("pkg.new_version", latest=latest, own=__version__), timeout=15)

    async def _mount_home(self, factory: Any) -> None:
        panel = self._q(Panel)
        if panel is None:
            return
        try:
            await panel.set_home(factory(ViewContext(self)))
        except Exception:
            log.exception("home panel plugin failed")

    async def _mount_panel_tab(self, tab_id: str, factory: Any) -> None:
        panel = self._q(Panel)
        if panel is None:
            return
        try:
            await panel.set_tab(tab_id, factory(ViewContext(self)))
        except Exception:
            log.exception("panel tab plugin %s failed", tab_id)

    # ------------------------------------------------------------------ ext.Host

    def add_listener(self, topics: list[str], cb: Any) -> Callable[[], None]:
        entry = (frozenset(topics), cb)
        self._listeners.append(entry)

        def off() -> None:
            if entry in self._listeners:
                self._listeners.remove(entry)

        return off

    async def _dispatch(self, topic: str, data: dict[str, Any]) -> None:
        for topics, cb in list(self._listeners):
            if topic in topics or "*" in topics:
                try:
                    r = cb(topic, data)
                    if asyncio.iscoroutine(r):
                        await r
                except Exception:
                    log.exception("event listener failed (%s)", topic)

    async def show_bots_board(self) -> None:
        """The Bots home over the current tabs (palette entry, "Bots home" in the sidebar)."""
        area = self._q(TabArea)
        if area is not None:
            await area.show_board()
            await self.apply_changes({SIDEBAR})  # its row is the marked one now

    def _shown(self) -> str | None:
        """What the center shows, for the sidebar's mark: a layout group id, or BOARD."""
        group = self.state.layout_value.active_group
        area = self._q(TabArea)
        if area is not None and (area.board_open or (group is None and area.showing_board)):
            return BOARD
        return group

    def _dismiss_board(self) -> None:
        area = self._q(TabArea)
        if area is not None:
            area.dismiss_board()

    async def open_view(self, ov: OpenView) -> None:
        self._dismiss_board()
        await self.save_layout(lambda v: add_view_tab(v, ov))
        await self.apply_changes({SIDEBAR, LAYOUT})
        self._focus_center()

    def _on_drop(self) -> None:
        """The daemon connection dropped: show the banner and retry every RETRY_S. Not while the
        app is quitting: nothing would run the retry."""
        self.connected = False
        if self._exit or not self.is_running:
            return
        self._set_offline(True)
        self.run_worker(self._connect, exclusive=True, group="connect")

    def _set_offline(self, offline: bool) -> None:
        self.state.daemon = "offline" if offline else "connected"
        try:
            banner = self.query_one("#offline", Static)
        except Exception:
            return
        banner.update(f"{t('daemon.not_running')} {t('daemon.offline_detail')}")
        banner.set_class(offline, "-shown")
        self._refresh_status()

    async def _call(self, method: str, params: dict[str, Any] | None = None, default: Any = None):
        """A call that tolerates methods the daemon does not have yet (other lanes)."""
        try:
            return await self.client.call(method, params or {})
        except RpcError as e:
            if e.code == ErrorCode.METHOD_NOT_FOUND:
                return default
            raise

    async def load_all(self) -> None:
        st = self.state
        projects, worktrees, agents, terminals, needs, layout = await asyncio.gather(
            self._call("project.list", {}, {"projects": []}),
            self._call("worktree.list", {}, {"worktrees": []}),
            self._call("agent.list", {}, {"agents": []}),
            self._call("terminal.list", {}, {"terminals": []}),
            self._call("needs_you.list", {}, {"entries": []}),
            self._call("layout.get", {"key": st.layout_key}, None),
        )
        mine = await self._call("settings.get", {}, None)  # "Shortcuts in terminal"
        if isinstance(mine, dict):
            self.shortcut_policy = mine.get("terminal_shortcut_policy", "terminal-first")
        st.load(
            projects=projects["projects"],
            worktrees=worktrees["worktrees"],
            agents=agents["agents"],
            terminals=terminals["terminals"],
            needs_you=needs["entries"],
            layout=layout,
        )
        for sec in st.sections:
            try:
                await sec.load(self.client)
            except Exception:
                log.exception("sidebar section %s failed to load", getattr(sec, "key", sec))
        v = st.sync_tabs()
        if v.active_group is None and st.worktrees:
            first = next((w for p in st.sorted_projects() for w in st.worktrees_of(p.id)), None)
            if first is not None:
                v.active_group = v.selected_worktree = first.id
        await self.apply_changes({SIDEBAR, TABS, STATUS, LAYOUT})
        self.loaded.set()

    def _quitting(self) -> bool:
        return bool(self._exit) or not self.is_running

    async def _on_event(self, topic: str, seq: int, data: dict[str, Any]) -> None:
        if self._quitting():
            # events still arrive while the app tears its widgets down (hands-on check: Ctrl+Q
            # printed NoMatches '#tab-strip' from show_group): nothing to draw any more
            return
        if topic == "settings.changed" and isinstance(data.get("settings"), dict):
            self.shortcut_policy = data["settings"].get(
                "terminal_shortcut_policy", "terminal-first"
            )
        changed = self.state.apply_event(topic, seq, data)
        for sec in self.state.sections:
            try:
                if sec.apply_event(topic, data):
                    changed = changed | {SIDEBAR}
            except Exception:
                log.exception("sidebar section %s failed on %s", getattr(sec, "key", sec), topic)
        if changed:
            await self.apply_changes(changed, from_event=topic)
        await self._dispatch(topic, data)

    # ------------------------------------------------------------------ refresh

    async def apply_changes(self, changed: set[str], from_event: str | None = None) -> None:
        st = self.state
        keep = self._center_focus_token() if from_event is not None else None
        if TABS in changed and from_event != "layout.changed":
            before = dump(st.layout_value)
            v = st.sync_tabs()
            if dump(v) != before and from_event is not None:
                await self.save_layout(lambda val: st.sync_tabs(val))
        if TABS in changed or LAYOUT in changed:
            await self._show_tabs()
        # after the tabs: the sidebar marks what the center shows
        if SIDEBAR in changed or LAYOUT in changed:
            sb = self._q(Sidebar)
            if sb is not None:
                await sb.sync(st, self.now(), self._shown())
        if STATUS in changed:
            self._refresh_status()
        self._refresh_title()
        if keep is not None:
            self._keep_center_focus(keep)

    def _q(self, cls: type[Widget]) -> Any:
        try:
            return self.query_one(cls)
        except Exception:
            return None

    async def _show_tabs(self) -> None:
        st = self.state
        g = st.group()
        area = self._q(TabArea)
        if area is not None:
            live = {tb.id for grp in st.layout_value.groups for tb in grp.tabs}
            await area.drop_missing(live)
            await area.show_group(g)

    def _refresh_status(self) -> None:
        bar = self._q(StatusBar)
        if bar is None:
            return
        bar.set(
            hints=self._hints(),
            daemon=self.state.daemon,
            needs=self.state.needs_you_count,
            working=self.state.working_count,
        )

    def _refresh_title(self) -> None:
        bar = self._q(TitleBar)
        if bar is None:
            return
        st = self.state
        crumbs: list[str] = []
        wt = st.worktrees.get(st.layout_value.active_group or "")
        if wt is not None:
            p = st.projects.get(wt.project_id)
            crumbs = [project_title(p), wt.name] if p else [wt.name]
        bar.set(crumbs, st.needs_you_count, self.now())

    def _hints(self) -> list[tuple[str, str]]:
        km = self.keymap

        def hint(action_id: str, word: str) -> tuple[str, str] | None:
            label = km.label(action_id)
            return (label, t(word)) if label else None

        if isinstance(self.focused, TerminalWidget):
            rows = [
                (km.label("prefix.key"), t("keys.prefix")),
                hint("prefix.attach", "keys.attach"),
                hint("prefix.tab_next", "keys.tabs"),
                hint("prefix.palette", "keys.search"),
                hint("prefix.quit", "keys.quit"),
            ]
            return [r for r in rows if r]
        for w in self.focused.ancestors_with_self if self.focused is not None else []:
            hints = getattr(w, "status_hints", None)  # a view that has its own (Bots home)
            if callable(hints):
                return hints()
        rows = [
            hint("palette.open", "keys.search"),
            hint("workspace.new", "keys.new_workspace"),
            hint("item.open", "keys.open"),
            hint("panel.toggle", "keys.panel"),
            hint("help.open", "keys.help"),
        ]
        return [r for r in rows if r]

    async def _tick(self) -> None:
        from pepo.tui.state import RELATIVE_TIMES

        sb = self._q(Sidebar)
        if sb is not None:
            await sb.sync(self.state, self.now())
        self._refresh_title()
        for screen in self.screen_stack:
            for w in screen.query(f".{RELATIVE_TIMES}"):
                w.refresh_times()  # type: ignore[attr-defined]

    # ------------------------------------------------------------------ focus guards
    #
    # Hands-on check: focus left a Claude terminal by itself and typing went nowhere. Two ways it
    # can happen, both from things the user did not do:
    # - a view in a hidden tab focuses one of its widgets (a chat view focuses its permission
    #   card when a request comes in). Textual lets a widget under a `display: none` parent take
    #   focus, so keys go to a widget nobody sees.
    # - an event-driven refresh hides or replaces the focused widget for a moment (a tab view
    #   dropped and mounted again, the switcher showing another child): Textual then moves focus
    #   to the previous focusable widget, which is the sidebar list.
    # Focus the user moved (keys, clicks, a modal) is never taken back.

    async def on_event(self, event: events.Event) -> None:
        if isinstance(event, (events.Key, events.MouseDown, events.MouseUp)):
            self._input_seq += 1
        await super().on_event(event)

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        self._refresh_status()
        w = event.widget
        try:
            screen = w.screen
            area = screen.query_one(TabArea)
        except Exception:
            return  # a modal's widget, or one already gone
        if screen.focused is not w:
            return  # focus moved on since this message was sent
        if area.in_hidden_view(w):
            # back to where the focus was (the shown tab, the sidebar, the panel)
            prev = self._good_focus
            if prev is not None and prev.is_attached and not area.in_hidden_view(prev):
                prev.focus()
            else:
                area.focus_active()
            return
        self._good_focus = w

    def _center_focus_token(self) -> tuple[int, Any] | None:
        """(input count, screen) when the focus is inside the shown tab, else None."""
        area = self._q(TabArea)
        if area is None or not area.in_active_view(self.focused):
            return None
        return self._input_seq, self.screen

    def _keep_center_focus(self, token: tuple[int, Any]) -> None:
        """After an event-driven refresh: if the focus was in the shown tab before and is not now,
        and the user has not pressed a key, clicked or opened a modal since, focus the shown tab
        again. Checked now, after the next refresh and a little later, because Textual moves the
        focus off a hidden widget only when its Hide message is handled."""
        seq, screen = token

        def check() -> None:
            if self._input_seq != seq or self.screen is not screen or not self.is_running:
                return
            area = self._q(TabArea)
            if area is None or area.active_view() is None or area.in_active_view(self.focused):
                return
            area.focus_active()

        check()
        self.call_after_refresh(check)
        self.set_timer(0.2, check)

    # ------------------------------------------------------------------ layout persistence

    async def save_layout(self, mutate: Callable[[LayoutValue], LayoutValue | None]) -> None:
        """layout.set with if_rev; on conflict reload and apply again. Without a daemon (or a
        daemon without layout.*), keep it in memory."""
        st = self.state
        async with self._layout_lock:
            if self.connected:
                try:
                    st.layout = await aupdate_layout(
                        self.client, st.layout_key, mutate, current=st.layout
                    )
                    return
                except LayoutConflict:
                    log.warning("layout conflict persisted after retries")
                except RpcError as e:
                    if e.code != ErrorCode.METHOD_NOT_FOUND:
                        log.warning("layout.set failed: %s", e.message)
            v = st.layout_value.model_copy(deep=True)
            v = mutate(v) or v
            if st.layout is None:
                st.layout = LayoutState(key=st.layout_key, value=v, updated_at=self.now())
            else:
                st.layout.value = v

    # ------------------------------------------------------------------ opening things

    async def open_worktree(self, wt_id: str) -> None:
        self._dismiss_board()

        def mutate(v: LayoutValue) -> LayoutValue:
            v.active_group = v.selected_worktree = wt_id
            return self.state.sync_tabs(v)

        await self.save_layout(mutate)
        await self.apply_changes({SIDEBAR, LAYOUT})

    async def open_terminal(self, terminal_id: str, focus: bool = True) -> None:
        self._dismiss_board()
        term = self.state.terminals.get(terminal_id)
        if term is None or term.worktree_id is None:
            return
        wt_id = term.worktree_id

        def mutate(v: LayoutValue) -> LayoutValue:
            v.active_group = v.selected_worktree = wt_id
            self.state.sync_tabs(v)
            g = next((g for g in v.groups if g.id == wt_id), None)
            if g is not None:
                tab = next((tb for tb in g.tabs if tb.target == terminal_id), None)
                if tab is not None:
                    g.active = tab.id
            return v

        await self.save_layout(mutate)
        await self.apply_changes({SIDEBAR, LAYOUT})
        if focus:
            self._focus_center()

    async def open_agent(self, agent_id: str) -> None:
        a = self.state.agents.get(agent_id)
        if a is None:
            return
        if a.chat_session_id and not a.terminal_id:  # chat-mode agent (lane E)
            title = f"{a.agent} chat"
            await self.open_view(
                OpenView("agent-session", a.chat_session_id, title=title, group=a.worktree_id)
            )
        elif a.terminal_id:
            await self.open_terminal(a.terminal_id)
        elif a.worktree_id:
            await self.open_worktree(a.worktree_id)

    async def open_project(self, project_id: str) -> None:
        wts = self.state.worktrees_of(project_id)
        if wts:
            await self.open_worktree(wts[0].id)
        else:
            self.action_new_workspace(project_id)

    def _focus_center(self) -> None:
        area = self._q(TabArea)
        if area is not None:
            area.focus_active()

    async def on_sidebar_selected(self, event: Sidebar.Selected) -> None:
        if event.kind == "worktree":
            await self.open_worktree(event.ref)
        elif event.kind == "agent":
            await self.open_agent(event.ref)
        elif event.kind == "nav-search":
            self.action_palette()
        elif event.kind == "nav-home":
            await self.show_bots_board()
        elif event.kind == "project-new":
            self.action_add_project()
        else:  # rows from ext sidebar sections (P2)
            for sec in self.state.sections:
                if event.kind in sec.kinds:
                    ov = sec.on_select(event.kind, event.ref)
                    if ov is not None:
                        await self.open_view(ov)
                    else:
                        await self.apply_changes({SIDEBAR})
                    break

    async def on_sidebar_folded(self, event: Sidebar.Folded) -> None:
        for sec in self.state.sections:
            toggle = getattr(sec, "toggle", None)
            if event.kind in sec.kinds and toggle is not None:
                toggle(event.kind, event.ref)
        await self.apply_changes({SIDEBAR})

    def on_sidebar_add(self, event: Sidebar.Add) -> None:
        if event.kind == "project":
            self.action_new_workspace(event.ref)
            return
        if event.kind == "section":  # PROJECTS
            items = [
                AddItem(
                    "workspace",
                    t("modal.new_workspace"),
                    "ctrl+n",
                    lambda a: a.action_new_workspace(),
                    enabled=bool(self.state.projects),
                    shown="^N",
                ),
                AddItem("project", t("modal.add_project"), "p", lambda a: a.action_add_project()),
            ]
        else:
            items = []
            for sec in sorted(self.state.sections, key=lambda s: s.order):
                items += getattr(sec, "add_items", lambda app: [])(self)

        def picked(item: AddItem | None) -> None:
            if item is not None:
                r = item.run(self)
                if asyncio.iscoroutine(r):
                    self.run_worker(r)

        if items:
            self.push_screen(AddMenu(items, event.x, event.y), picked)

    async def on_tab_strip_selected(self, event: TabStrip.Selected) -> None:
        if event.strip.id != "tab-strip":
            return
        await self.select_tab(event.tab_id)

    async def select_tab(self, which: str) -> None:
        self._dismiss_board()
        await self.save_layout(lambda v: (select_tab(v, which), v)[1])
        await self.apply_changes({LAYOUT})
        self._focus_center()

    # ------------------------------------------------------------------ actions

    def action_palette(self) -> None:
        def done(item: PaletteItem | None) -> None:
            if item is not None:
                r = item.run(self)
                if asyncio.iscoroutine(r):
                    self.run_worker(r)

        self.push_screen(PaletteScreen(collect(self)), done)

    def action_new_workspace(self, project_id: str | None = None) -> None:
        st = self.state
        if project_id is None:
            wt = st.worktrees.get(st.layout_value.active_group or "")
            project_id = wt.project_id if wt else None

        def done(wt_id: str | None) -> None:
            if wt_id:
                self.run_worker(self.open_worktree(wt_id))

        self.push_screen(
            NewWorkspaceScreen(
                st.sorted_projects(),
                self.create_workspace,
                project_id,
                lambda: agent_choices.load(self.client),
            ),
            done,
        )

    def action_add_project(self) -> None:
        async def submit(path: str) -> str:
            project = await self.client.call("project.add", {"path": path})
            self.state.apply_event("project.changed", 0, {"project": project})
            res = await self._call("worktree.list", {}, {"worktrees": []})
            for wt in res["worktrees"]:
                if wt["project_id"] == project["id"]:
                    self.state.apply_event("worktree.changed", 0, {"worktree": wt})
            return project["id"]

        async def done(project_id: str | None) -> None:
            if project_id:
                await self.apply_changes({SIDEBAR})
                await self.open_project(project_id)

        paths = [p.path for p in self.state.sorted_projects()]
        self.push_screen(NewProjectScreen(submit, paths), done)

    async def create_workspace(self, req: NewWorkspace) -> str:
        params: dict[str, Any] = {"project_id": req.project_id, "name": req.name}
        for k in ("branch", "base", "comment"):
            if getattr(req, k):
                params[k] = getattr(req, k)
        project = self.state.projects.get(req.project_id)
        run_setup = req.run_setup  # the person's answer when the project asks ("When to run")
        if run_setup is None and project is not None and setup_policy(project) == "skip-by-default":
            run_setup = False
        if run_setup is not None:  # else the daemon follows the project (docs/08 s4)
            params["run_setup"] = run_setup
        wt = await self.client.call("worktree.create", params)
        self.state.apply_event("worktree.changed", 0, {"worktree": wt})
        if req.agent:
            launch = {"worktree_id": wt["id"], "agent": req.agent}
            # Settings > Agents "Open agents as" Chat: an agent that can chat opens as a chat
            if (await agent_choices.load(self.client)).chat_ok(req.agent):
                launch["mode"] = "chat"
            ag = await self.client.call("agent.launch", launch)
            self.state.apply_event("agent.status", 0, {"agent": ag})
            if launch.get("mode") == "chat" and ag.get("chat_session_id"):
                self.run_worker(self.open_agent(ag["id"]))
            if ag.get("terminal_id") and ag["terminal_id"] not in self.state.terminals:
                res = await self._call(
                    "terminal.list", {"worktree_id": wt["id"]}, {"terminals": []}
                )
                for term in res["terminals"]:
                    self.state.apply_event("terminal.changed", 0, {"terminal": term})
        else:
            # Blank Terminal ("none (shell only)"): a plain terminal in the new worktree. No argv,
            # so Settings > Terminal's shell and arguments apply (pty/rpc.py default_shell_argv).
            # The caller opens the worktree, and its tab list then shows this terminal.
            try:
                term = await self.client.call("terminal.create", {"worktree_id": wt["id"]})
                self.state.apply_event("terminal.changed", 0, {"terminal": term})
            except Exception as e:  # the workspace exists either way
                self.notify(str(e), severity="error")
        return wt["id"]

    def action_help(self) -> None:
        self.push_screen(HelpScreen())

    def action_toggle_sidebar(self) -> None:
        self._toggle("sidebar")

    def action_toggle_panel(self) -> None:
        self._toggle("panel")

    def _toggle(self, part: str) -> None:
        main = self._q(MainRow)
        w = (main.size.width if main is not None else 0) or self.size.width
        narrow = (part == "panel" and w < PANEL_MIN) or (
            part == "sidebar" and w < SIDEBAR_HIDE_BELOW
        )
        if narrow:
            self.overlay[part] = not self.overlay[part]
        else:
            vis = self.state.layout_value.visible
            vis[part] = not vis.get(part, True)
            self.run_worker(self.save_layout(lambda v: (v.visible.update({part: vis[part]}), v)[1]))
        self._reflow_inline()

    def _reflow_inline(self, width: int | None = None) -> None:
        main = self._q(MainRow)
        w = width or (main.size.width if main is not None else 0) or self.size.width
        vis = self.state.layout_value.visible
        panel_on = vis.get("panel", True) if w >= PANEL_MIN else self.overlay["panel"]
        sidebar_on = (
            vis.get("sidebar", True) if w >= SIDEBAR_HIDE_BELOW else self.overlay["sidebar"]
        )
        sb, pn = self._q(Sidebar), self._q(Panel)
        if sb is not None:
            sb.set_class(not sidebar_on, "-hidden")
            sb.set_class(w < SIDEBAR_NARROW_BELOW, "narrow")
        if pn is not None:
            pn.set_class(not panel_on, "-hidden")
        bar = self._q(StatusBar)
        if bar is not None:
            bar.set(extra="" if panel_on else t("statusbar.panel_hidden"))

    # ------------------------------------------------------------------ Ctrl+] prefix

    def action_prefix(self) -> None:
        focused = self.focused
        if getattr(focused, "capturing", False):  # Settings > Shortcuts is recording a key
            focused.capture_key(PREFIX_KEY)
            return
        self.prefix_pending = True
        bar = self._q(StatusBar)
        if bar is not None:
            km = self.keymap
            rows = [
                (self._after(km, "prefix.attach"), t("keys.attach")),
                (self._after(km, "prefix.tab_next"), t("keys.tabs")),
                (self._after(km, "prefix.palette"), t("keys.search")),
                (self._after(km, "prefix.send"), "^]"),
                (self._after(km, "prefix.quit"), t("keys.quit")),
            ]
            bar.set(hints=[r for r in rows if r[0]])

    @staticmethod
    def _after(km: Keymap, action_id: str) -> str:
        """The key after the prefix, as the prefix hints show it ("a", "n")."""
        keys = km.of(action_id)
        return show_key(keys[0].split(" ", 1)[1]) if keys else ""

    def terminal_key_hook(self, event: events.Key) -> bool:
        """Called by TerminalWidget before it encodes a key: True when pepo took it. The key after
        Ctrl+] is the prefix's; with "Shortcuts in terminal: pepo first" a key with Ctrl or Alt
        that pepo has an action for is pepo's too (docs/08 section 6)."""
        if not self.prefix_pending:
            return self._pepo_first(event)
        self.prefix_pending = False
        self._refresh_status()
        self.run_worker(self._prefix_key(event.key, event.character))
        return True

    def _pepo_first(self, event: events.Key) -> bool:
        if self.shortcut_policy != "pepo-first":
            return False
        key = canonical(event.key)
        if key == PREFIX or not any(m in key.split("+")[:-1] for m in ("ctrl", "alt")):
            return False  # plain keys are typing; the prefix is the widget's own
        aid = self.keymap.action_for(key, "app")
        if aid is None:
            return False
        self.run_worker(self.run_keymap_action(aid))
        return True

    async def on_key(self, event: events.Key) -> None:
        if self.prefix_pending and event.key != PREFIX_KEY:
            self.prefix_pending = False
            self._refresh_status()
            event.stop()
            await self._prefix_key(event.key, event.character)

    async def _prefix_key(self, key: str, char: str | None) -> None:
        area = self._q(TabArea)
        view = area.active_view() if area is not None else None
        if not isinstance(view, TerminalView):
            view = None  # P2 views (chat, rooms) have no terminal behind them
        key = canonical(key)
        if char and char.isdigit() and char != "0":  # prefix.tab_select (fixed)
            await self.select_tab(char)
            return
        if key == PREFIX and view is not None:  # prefix.key twice (fixed)
            view.term.send_key(PREFIX_KEY)
            return
        aid = self.keymap.action_for(f"{PREFIX} {key}", "prefix")
        if aid is not None:
            await self.run_keymap_action(aid, view)

    async def run_keymap_action(self, action_id: str, view: Any = None) -> None:
        """Do what a key of the table stands for (keymap.Action.run)."""
        run = BY_ID[action_id].run
        kind, _, name = run.partition(":")
        if kind == "app":
            await self.run_action(name)
        elif kind == "palette":
            item = next((i for i in collect(self) if i.key == name), None)
            if item is not None:
                r = item.run(self)
                if asyncio.iscoroutine(r):
                    await r
        elif name == "attach":
            if view is not None:
                await self.attach_fullscreen(view.terminal_id)
        elif name in ("tab_next", "tab_previous"):
            await self.select_tab("next" if name == "tab_next" else "prev")
        elif name == "send":
            if view is not None:
                view.term.send_key(PREFIX_KEY)  # \x1d, or CSI 93;5u if the child pushed kitty flags
        elif name == "focus_sidebar":
            sb = self._q(Sidebar)
            if sb is not None:
                sb.list.focus()
        elif name == "keep_open":
            self.keep_worker_open()

    # ------------------------------------------------------------------ the keys in force

    def apply_keymap(self) -> None:
        """Textual bindings for every action that has a key now (keymap.ACTIONS, "app" scope).
        Bindings made here carry the action id, so a reload takes them out again."""
        table = self._bindings.key_to_bindings
        for key in list(table):
            kept = [b for b in table[key] if not (b.id or "").startswith("keymap:")]
            if kept:
                table[key] = kept
            else:
                del table[key]
        for a in ACTIONS:
            if a.scope != "app" or a.fixed or not a.run:
                continue
            for key in self.keymap.of(a.id):
                action = self._textual_action(a.run)
                table.setdefault(key, []).append(
                    Binding(key, action, show=False, id=f"keymap:{a.id}")
                )
        self.refresh_bindings()

    @staticmethod
    def _textual_action(run: str) -> str:
        kind, _, name = run.partition(":")
        return f"item({name!r})" if kind == "palette" else name

    def action_item(self, key: str) -> None:
        """A palette entry by its key (a shortcut for an action the palette has)."""
        self.run_worker(
            self.run_keymap_action(next(a.id for a in ACTIONS if a.run == f"palette:{key}"))
        )

    def reload_keymap(self) -> Keymap:
        """Read keybindings.json again and apply it (the page's Reload from disk, the watcher)."""
        self.keymap = Keymap.read(self.keys_path)
        self.keys_watch.changed()
        self.apply_keymap()
        self._refresh_status()
        for fn in list(self._keymap_listeners):
            fn(self.keymap)
        return self.keymap

    def on_keymap(self, fn: Callable[[Keymap], Any]) -> Callable[[], None]:
        self._keymap_listeners.append(fn)
        return lambda: fn in self._keymap_listeners and self._keymap_listeners.remove(fn)

    def _watch_keys(self) -> None:
        if self.keys_watch.changed():
            self.reload_keymap()

    def keep_worker_open(self) -> None:
        """Keep open on the closing strip of the shown tab (widgets/worker_strip.py)."""
        area = self._q(TabArea)
        view = area.active_view() if area is not None else None
        for strip in view.query(WorkerStrip) if view is not None else []:
            if strip.keep_open():
                return

    async def attach_fullscreen(self, terminal_id: str) -> None:
        """S3 decision 8: mouse, images and OSC 52 need the real terminal. Suspend and attach."""
        argv = [*self.pepo_argv, "attach", terminal_id]
        try:
            with self.suspend():
                subprocess.call(argv)
        except Exception as e:  # headless or suspend unsupported
            self.notify(str(e), severity="error")
        area = self._q(TabArea)
        view = area.active_view() if area is not None else None
        if isinstance(view, TerminalView):
            await view.resync_size()  # most recent attach wins: take the size back


# ---------------------------------------------------------------------------------------------
# entry points
# ---------------------------------------------------------------------------------------------


def _log_to_file() -> None:
    """The TUI's log goes to $PEPO_HOME/logs/tui.log. Without a handler, Python's last-resort
    handler printed warnings and tracebacks onto the terminal the app had just drawn."""
    from logging.handlers import RotatingFileHandler

    from pepo.contracts.paths import PepoPaths

    logs = PepoPaths.from_env().logs
    try:
        logs.mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = RotatingFileHandler(
            logs / "tui.log", maxBytes=2_000_000, backupCount=2, encoding="utf-8"
        )
    except OSError:
        handler = logging.NullHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger("pepo")
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    root.propagate = False


def run() -> int:
    """Bare `pepo`: the one app, in a tmux pane or a plain terminal."""
    _log_to_file()
    PepoApp().run()
    return 0
