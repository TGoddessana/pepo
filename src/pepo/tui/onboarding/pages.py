"""The five onboarding pages as widgets (docs/08 section 7), used by the onboarding screen and,
for the same cells, by the checklist window (docs/08 section 8: "온보딩 2쪽과 같은 칸").

Words are orca's (tmp/orca/src/renderer/src/components/onboarding/): AgentSurfaceStep.tsx:44-90,
AgentStep.tsx:140-260, YoloPermissionsControl.tsx:40-119, ThemeStep.tsx:208-260,
IntegrationsStep.tsx:49-135, NotificationStep.tsx:170-245.
A page writes nothing by itself unless it says so; the screen reads what it shows (surface,
selected agent, yolo) and saves it on Continue or Set up later.
"""

from __future__ import annotations

import logging
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Static

from pepo.contracts.rpc import Settings
from pepo.tui import glyphs
from pepo.tui.i18n import t
from pepo.tui.screens.forms import Choice, FormButton, OptionRows
from pepo.tui.settings import SettingsContext, error_text

from . import checklist

log = logging.getLogger("pepo.tui.onboarding")

PAGES_CSS = """
.ob-page { height: auto; }
.ob-lead { color: $text-muted; height: auto; margin-bottom: 1; }
.ob-label { text-style: bold; height: 1; margin-top: 1; }
.ob-dim { color: $text-muted; height: auto; }
.ob-warn { color: $status-needs; height: auto; margin-top: 1; }
.ob-error { color: $status-failed; height: auto; }
.ob-row { height: 1; margin-top: 1; }
.ob-row Static { width: auto; }
.ob-row .ob-grow { width: 1fr; height: 1; }
.ob-row Choice { width: auto; }
.ob-buttons { height: 1; margin-top: 1; }
.ob-test { margin-top: 1; }
"""


# ------------------------------------------------------------------ 1: Chat or Terminal


class SurfacePage(Vertical):
    """ "How do you want to work with agents?": Chat UI (Recommended) or Terminal. Chat is the
    first pick, as in orca; the screen saves it only when it differs from the setting."""

    def __init__(self, ctx: SettingsContext, **kw: Any) -> None:
        super().__init__(classes="ob-page", **kw)
        self.ctx = ctx
        self.surface = "chat"

    def compose(self) -> ComposeResult:
        rows = OptionRows(
            [
                (
                    "chat",
                    t("onb.surface.chat"),
                    f"{t('onb.surface.recommended')} {t('onb.surface.chat.description')} "
                    f"{t('onb.surface.chat.note')}",
                ),
                ("terminal", t("onb.surface.terminal"), t("onb.surface.terminal.description")),
            ],
            id="ob-surface",
        )
        yield rows
        yield Static(t("onb.surface.switch"), classes="ob-dim")

    def on_mount(self) -> None:
        self.query_one("#ob-surface", OptionRows).set(self.surface)

    def on_option_rows_changed(self, event: OptionRows.Changed) -> None:
        event.stop()
        self.surface = event.rows.value or self.surface


# ------------------------------------------------------------------ 2: default agent + Yolo


