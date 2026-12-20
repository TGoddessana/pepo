"""What the app does with settings that are not a page (v2.9 lane 3, docs/08):

- theme (System / Dark / Light) and glyphs (Auto / Unicode / ASCII): applied at once, in the whole
  app, when the settings change (Settings > Appearance, onboarding page 3);
- onboarding: the first connect shows it when settings.onboarding is None or not closed
  (docs/08 section 7), and remembers whether it was already closed when this start began (the
  checklist row in the sidebar stays away then, orca onboarding-normalization.ts:256-262).

PepoApp calls attach(app) once from __init__ and start(app) from on_mount; everything else goes
through the app's own events (CONNECTED, settings.changed).
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
from typing import Any

from pepo.contracts.rpc import OnboardingState, Settings
from pepo.tui import glyphs, termtheme
from pepo.tui.ext import CONNECTED
from pepo.tui.i18n import t
from pepo.tui.theme import THEME_NAMES, install_light_filter

log = logging.getLogger("pepo.tui.shell")

# what the checklist reads (docs/08 section 8) besides settings
EVENTS = [
    CONNECTED,
    "settings.changed",
    "project.changed",
    "worktree.changed",
    "connector.status",
    "connector.changed",
]


class Shell:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.settings: Settings | None = None
        self.first = True
        # whether onboarding had been closed when this start began (None: not known yet)
        self.closed_at_start: bool | None = None
        # why the page cannot show a live glyph change ("" = it applied)
        self.glyph_note = ""
        self.onboarding_open = False
        self.focused: bool | None = None  # None: the terminal never said
        self.focus_written: bool | None = None  # what layout.visible["focused"] last got
        # the daemon is older than this app (contract < 2.9): it cannot keep onboarding state
        self.daemon_old = False
        self.old_daemon_told = False
        self.on_skills: list[Any] = []
        from pepo.tui.onboarding.checklist import Checklist

        self.checklist = Checklist(self)
        self._checklist_sig: tuple[Any, ...] | None = None
        # skills.list as name -> {agent: state} (settings/skill_panel.py: the menu badge)
        self.skills: dict[str, dict[str, str]] = {}

    async def refresh_skills(self) -> None:
        try:
            res = await self.app.client.call("skills.list", {})
        except Exception:
            return  # no daemon, or one without skills: no badge
        self.skills = {s["name"]: dict(s.get("state") or {}) for s in res.get("skills", [])}
        for cb in list(self.on_skills):
            try:
                cb()
            except Exception:
                log.exception("skills listener failed")
        screen = self.app.screen
        rebuild = getattr(screen, "rebuild", None)
        if rebuild is not None and type(screen).__name__ == "SettingsScreen":
            rebuild()

    # ------------------------------------------------------------------ events

    async def on_event(self, topic: str, data: dict[str, Any]) -> None:
        if topic in (
            "project.changed",
            "worktree.changed",
            "connector.status",
            "connector.changed",
        ):
            if topic.startswith("connector"):
                self.refresh_remote_later()
            await self.checklist_changed()
            return
        if topic == CONNECTED:
            try:
                raw = await self.app.client.call("settings.get", {})
                self.daemon_old = self.is_old_daemon(raw)
                settings = raw if isinstance(raw, Settings) else Settings.model_validate(raw)
            except Exception:
                log.info("settings.get failed", exc_info=True)
                return
            changed: set[str] = set()
        else:
            if not data.get("settings"):
                return
            settings = Settings.model_validate(data["settings"])
            changed = set(data.get("changed") or [])
        previous, self.settings = self.settings, settings
        first, self.first = self.first, False
        if first:
            ob = settings.onboarding
            self.closed_at_start = bool(ob and ob.closed_at is not None)
        if first or "theme" in changed:
            self.apply_theme(settings, live=not first)
        if "glyphs" in changed and previous is not None:
            self.apply_glyphs(settings)
        if topic == CONNECTED:
            self.sync_focus()
        if first or topic == CONNECTED:
            self.maybe_onboard(settings)
            await self.refresh_skills()
            self.refresh_remote_later()
        await self.checklist_changed()

    # ------------------------------------------------------------------ theme

    def terminal_choice(self, live: bool) -> str:
        """ "light" or "dark" for what the terminal's background says. live: ask again now (the
        page just switched to System); the app steps out of the terminal for the question."""
        if live:
            rgb = self._ask_live()
        elif termtheme.started():
            rgb = termtheme.last_answer()
        elif self.app.is_headless:
            rgb = self._ask_live(suspend=False)  # a test host: no terminal to disturb
        else:
            rgb = None  # never read the terminal while the app owns it
        return termtheme.choose(rgb)

    def _ask_live(self, suspend: bool = True) -> termtheme.Rgb | None:
        rgb: termtheme.Rgb | None
        try:
            if suspend:
                with self.app.suspend():
                    rgb = termtheme.ask_background()
            else:
                rgb = termtheme.ask_background()
        except Exception:
            # not a real terminal (tests, headless) or suspend unsupported: what start measured
            if termtheme.started():
                rgb = termtheme.last_answer()
            else:
                rgb = termtheme.ask_background() if self.app.is_headless else None
        termtheme.remember(rgb)
        return rgb

    def apply_theme(self, settings: Settings, live: bool = False) -> None:
        choice = settings.theme
        if choice == "system":
            choice = self.terminal_choice(live)
        name = THEME_NAMES[choice]
        if self.app.theme != name:
            self.app.theme = name

    # ------------------------------------------------------------------ glyphs

    def apply_glyphs(self, settings: Settings) -> None:
        """A changed glyph setting at once when the glyph code allows it."""
        from pepo.tui import termwidth

        self.glyph_note = ""
        if "glyphs" in settings.from_env:
            self.glyph_note = t("appearance.glyphs.env_wins")
            return
        choice = settings.glyphs
        if choice == "auto":
            measured = termwidth.last_measured()
            if measured is None:  # start did not measure (a forced value): needs the terminal
                self.glyph_note = t("appearance.glyphs.next_start")
                return
            decision = termwidth.decide("auto", measured)
        else:
            decision = termwidth.decide(choice, None, "setting")
        glyphs.set_mode(decision.mode, reason=decision.reason)
        if decision.mode == "ascii":
            glyphs.apply_ascii_borders()
        else:
            glyphs.restore_borders()
        self.app.refresh(layout=True)
        for widget in self.app.screen.walk_children():
            widget.refresh(layout=True)

    # ------------------------------------------------------------------ focus

    def focus_changed(self, focused: bool) -> None:
        """The terminal told us it gained or lost focus. The daemon decides "Suppress while
        focused" from layout.visible["focused"] and the open worktree and tab, so this is written
        into the layout the app already stores (no new call). Without a report (a terminal or
        tmux that does not forward focus events) the key is False and nothing is suppressed."""
        self.focused = focused
        self.sync_focus()

    def sync_focus(self) -> None:
        """Write what the terminal last said (False when it never did): at connect, so a value a
        former run left behind never suppresses anything, and on every change."""
        want = bool(self.focused)
        if self.focus_written == want or not getattr(self.app, "connected", False):
            return
        self.focus_written = want
        self.app.run_worker(self._write_focus(want), group="focus-layout", exclusive=True)

    async def _write_focus(self, want: bool) -> None:
        def mutate(v: Any) -> Any:
            v.visible["focused"] = want
            return v

        await self.app.save_layout(mutate)

    async def stop(self) -> None:
        """Quitting: the terminal is no longer ours, so the app is not "focused" any more (a later
        run in a terminal without focus events must not inherit True)."""
        if self.focus_written is not True or not getattr(self.app, "connected", False):
            return
        self.focus_written = False
        try:
            await asyncio.wait_for(self._write_focus(False), 2)
        except Exception:
            log.debug("clearing the focus key at quit failed", exc_info=True)

    # ------------------------------------------------------------------ checklist

    def refresh_remote_later(self) -> None:
        """gh and the connectors, off the event path (gh can take seconds to answer)."""

        async def run() -> None:
            await self.checklist.refresh_remote()
            await self.checklist_changed()

        self.app.run_worker(run(), group="checklist-remote", exclusive=True)

    def checklist_signature(self) -> tuple[Any, ...]:
        return (self.checklist.shows_in_sidebar(), *sorted(self.checklist.done().items()))

    async def checklist_changed(self) -> None:
        """Redraw what shows the checklist (the sidebar row) when its answer changed."""
        try:
            sig = self.checklist_signature()
        except Exception:
            log.exception("checklist failed")
            return
        if sig == self._checklist_sig:
            return
        self._checklist_sig = sig
        from pepo.tui.state import SIDEBAR

        try:
            await self.app.apply_changes({SIDEBAR})
        except Exception:
            log.debug("sidebar redraw after the checklist failed", exc_info=True)

    async def hide_checklist(self) -> None:
        if self.daemon_old:
            self.tell_old_daemon()
            return
        """ "Hide" on the sidebar row and in the Getting started window."""
        settings = self.settings or Settings()
        ob = settings.onboarding.model_dump(mode="json") if settings.onboarding else {}
        ob = OnboardingState.model_validate(ob).model_dump(mode="json")
        ob["checklist"]["sidebar_hidden"] = True
        await self.app.client.call("settings.update", {"onboarding": ob})

    def open_getting_started(self, step: str | None = None) -> None:
        if self.daemon_old:
            self.tell_old_daemon()
            return
        from pepo.tui.onboarding.getting_started import GettingStartedScreen

        self.app.push_screen(GettingStartedScreen(self.app, step))

    # ------------------------------------------------------------------ onboarding

    @staticmethod
    def daemon_contract(app: Any) -> tuple[int, ...] | None:
        """The daemon's contract version from the hello the client kept, as numbers (None when
        there is none or it does not parse: a test client says nothing)."""
        hello = getattr(getattr(app, "client", None), "hello", None)
        raw = hello.get("contract_version") if isinstance(hello, dict) else None
        try:
            return tuple(int(x) for x in str(raw).split(".")[:2])
        except ValueError:
            return None

    def is_old_daemon(self, raw: Any) -> bool:
        """A daemon of contract 2.8 or older: its settings.get has no "onboarding" key and its
        settings.update refuses one, so onboarding would open and never close. Judged by the
        hello (when it parses) and by the settings answer itself."""
        version = self.daemon_contract(self.app)
        if version is not None and version < (2, 9):
            return True
        return isinstance(raw, dict) and "onboarding" not in raw

    def tell_old_daemon(self) -> None:
        """One notice, once per run."""
        if self.old_daemon_told:
            return
        self.old_daemon_told = True
        self.app.notify(t("fixb.daemon_old"), severity="warning", timeout=12)

    def maybe_onboard(self, settings: Settings) -> None:
        if self.daemon_old:
            self.tell_old_daemon()
            return
        ob = settings.onboarding
        if ob is not None and ob.closed_at is not None:
            return
        if self.onboarding_open:
            return
        self.open_onboarding()

    def open_onboarding(self) -> None:
        from pepo.tui.onboarding import OnboardingScreen

        self.onboarding_open = True

        def closed(next_step: Any) -> None:
            self.onboarding_open = False
            if next_step == "add_project":
                self.app.action_add_project()
            elif next_step == "open_agent":
                self.app.run_worker(self.open_default_agent(), group="onboarding-agent")

        self.app.push_screen(OnboardingScreen(self.app), closed)

    async def replay_onboarding(self) -> None:
        """Palette "Onboarding" (orca's Help menu): show it again from the start."""
        if self.daemon_old:
            self.tell_old_daemon()
            return
        settings = self.settings or Settings()
        ob = (settings.onboarding or OnboardingState()).model_dump(mode="json")
        ob.update(closed_at=None, outcome=None, last_completed_step=-1)
        ob["checklist"]["dismissed"] = False
        await self.app.client.call("settings.update", {"onboarding": ob})
        if not self.onboarding_open:
            self.open_onboarding()

    async def open_default_agent(self) -> None:
        """After onboarding with a project: the default agent in a new terminal of the current
        workspace (docs/08 section 7), as a chat when "Open agents as" is Chat and the agent can
        chat. PEPO_DEFAULT_AGENT wins over the setting, as everywhere (agents.launch_policy).
        Auto is the first agent pepo finds; Blank Terminal is a plain shell. The current workspace
        is the selected worktree, else the first one."""
        app = self.app
        st = app.state
        layout = st.layout_value
        wt = next(
            (
                st.worktrees[i]
                for i in (layout.selected_worktree, layout.active_group)
                if i and i in st.worktrees
            ),
            None,
        )
        if wt is None:
            wt = next(
                (w for p in st.sorted_projects() for w in st.worktrees_of(p.id)),
                None,
            )
        if wt is None:
            return
        settings = self.settings
        agent = os.environ.get("PEPO_DEFAULT_AGENT") or (
            settings.default_agent if settings else None
        )
        agent = agent or "auto"
        chat_wanted = bool(settings and settings.agent_default_surface == "chat")
        found: list[dict[str, Any]] = []
        try:
            found = (await app.client.call("agent.detect", {})).get("agents", [])
        except Exception:
            found = []
        if agent == "auto":
            agent = next(
                (a["id"] for a in found if a.get("path") and not a.get("disabled")), "blank"
            )
        try:
            if agent == "blank":
                term = await app.client.call("terminal.create", {"worktree_id": wt.id})
                st.apply_event("terminal.changed", 0, {"terminal": term})
                await app.open_terminal(term["id"])
                return
            launch: dict[str, Any] = {"worktree_id": wt.id, "agent": agent}
            if chat_wanted and any(a.get("id") == agent and a.get("chat") for a in found):
                launch["mode"] = "chat"
            ag = await app.client.call("agent.launch", launch)
        except Exception as e:
            app.notify(str(e), severity="error")
            return
        st.apply_event("agent.status", 0, {"agent": ag})
        if ag.get("terminal_id") and ag["terminal_id"] not in st.terminals:
            res = await app._call("terminal.list", {"worktree_id": wt.id}, {"terminals": []})
            for term in res["terminals"]:
                st.apply_event("terminal.changed", 0, {"terminal": term})
        await app.open_agent(ag["id"])


async def run_interactive(app: Any, argv: list[str]) -> int | None:
    """Run a program on the real terminal (gh auth login): the app steps aside, as for attach."""
    try:
        with app.suspend():
            return await asyncio.to_thread(subprocess.call, argv)
    except Exception as e:  # headless, or suspend unsupported
        app.notify(str(e), severity="error")
        return None


def attach(app: Any) -> Shell:
    shell = Shell(app)
    install_light_filter(app)
    app.shell = shell
    app.add_listener(EVENTS, shell.on_event)
    return shell


def start(app: Any) -> None:
    """From on_mount of a real run (no client given): the theme before the first frame, from
    settings.json, so a Light user never sees a dark flash."""
    if getattr(app, "client", None) is not None:
        return
    try:
        from pepo.contracts.paths import PepoPaths
        from pepo.settings import read_settings

        settings = read_settings(PepoPaths.from_env())
        app.shell.apply_theme(settings)
    except Exception:
        log.info("could not read the theme at start", exc_info=True)
