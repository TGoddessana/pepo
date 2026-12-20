"""The "Getting started" window (docs/08 section 8): the seven steps on the left, the open one on
the right with what it does. It opens at the first step not done (orca SetupGuideModal.tsx:130-
190). The cells for steps 1 and 2 are the onboarding pages (pages.py); step 3 installs skills;
step 4 shows GitHub and Linear; 5 saves a setup script into a project (project.update); 6 and 7
open Add project and New workspace.
"""

from __future__ import annotations

import logging
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from pepo.tui import glyphs
from pepo.tui.i18n import t
from pepo.tui.screens.forms import FORM_CSS, Choice, FormButton
from pepo.tui.settings import SettingsContext, error_text
from pepo.tui.settings.rows import ROWS_CSS
from pepo.tui.settings.skill_panel import STATE_STYLE

from .checklist import (
    SKILLS,
    STEPS,
    committed_hooks,
    mark_notifications_done,
    project_setup_script,
    skill_agent,
)
from .pages import PAGES_CSS, AgentPage, IntegrationsPage, NotificationsPage

log = logging.getLogger("pepo.tui.onboarding")

SKILL_LABEL = {"pepo-orchestration": "check.skill.orchestration", "pepo-cli": "check.skill.cli"}


def mark(done: bool) -> str:
    return glyphs.g(glyphs.CHECK if done else glyphs.RING)