class AgentPage(Vertical):
    """ "Pick your default agent": what agent.detect found, Blank Terminal, and the Yolo switch.

    autosave (the checklist): picking saves default_agent at once, and a button saves the one
    that is already marked. Not autosave (onboarding): the screen reads `selected`."""

    def __init__(
        self, ctx: SettingsContext, *, autosave: bool = False, yolo: bool = True, **kw: Any
    ) -> None:
        super().__init__(classes="ob-page", **kw)
        self.ctx = ctx
        self.autosave = autosave
        self.with_yolo = yolo
        self.agents: list[dict[str, Any]] = []
        self.selected: str | None = None  # agent id, "blank", or None before anything is known
        self.detected = False  # agent.detect answered (even with nothing found)
        self.yolo = ctx.settings.agent_permission_default == "full-access"
        self.yolo_touched = False

    def compose(self) -> ComposeResult:
        yield Static(t("onb.agent.checking"), id="ob-agent-note", classes="ob-dim", markup=False)
        yield OptionRows([("blank", t("onb.agent.blank"), "")], id="ob-agents")
        yield FormButton(t("onb.agent.use"), classes="-first ob-use", id="ob-agent-use")
        if self.with_yolo:
            with Horizontal(classes="ob-row"):
                yield Static(Text(t("onb.yolo.label"), style="bold"), classes="ob-grow")
                yield Choice(
                    [(t("settings.on"), "on"), (t("settings.off"), "off")],
                    value="on" if self.yolo else "off",
                    id="ob-yolo",
                )
            yield Static(t("onb.yolo.description"), classes="ob-dim", markup=False)
            yield Vertical(id="ob-yolo-overrides")
            yield Static(t("onb.yolo.own_settings"), classes="ob-dim", markup=False)
            yield Static("", id="ob-yolo-error", classes="ob-error", markup=False)

    def on_mount(self) -> None:
        self.query_one("#ob-agent-use").display = self.autosave
        self.run_worker(self.detect(), group="ob-detect", exclusive=True)
        if self.with_yolo:
            self.call_after_refresh(self.draw_overrides)

    async def detect(self) -> None:
        try:
            res = await self.ctx.call("agent.detect")
            self.agents = [a for a in res.get("agents", []) if not a.get("disabled")]
        except Exception as e:  # a daemon without agent.detect: nothing found
            log.info("agent.detect failed: %s", e)
            self.agents = []
        self.detected = True
        self.draw_agents()

    def draw_agents(self) -> None:
        if not self.is_attached:
            return
        found = [a for a in self.agents if a.get("path")]
        options = [
            (
                a["id"],
                a["name"],
                t("onb.agent.detected", version=a.get("version") or "")
                if a.get("path")
                else t("onb.agent.not_on_path"),
            )
            for a in self.agents
        ] + [("blank", t("onb.agent.blank"), "")]
        rows = self.query_one("#ob-agents", OptionRows)
        rows.options = options
        current = self.ctx.settings.default_agent
        values = [o[0] for o in options]
        if self.selected not in values:
            if current in values:
                self.selected = current
            elif not self.autosave:
                self.selected = found[0]["id"] if found else "blank"
            else:
                self.selected = None
        rows.set(
            self.selected if self.selected in values else (found[0]["id"] if found else "blank")
        )
        note = self.query_one("#ob-agent-note", Static)
        note.update("" if found else t("onb.agent.none_detected"))
        rows.refresh(layout=True)

    async def on_option_rows_changed(self, event: OptionRows.Changed) -> None:
        event.stop()
        self.selected = event.rows.value
        if self.autosave and self.selected:
            await self.save_agent()

    async def save_agent(self) -> None:
        picked = self.selected or self.query_one("#ob-agents", OptionRows).value
        if not picked:
            return
        self.selected = picked
        try:
            await self.ctx.update({"default_agent": picked})
        except Exception as e:
            self.query_one("#ob-yolo-error", Static).update(
                error_text(e)
            ) if self.with_yolo else None
            log.info("default_agent save failed: %s", e)

    async def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        button = event.button
        if button.id == "ob-agent-use":
            await self.save_agent()
            return
        agent = getattr(button, "agent", None)
        if agent:  # "Use own settings"
            await self.use_own_settings(agent)

    # ---- Yolo

    def on_choice_changed(self, event: Choice.Changed) -> None:
        if event.choice.id != "ob-yolo":
            return
        event.stop()
        self.yolo = event.choice.value == "on"
        self.yolo_touched = True
        if self.autosave:
            self.run_worker(self.save_yolo(), group="ob-yolo", exclusive=True)
        self.draw_overrides()

    async def save_yolo(self) -> None:
        err = self.query_one("#ob-yolo-error", Static)
        try:
            await self.ctx.update(
                {"agent_permission_default": "full-access" if self.yolo else "own"}
            )
            err.update("")
        except Exception:
            err.update(t("onb.yolo.save_error"))

    def overriding_agents(self) -> list[str]:
        s = self.ctx.settings
        return [a for a, p in s.agent_permission_overrides.items() if p == "full-access"]

    def draw_overrides(self) -> None:
        """Off, but an agent has its own Full access: say so, with "Use own settings"."""
        if not self.with_yolo or not self.is_attached:
            return
        box = self.query_one("#ob-yolo-overrides", Vertical)
        box.remove_children()
        agents = [] if self.yolo else self.overriding_agents()
        if not agents:
            return
        box.mount(Static(t("onb.yolo.override"), classes="ob-warn", markup=False))
        for agent in agents:
            row = Horizontal(classes="ob-row")
            button = FormButton(t("onb.yolo.use_own"), classes="-first")
            button.agent = agent  # type: ignore[attr-defined]
            box.mount(row)
            row.mount(
                Static(t("onb.yolo.still_full", agent=self.agent_name(agent)), classes="ob-grow"),
                button,
            )

    def agent_name(self, agent: str) -> str:
        return next((a["name"] for a in self.agents if a["id"] == agent), agent)

    async def use_own_settings(self, agent: str) -> None:
        overrides = dict(self.ctx.settings.agent_permission_overrides)
        overrides[agent] = "own"
        try:
            await self.ctx.update({"agent_permission_overrides": overrides})
        except Exception:
            self.query_one("#ob-yolo-error", Static).update(t("onb.yolo.save_error"))
            return
        self.draw_overrides()

    def on_settings(self, settings: Settings) -> None:
        self.draw_overrides()


