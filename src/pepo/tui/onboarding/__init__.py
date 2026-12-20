"""Onboarding (docs/08 section 7): orca's five pages as a full screen, with "N of 5" bars, a footer
(Set up later / Back / Continue), Esc -> "Skip onboarding?", and state in settings.onboarding.

orca: tmp/orca/src/renderer/src/components/onboarding/ (OnboardingFlow.tsx, OnboardingFooter.tsx,
OnboardingSkipConfirmationDialog.tsx, use-onboarding-flow-actions.ts, use-onboarding-flow-
persistence.ts, onboarding-flow-state.ts). Differences, all from docs/08:
- Set up later and Continue on the last page record "completed"; Skip records "dismissed" and
  hides the checklist row; both write last_completed_step so a reopened flow resumes after it.
- the theme and glyph picks are saved when picked (orca's theme tiles do too) and stay on Set up
  later (scene 4: orca restores the old theme there, pepo keeps the pick as the design says).
- page 4 (GitHub) is skipped when gh is installed and signed in.
The screen dismisses with what to do next: "add_project" (no project yet) or "open_agent".
"""

from __future__ import annotations

import logging
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Center, Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.screen import ModalScreen, Screen
from textual.widgets import Static

from pepo.contracts.rpc import OnboardingState, Settings
from pepo.tui.i18n import t
from pepo.tui.screens.forms import FORM_CSS, Choice, FormButton, OptionRows
from pepo.tui.settings import SettingsContext, error_text
from pepo.tui.settings.rows import ROWS_CSS

from . import checklist
from .pages import (
    PAGES_CSS,
    AgentPage,
    IntegrationsPage,
    NotificationsPage,
    SurfacePage,
    ThemePage,
)

log = logging.getLogger("pepo.tui.onboarding")

PAGE_IDS = ("surface", "agent", "theme", "integrations", "notifications")
LAST = len(PAGE_IDS) - 1
GH_PAGE = PAGE_IDS.index("integrations")
FLAGS_ON = {
    "enabled": True,
    "agent_task_complete": True,
    "agent_needs_input": True,
    "terminal_bell": True,
}


class SkipConfirm(ModalScreen[bool]):
    """ "Skip onboarding?" / "It won't take long!" (OnboardingSkipConfirmationDialog.tsx)."""

    DEFAULT_CSS = (
        FORM_CSS
        + """
    SkipConfirm { align: center middle; background: $background 60%; }
    SkipConfirm .form { width: 48; }
    """
    )
    BINDINGS = [Binding("escape", "keep", show=False)]

    def compose(self) -> ComposeResult:
        with Vertical(classes="form"):
            yield Static(t("onb.skip.title"), classes="f-title")
            yield Static(t("onb.skip.description"), classes="f-text")
            with Horizontal(classes="f-row"):
                yield FormButton(t("onb.skip.skip"), classes="-first", id="ob-skip-yes")
                yield FormButton(t("onb.skip.keep"), id="ob-skip-no", main=True)

    def on_mount(self) -> None:
        self.query_one("#ob-skip-no").focus()

    def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        self.dismiss(event.button.id == "ob-skip-yes")

    def action_keep(self) -> None:
        self.dismiss(False)