class GettingStartedScreen(ModalScreen[None]):
    DEFAULT_CSS = (
        FORM_CSS
        + PAGES_CSS
        + ROWS_CSS
        + """
    GettingStartedScreen { align: center middle; background: $background 60%; }
    GettingStartedScreen .form { width: 104; height: 90%; }
    GettingStartedScreen #gs-top { height: 1; }
    GettingStartedScreen #gs-hide { margin-left: 0; }
    GettingStartedScreen #gs-cols { height: 1fr; margin-top: 1; }
    GettingStartedScreen #gs-list { width: 38; height: 1fr; border: none; background: $pane-panel;
        padding: 0; }
    GettingStartedScreen #gs-list:focus { border: none; }
    GettingStartedScreen #gs-list > .option-list--option-highlighted { background: $pane-row-focus; }
    GettingStartedScreen #gs-panel { width: 1fr; padding: 0 2; scrollbar-size-vertical: 1; }
    GettingStartedScreen .gs-name { text-style: bold; height: 1; }
    GettingStartedScreen .gs-desc { color: $text-muted; height: auto; margin-bottom: 1; }
    GettingStartedScreen .gs-done { color: $status-working; height: 1; }
    GettingStartedScreen Input { margin-top: 1; }
    """
    )
    BINDINGS = [Binding("escape", "close", show=False)]

    def __init__(self, host: Any, step: str | None = None) -> None:
        super().__init__()
        self.host = host
        self.shell = host.shell
        self.ctx = SettingsContext(host)
        self.step = step
        self.current: str | None = None
        self._off: Any = None
        self._projects: list[Any] = []
        self.project_id: str | None = None

    # ------------------------------------------------------------------ compose

    def compose(self) -> ComposeResult:
        with Vertical(classes="form"):
            with Horizontal(id="gs-top"):
                yield Static(
                    Text(t("check.getting_started"), style="bold"), classes="f-title", markup=False
                )
                yield FormButton(t("check.hide"), id="gs-hide")
            yield Static(t("check.description"), classes="f-dim", markup=False)
            with Horizontal(id="gs-cols"):
                yield OptionList(id="gs-list")
                yield VerticalScroll(id="gs-panel")

    async def on_mount(self) -> None:
        self._off = self.host.add_listener(["settings.changed"], self._on_event)
        try:
            await self.ctx.load()
        except Exception:
            log.info("settings.get failed in Getting started", exc_info=True)
        self.draw_list()
        first = self.step or self.shell.checklist.first_open()
        self.query_one("#gs-list", OptionList).focus()
        await self.open_step(first)
        self.run_worker(self.recheck(), group="gs-recheck")

    def on_unmount(self) -> None:
        if self._off:
            self._off()

    async def _on_event(self, topic: str, data: dict[str, Any]) -> None:
        if data.get("settings"):
            self.ctx.take(data["settings"])
            self.draw_list()

    async def recheck(self) -> None:
        """Ask gh, the connectors and the skill folders again, then redraw."""
        await self.shell.checklist.refresh_remote()
        await self.shell.refresh_skills()
        self.draw_list()
        if self.current in ("task-sources", "agent-capabilities"):
            await self.open_step(self.current)

    # ------------------------------------------------------------------ the list

    def draw_list(self) -> None:
        if not self.is_attached:
            return
        done = self.shell.checklist.done()
        lst = self.query_one("#gs-list", OptionList)
        keep = self.current
        lst.clear_options()
        part = None
        for step in STEPS:
            if step.part != part:
                part = step.part
                head = Text(f" {t(f'check.part.{part}')}", style="bold dim")
                lst.add_option(Option(head, id=f"part:{part}", disabled=True))
            label = Text(f"  {mark(done[step.id])} {t(f'check.{step.id}.name')}")
            if done[step.id]:
                label.stylize("dim")
            lst.add_option(Option(label, id=step.id))
        if keep:
            try:
                lst.highlighted = lst.get_option_index(keep)
            except Exception:
                pass
        self.query_one("#gs-hide").display = not (
            self.ctx.settings.onboarding and self.ctx.settings.onboarding.checklist.sidebar_hidden
        )

    async def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        if event.option_list.id != "gs-list":  # a list inside a step (the sounds)
            return
        sid = event.option.id
        if sid and not sid.startswith("part:") and sid != self.current:
            await self.open_step(sid)

    # ------------------------------------------------------------------ a step

    async def open_step(self, step_id: str) -> None:
        try:
            await self._open_step(step_id)
        except NoMatches:
            if self.is_attached:  # the window closing mid-draw is no error
                raise

    async def _open_step(self, step_id: str) -> None:
        self.current = step_id
        panel = self.query_one("#gs-panel", VerticalScroll)
        await panel.remove_children()
        lst = self.query_one("#gs-list", OptionList)
        try:
            idx = lst.get_option_index(step_id)
            if lst.highlighted != idx:
                lst.highlighted = idx
        except Exception:
            pass
        done = self.shell.checklist.done()[step_id]
        widgets: list[Any] = [
            Static(t(f"check.{step_id}.name"), classes="gs-name", markup=False),
            Static(t(f"check.{step_id}.description"), classes="gs-desc", markup=False),
        ]
        if done:
            widgets.append(Static(f"{mark(True)} {t('check.done')}", classes="gs-done"))
        await panel.mount(*widgets)
        build = getattr(self, f"_step_{step_id.replace('-', '_')}")
        await panel.mount(*await build())

    async def _step_notifications(self) -> list[Any]:
        out: list[Any] = []
        if self.shell.checklist.done()["notifications"]:
            out.append(Static(t("check.notifications.on"), classes="ob-dim"))
        else:
            out.append(
                FormButton(t("check.notifications.action"), classes="-first", id="gs-notify")
            )
        out.append(NotificationsPage(self.ctx))
        return out

    async def _step_default_agent(self) -> list[Any]:
        return [AgentPage(self.ctx, autosave=True)]

    async def _step_agent_capabilities(self) -> list[Any]:
        agent = skill_agent(self.ctx.settings)
        states = {n: self.shell.skills.get(n, {}).get(agent, "missing") for n in SKILLS}
        out: list[Any] = [
            Static(
                t("check.skill.for_agent", agent=t(f"skill.agent.{agent}")),
                classes="ob-dim",
                markup=False,
            )
        ]
        for name in SKILLS:
            state = states[name]
            word = Text(t(f"skill.state.{state}"), style=STATE_STYLE[state])
            out.append(
                Horizontal(
                    Static(t(SKILL_LABEL[name]), classes="ob-grow"),
                    Static(word, classes="ob-grow"),
                    classes="ob-row",
                )
            )
        buttons: list[Any] = []
        if any(s in ("missing", "outdated") for s in states.values()):
            buttons.append(FormButton(t("check.skill.install"), classes="-first", id="gs-skills"))
        if any(s == "other" for s in states.values()):
            buttons.append(FormButton(t("skill.replace"), id="gs-skills-replace"))
        buttons.append(FormButton(t("check.recheck"), id="gs-recheck"))
        buttons[0].add_class("-first")
        out.append(Horizontal(*buttons, classes="ob-buttons"))
        out.append(Static("", id="gs-error", classes="ob-error", markup=False))
        return out

    async def _step_task_sources(self) -> list[Any]:
        c = self.shell.checklist
        gh = {
            "connected": t("check.integrations.connected"),
            "not_installed": t("check.integrations.not_installed"),
            "sign_in_needed": t("check.integrations.sign_in_needed"),
            "checking": t("check.integrations.checking"),
        }[c.gh]
        linear = t(
            "check.integrations.connected" if c.linear else "check.integrations.not_connected"
        )
        return [
            Static(f"{t('check.integrations.github')}: {gh}", classes="ob-dim", markup=False),
            Static(f"{t('check.integrations.linear')}: {linear}", classes="ob-dim", markup=False),
            IntegrationsPage(self.ctx),
            FormButton(t("check.integrations.open"), classes="-first", id="gs-integrations"),
        ]

    async def _step_setup_script(self) -> list[Any]:
        self._projects = list(self.host.state.sorted_projects())
        if not self._projects:
            return [
                Static(t("check.setup.no_project"), classes="ob-warn", markup=False),
                FormButton(t("check.repos.add"), classes="-first", id="gs-add-project"),
            ]
        if self.project_id not in {p.id for p in self._projects}:
            self.project_id = self._projects[0].id
        project = next(p for p in self._projects if p.id == self.project_id)
        out: list[Any] = []
        if len(self._projects) > 1:
            out.append(
                Choice(
                    [(p.display_name or p.name, p.id) for p in self._projects],
                    value=self.project_id,
                    id="gs-project",
                )
            )
        else:
            out.append(
                Static(
                    t("check.setup.project", project=project.display_name or project.name),
                    classes="ob-dim",
                    markup=False,
                )
            )
        have = project_setup_script(project)
        out.append(Static(t("check.setup.label"), classes="ob-label"))
        out.append(Input(value=have or t("check.setup.placeholder"), id="gs-script"))
        out.append(
            Horizontal(
                FormButton(t("check.setup.save"), classes="-first", id="gs-save-script"),
                FormButton(t("check.setup.view"), id="gs-view-project"),
                classes="ob-buttons",
            )
        )
        out.append(Static("", id="gs-script-note", classes="ob-dim", markup=False))
        return out

    async def _step_add_two_repos(self) -> list[Any]:
        n = len(self.host.state.projects)
        return [
            Static(t("check.repos.have", n=min(n, 2)), classes="ob-dim", markup=False),
            FormButton(t("check.repos.add"), classes="-first", id="gs-add-project"),
        ]

    async def _step_two_worktrees(self) -> list[Any]:
        n = sum(1 for w in self.host.state.worktrees.values() if not w.is_main)
        return [
            Static(t("check.try.have", n=n), classes="ob-dim", markup=False),
            FormButton(t("check.try.button"), classes="-first", id="gs-try"),
        ]

    # ------------------------------------------------------------------ actions

    def on_choice_changed(self, event: Choice.Changed) -> None:
        if event.choice.id == "gs-project":
            event.stop()
            self.project_id = event.choice.value
            self.run_worker(self.open_step("setup-script"), group="gs-step", exclusive=True)

    async def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        bid = event.button.id
        if bid is None:
            return
        handler = {
            "gs-hide": self._hide,
            "gs-notify": self._turn_on_notifications,
            "gs-skills": lambda: self._install_skills(False),
            "gs-skills-replace": lambda: self._install_skills(True),
            "gs-recheck": self.recheck,
            "gs-integrations": self._open_integrations,
            "gs-save-script": self._save_script,
            "gs-view-project": self._view_project,
            "gs-add-project": self._add_project,
            "gs-try": self._try_it,
        }.get(bid)
        if handler is None:
            return  # a page's own button
        event.stop()
        await handler()

    async def _hide(self) -> None:
        await self.shell.hide_checklist()
        self.dismiss(None)

    async def _turn_on_notifications(self) -> None:
        from pepo.tui.onboarding import FLAGS_ON

        s = self.ctx.settings
        await self.ctx.update({"notifications": {**s.notifications.model_dump(), **FLAGS_ON}})
        await mark_notifications_done(self.ctx)
        await self.after_change()

    async def _install_skills(self, replace: bool) -> None:
        from pepo.tui.settings.skill_panel import install

        agent = skill_agent(self.ctx.settings)
        wanted = [
            n
            for n in SKILLS
            if (self.shell.skills.get(n, {}).get(agent) == "other") == replace
            and self.shell.skills.get(n, {}).get(agent) != "installed"
        ]
        try:
            await install(self.ctx, wanted or list(SKILLS), agent, replace)
        except Exception as e:
            await self.open_step("agent-capabilities")
            self.query_one("#gs-error", Static).update(t("skill.failed", detail=error_text(e)))
            return
        await self.after_change()

    async def after_change(self) -> None:
        self.draw_list()
        await self.shell.checklist_changed()
        if self.current:
            await self.open_step(self.current)

    async def _open_integrations(self) -> None:
        from pepo.tui.settings.screen import open_settings

        self.dismiss(None)
        open_settings(self.host, "integrations")

    async def _save_script(self) -> None:
        note = self.query_one("#gs-script-note", Static)
        project = next((p for p in self._projects if p.id == self.project_id), None)
        if project is None:
            return
        text = self.query_one("#gs-script", Input).value.strip()
        from pepo.contracts.rpc import ProjectHookSettings

        current = dict(project.hook_settings or {})
        current["setup_script"] = text
        if text and not current.get("command_source", "").startswith(("local", "run")):
            # a checkout with its own pepo.yaml / orca.yaml hooks keeps them (run both); only a
            # checkout without any runs this one by itself ("local-only" would silence the
            # committed setup and archive, docs/08 section 4)
            current["command_source"] = (
                "run-both" if committed_hooks(project.path) else "local-only"
            )
        hooks = ProjectHookSettings.model_validate(current).model_dump()
        try:
            res = await self.host.client.call(
                "project.update", {"project_id": project.id, "hook_settings": hooks}
            )
        except Exception as e:
            note.update(t("settings.update_failed", detail=error_text(e)))
            return
        self.host.state.apply_event("project.changed", 0, {"project": res})
        note.update(t("check.setup.saved", project=project.display_name or project.name))
        await self.shell.checklist_changed()
        self.draw_list()

    async def _view_project(self) -> None:
        from pepo.tui.settings import all_sections
        from pepo.tui.settings.screen import open_settings

        ctx = SettingsContext(self.host)
        want = self.project_id or ""
        spec = next(
            (s for s in all_sections(ctx) if s.group == "projects" and want and want in s.id), None
        )
        self.dismiss(None)
        open_settings(self.host, spec.id if spec else None)

    async def _add_project(self) -> None:
        self.dismiss(None)
        self.host.action_add_project()

    async def _try_it(self) -> None:
        self.dismiss(None)
        self.host.action_new_workspace()

    def action_close(self) -> None:
        self.dismiss(None)