# ------------------------------------------------------------------ 3: appearance


class ThemePage(Vertical):
    """ "Make it feel like home": Color mode and the glyph set. A pick is saved at once, so the
    whole app (this page too) shows it; "Set up later" keeps it (docs/08 scene 4)."""

    def __init__(self, ctx: SettingsContext, **kw: Any) -> None:
        super().__init__(classes="ob-page", **kw)
        self.ctx = ctx

    def compose(self) -> ComposeResult:
        s = self.ctx.settings
        yield Static(t("onb.theme.color_mode"), classes="ob-label")
        yield Choice(
            [(t(f"appearance.theme.{v}"), v) for v in ("system", "dark", "light")],
            value=s.theme,
            id="ob-theme",
        )
        yield Static(t("onb.theme.look"), classes="ob-label")
        yield Choice(
            [(t(f"appearance.glyphs.{v}"), v) for v in ("auto", "unicode", "ascii")],
            value=s.glyphs,
            id="ob-glyphs",
        )
        yield Static("", id="ob-glyph-preview", markup=False)
        yield Static(t("onb.theme.glyph_hint"), classes="ob-dim", markup=False)
        yield Static("", id="ob-theme-error", classes="ob-error", markup=False)

    def on_mount(self) -> None:
        self.preview()

    def preview(self) -> None:
        marks = [glyphs.DOT, glyphs.RING, glyphs.CHECK, glyphs.CROSS, glyphs.POINT, glyphs.NEXT]
        line = "  ".join(glyphs.g(m) for m in marks)
        self.query_one("#ob-glyph-preview", Static).update(f"{line}   ({glyphs.mode()})")

    async def on_choice_changed(self, event: Choice.Changed) -> None:
        event.stop()
        key = "theme" if event.choice.id == "ob-theme" else "glyphs"
        err = self.query_one("#ob-theme-error", Static)
        try:
            await self.ctx.update({key: event.choice.value})
            err.update("")
        except Exception as e:
            err.update(t("settings.update_failed", detail=error_text(e)))
        self.call_after_refresh(self.preview)


# ------------------------------------------------------------------ 4: GitHub