class OnboardingScreen(Screen[str | None]):
    DEFAULT_CSS = (
        PAGES_CSS
        + ROWS_CSS  # the sound row of page 5 is a settings row
        + """
    OnboardingScreen { background: $pane-main; layout: vertical; }
    OnboardingScreen #ob-wrap { height: 1fr; width: 100%; }
    OnboardingScreen #ob-top, OnboardingScreen #ob-keys { height: 1; background: $pane-bar;
        padding: 0 1; color: $text-muted; width: 100%; }
    OnboardingScreen #ob-main { height: 1fr; padding: 1 4; width: 100; max-width: 100%;
        margin: 1 0; background: $pane-panel; }
    OnboardingScreen #ob-bars { height: 1; margin-bottom: 1; }
    OnboardingScreen .ob-bar { width: 4; height: 1; background: $pane-bar; margin-right: 1; }
    OnboardingScreen .ob-bar.-done { background: $focus-bar; }
    OnboardingScreen #ob-count { width: auto; margin-left: 2; color: $text-muted; }
    OnboardingScreen #ob-title { text-style: bold; height: 1; }
    OnboardingScreen #ob-sub { color: $text-muted; height: auto; margin-bottom: 1; }
    OnboardingScreen #ob-body { height: 1fr; scrollbar-size-vertical: 1; }
    OnboardingScreen #ob-foot { height: 1; margin-top: 1; }
    OnboardingScreen #ob-foot .ob-gap { width: 1fr; height: 1; }
    OnboardingScreen #ob-error { color: $status-failed; height: auto; }
    OnboardingScreen #ob-next { margin-left: 2; }
    """
    )
    BINDINGS = [
        Binding("escape", "skip", show=False),
        Binding("enter", "next", show=False),
    ]

    def __init__(self, host: Any) -> None:
        super().__init__()
        self.host = host
        self.ctx = SettingsContext(host)
        self.index = 0
        self.page: Any = None
        self.skip_gh = False
        self.busy = False
        self.surface_page_surface = "chat"  # what page 1 showed, kept for Back
        self._off: Any = None
        self._gh_known = False

    # ------------------------------------------------------------------ compose

    def compose(self) -> ComposeResult:
        yield Static(
            Text.assemble((" pepo", "bold"), (f"  › {t('onb.title')}", "dim")), id="ob-top"
        )
        with Center(id="ob-wrap"), Vertical(id="ob-main"):  # a card in the middle
            with Horizontal(id="ob-bars"):
                for i in range(len(PAGE_IDS)):
                    yield Static("", classes="ob-bar", id=f"ob-bar-{i}")
                yield Static("", id="ob-count", markup=False)
            yield Static("", id="ob-title", markup=False)
            yield Static("", id="ob-sub", markup=False)
            yield VerticalScroll(id="ob-body")
            yield Static("", id="ob-error", markup=False)
            with Horizontal(id="ob-foot"):
                yield FormButton(t("onb.later"), classes="-first", id="ob-later")
                yield Static("", classes="ob-gap")
                yield FormButton(t("onb.back"), classes="-first", id="ob-back")
                yield FormButton("", id="ob-next", main=True)
        yield Static(t("onb.keys"), id="ob-keys")

    async def on_mount(self) -> None:
        self._off = self.host.add_listener(["settings.changed"], self._on_event)
        try:
            await self.ctx.load()
        except Exception as e:
            self.query_one("#ob-error", Static).update(
                t("settings.load_failed", detail=error_text(e))
            )
        ob = self.ctx.settings.onboarding
        resume = (ob.last_completed_step + 1) if ob is not None else 0
        self.index = max(0, min(LAST, resume))
        self.run_worker(self._look_for_gh(), group="ob-gh-skip")
        await self.show_page()

    def on_unmount(self) -> None:
        if self._off:
            self._off()
            self._off = None

    def _on_event(self, topic: str, data: dict[str, Any]) -> None:
        if data.get("settings"):
            self.ctx.take(data["settings"])
            if isinstance(self.page, AgentPage):
                self.page.on_settings(self.ctx.settings)

    async def _look_for_gh(self) -> None:
        """Page 4 is skipped when gh is installed and signed in (docs/08 section 7)."""
        self.skip_gh = await checklist.gh_status() == "connected"
        self._gh_known = True

    # ------------------------------------------------------------------ pages

    def title_for(self, page_id: str) -> tuple[str, str]:
        if page_id == "agent":
            chat = self.surface_page_surface == "chat"
            return t("onb.agent.title"), t(
                "onb.agent.subtitle.chat" if chat else "onb.agent.subtitle"
            )
        return t(f"onb.{page_id}.title"), t(f"onb.{page_id}.subtitle")

    def make_page(self, page_id: str) -> Any:
        ctx = self.ctx
        return {
            "surface": SurfacePage,
            "agent": AgentPage,
            "theme": ThemePage,
            "integrations": IntegrationsPage,
            "notifications": NotificationsPage,
        }[page_id](ctx)

    async def show_page(self) -> None:
        try:
            await self._show_page()
        except NoMatches:
            if self.is_attached:  # the screen going away mid-draw is no error
                raise

    async def _show_page(self) -> None:
        page_id = PAGE_IDS[self.index]
        body = self.query_one("#ob-body", VerticalScroll)
        await body.remove_children()
        self.page = self.make_page(page_id)
        if isinstance(self.page, SurfacePage):
            self.page.surface = self.surface_page_surface
        await body.mount(self.page)
        title, sub = self.title_for(page_id)
        self.query_one("#ob-title", Static).update(title)
        self.query_one("#ob-sub", Static).update(sub)
        for i in range(len(PAGE_IDS)):
            self.query_one(f"#ob-bar-{i}").set_class(i <= self.index, "-done")
        self.query_one("#ob-count", Static).update(
            t("onb.count", n=self.index + 1, total=len(PAGE_IDS))
        )
        self.query_one("#ob-later").display = self.index < LAST
        self.query_one("#ob-back").display = self.index > 0
        self.query_one("#ob-next", FormButton).set_label(self.primary_label(), "Enter")
        self.query_one("#ob-error", Static).update("")
        self.call_after_refresh(self._focus_page)

    def primary_label(self) -> str:
        if self.index == LAST and not self.host.state.projects:
            return t("onb.add_first_project")
        return t("onb.continue")

    def _focus_page(self) -> None:
        """The first list or choice on the page, so ↑↓ work at once; a page with only buttons
        keeps no focus, so Enter is Continue there (a focused button would take it)."""
        from textual.widgets import Input

        for widget in self.page.query("*"):
            if isinstance(widget, OptionRows | Choice | Input) and widget.display:
                widget.focus()
                return

    # ------------------------------------------------------------------ saving

    def onboarding_with(self, **changes: Any) -> dict[str, Any]:
        ob = self.ctx.settings.onboarding or OnboardingState()
        data = ob.model_dump(mode="json")
        checklist_changes = changes.pop("checklist", None)
        data.update(changes)
        if checklist_changes:
            data["checklist"] = {**data["checklist"], **checklist_changes}
        return data

    async def save_page_choices(self, index: int) -> None:
        """What the page at `index` shows, into settings (docs/08 section 7, the table)."""
        page_id = PAGE_IDS[index]
        s: Settings = self.ctx.settings
        changes: dict[str, Any] = {}
        if page_id == "agent" and isinstance(self.page, AgentPage):
            # the Chat UI choice saves with the default agent (use-onboarding-flow-persistence.ts)
            surface = self.surface_page_surface
            if surface != s.agent_default_surface:
                changes["agent_default_surface"] = surface
            changes["default_agent"] = self.page.selected or "blank"
            if self.page.yolo_touched:  # only when touched
                changes["agent_permission_default"] = "full-access" if self.page.yolo else "own"
        if page_id == "notifications":
            changes["notifications"] = {**s.notifications.model_dump(), **FLAGS_ON}
            # the person went through this page: checklist step 1 is theirs now
            changes["onboarding"] = self.onboarding_with(checklist={"notifications_done": True})
        if changes:
            await self.ctx.update(changes)

    async def persist_progress(self, last: int) -> None:
        await self.ctx.update({"onboarding": self.onboarding_with(last_completed_step=last)})

    async def close_with(self, outcome: str) -> bool:
        data = self.onboarding_with(
            closed_at=self.host.now(),
            outcome=outcome,
            last_completed_step=LAST if outcome == "completed" else -1,
            checklist={"dismissed": outcome == "dismissed"},
        )
        try:
            await self.ctx.update({"onboarding": data})
        except Exception as e:
            self.query_one("#ob-error", Static).update(t("onb.save_failed", detail=error_text(e)))
            return False
        return True

    # ------------------------------------------------------------------ actions

    def remember_surface(self) -> None:
        if isinstance(self.page, SurfacePage):
            self.surface_page_surface = self.page.surface

    async def go(self, delta: int) -> int:
        """The page index after a step, with page 4 skipped when it is not needed."""
        if not self._gh_known:
            await self._gh_wait()
        i = self.index + delta
        if i == GH_PAGE and self.skip_gh:
            i += delta
        return max(0, min(LAST, i))

    async def _gh_wait(self) -> None:
        import asyncio

        for _ in range(100):
            if self._gh_known:
                return
            await asyncio.sleep(0.05)

    async def action_next(self) -> None:
        if self.busy:
            return
        self.busy = True
        try:
            self.remember_surface()
            await self.save_page_choices(self.index)
            if self.index == LAST:
                await self.persist_progress(LAST)
                if await self.close_with("completed"):
                    self.finish("completed")
                return
            nxt = await self.go(1)
            await self.persist_progress(nxt - 1)  # a skipped page counts as done
            self.index = nxt
            await self.show_page()
        except Exception as e:
            log.info("onboarding step failed: %s", e)
            self.query_one("#ob-error", Static).update(t("onb.save_failed", detail=error_text(e)))
        finally:
            self.busy = False

    async def action_back(self) -> None:
        if self.busy or self.index == 0:
            return
        self.remember_surface()
        self.index = await self.go(-1)
        await self.show_page()

    async def action_later(self) -> None:
        """Set up later: keep what the page shows, record "completed" (orca setUpLater)."""
        if self.busy or self.index == LAST:
            return
        self.busy = True
        try:
            self.remember_surface()
            if PAGE_IDS[self.index] in ("surface", "agent"):
                await self.save_surface_and_agent()
            if await self.close_with("completed"):
                self.finish("completed")
        except Exception as e:
            self.query_one("#ob-error", Static).update(t("onb.save_failed", detail=error_text(e)))
        finally:
            self.busy = False

    async def save_surface_and_agent(self) -> None:
        """orca prepareSkippedOnboardingPreferences: the Chat/Terminal pick, and on the agent page
        the agent (an unvisited agent choice is not replaced)."""
        s = self.ctx.settings
        changes: dict[str, Any] = {}
        if self.surface_page_surface != s.agent_default_surface:
            changes["agent_default_surface"] = self.surface_page_surface
        if isinstance(self.page, AgentPage):
            changes["default_agent"] = self.page.selected or "blank"
            if self.page.yolo_touched:
                changes["agent_permission_default"] = "full-access" if self.page.yolo else "own"
        if changes:
            await self.ctx.update(changes)

    def action_skip(self) -> None:
        if self.busy:
            return

        def answered(skip: bool | None) -> None:
            if skip:
                self.run_worker(self._dismiss(), group="ob-dismiss")

        self.app.push_screen(SkipConfirm(), answered)

    async def _dismiss(self) -> None:
        if await self.close_with("dismissed"):
            self.finish("dismissed")

    def finish(self, outcome: str) -> None:
        """Close the screen; the shell does what comes next."""
        if outcome == "completed":
            self.dismiss("add_project" if not self.host.state.projects else "open_agent")
        else:
            self.dismiss(None)

    async def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        bid = event.button.id
        if bid == "ob-later":
            event.stop()
            await self.action_later()
        elif bid == "ob-back":
            event.stop()
            await self.action_back()
        elif bid == "ob-next":
            event.stop()
            await self.action_next()