class IntegrationsPage(Vertical):
    """ "Set up GitHub tasks": is gh there and signed in. Install gh is a hint (pepo does not
    install programs); Sign in runs `gh auth login` in this terminal while the app steps aside."""

    def __init__(self, ctx: SettingsContext, **kw: Any) -> None:
        super().__init__(classes="ob-page", **kw)
        self.ctx = ctx
        self.state = "checking"

    def compose(self) -> ComposeResult:
        # the lead ("Install the GitHub CLI to:") is this page's subtitle, drawn by the screen
        for key in ("issue", "browse", "status", "pr"):
            yield Static(f"  {glyphs.g(glyphs.SEP)} {t(f'onb.gh.can.{key}')}", markup=False)
        with Horizontal(classes="ob-row"):
            yield Static(Text(t("check.integrations.github"), style="bold"), classes="ob-grow")
            yield Static("", id="ob-gh-state", markup=False)
        yield Static(t("onb.gh.description"), classes="ob-dim", markup=False)
        yield Static("", id="ob-gh-install", classes="ob-warn", markup=False)
        with Horizontal(classes="ob-buttons"):
            yield FormButton(t("onb.gh.sign_in"), classes="-first", id="ob-gh-signin")
            yield FormButton(t("check.recheck"), id="ob-gh-recheck")
        yield Static(t("onb.gh.more"), classes="ob-dim", markup=False)

    def on_mount(self) -> None:
        self.run_worker(self.recheck(), group="ob-gh", exclusive=True)

    async def recheck(self) -> None:
        self.state = "checking"
        self.draw()
        self.state = await checklist.gh_status()
        self.draw()

    def draw(self) -> None:
        if not self.is_attached:
            return
        words = {
            "connected": t("check.integrations.connected"),
            "not_installed": t("check.integrations.not_installed"),
            "sign_in_needed": t("check.integrations.sign_in_needed"),
            "checking": t("check.integrations.checking"),
        }
        self.query_one("#ob-gh-state", Static).update(words[self.state])
        self.query_one("#ob-gh-install", Static).update(
            t("onb.gh.install") if self.state == "not_installed" else ""
        )
        self.query_one("#ob-gh-signin", FormButton).display = self.state == "sign_in_needed"

    async def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        if event.button.id == "ob-gh-signin":
            await self.sign_in()
        await self.recheck()

    async def sign_in(self) -> None:
        from pepo.connectors.github.gh import gh_binary
        from pepo.tui import shell

        await shell.run_interactive(self.app, [gh_binary(), "auth", "login"])


# ------------------------------------------------------------------ 5: notifications


class NotificationsPage(Vertical):
    """ "Set up notifications": the sound and a test. Continue (the screen) turns the four
    switches on, as orca's last step does (use-onboarding-flow-persistence.ts)."""

    def __init__(self, ctx: SettingsContext, **kw: Any) -> None:
        super().__init__(classes="ob-page", **kw)
        self.ctx = ctx

    def compose(self) -> ComposeResult:
        from pepo.tui.settings.sections.notifications import SoundRow

        yield SoundRow(ctx=self.ctx)
        yield FormButton(t("notifications.test.button"), classes="-first ob-test", id="ob-test")
        yield Static("", id="ob-test-note", markup=False)

    def on_mount(self) -> None:
        from pepo.tui.settings.rows import SettingRow

        self._off = self.ctx.on_settings(
            lambda s: [r.show(s) for r in self.query(SettingRow)] if self.is_attached else None
        )
        if self.ctx.loaded:
            self.call_after_refresh(
                lambda: [r.show(self.ctx.settings) for r in self.query(SettingRow)]
            )

    def on_unmount(self) -> None:
        off = getattr(self, "_off", None)
        if off:
            off()

    async def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        note = self.query_one("#ob-test-note", Static)
        try:
            await self.ctx.call("notify.test")
        except Exception as e:
            note.update(t("notifications.test.failed", detail=error_text(e)))
            return
        note.update(t("notifications.test.sent"))
        from pepo.tui.onboarding.checklist import mark_notifications_done

        await mark_notifications_done(self.ctx)
