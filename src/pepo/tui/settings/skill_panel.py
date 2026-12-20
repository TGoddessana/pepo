"""A skill's install state per agent, with Install / Update / "Replace with pepo's" / Re-check
(docs/08 section 4: "Orchestration skill", "pepo skill for agents"). orca: AgentSkillSetupPanel
(tmp/orca/src/renderer/src/components/skills/setup/AgentSkillSetupPanel.tsx:59-172, buttons
L120-170), the state words SkillFreshnessStatusPill.tsx:27-77, bundled-skill-setup-copy for
"Needs attention · A different skill already uses this name".

State comes from skills.list (Skill.state per agent: installed / missing / outdated / other);
the buttons call skills.install, which writes into the user's own agent folders and is a person's
call, so only this app can press them.

skill_badge(ctx, name) is the pill for the section's row in the menu (orca SettingsSidebar.tsx:
72-81, 206-218): "Update available" when an agent's copy is outdated, "Review skill" when a
different skill uses the name, nothing for "not installed". The integrator hooks it up:
SectionSpec(..., badge=lambda ctx: skill_badge(ctx, "pepo-orchestration")).
"""

from __future__ import annotations

import logging
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Static

from pepo.tui.i18n import t
from pepo.tui.screens.forms import FormButton
from pepo.tui.theme import TOKENS

from . import SettingsContext, error_text

log = logging.getLogger("pepo.tui.settings")

AGENTS = ("claude", "codex")  # pepo.skills.library.AGENT_SKILL_DIRS
# theme tokens, not ANSI names: "yellow" cannot be read on a light background
STATE_STYLE = {
    "installed": TOKENS["status-working"],
    "missing": TOKENS["section-label"],
    "outdated": TOKENS["status-needs"],
    "other": TOKENS["status-needs"],
}


def skill_badge(ctx: SettingsContext, name: str) -> str | None:
    """The menu pill for a skill, from what the app last read (Shell.skills)."""
    states = (getattr(ctx.host, "shell", None) and ctx.host.shell.skills.get(name)) or {}
    if "other" in states.values():
        return t("skill.badge.review")
    if "outdated" in states.values():
        return t("skill.badge.update")
    return None


def folder_for(skill: str, agent: str) -> str:
    """Where Install writes for this agent, with ~ for the home folder."""
    import os

    from pepo.contracts.paths import PepoPaths
    from pepo.skills import library

    path = str(library.agent_dir(PepoPaths.from_env(), agent) / skill)
    home = os.path.expanduser("~")
    return "~" + path[len(home) :] if path.startswith(home + os.sep) else path


def backup_folder() -> str:
    import os

    from pepo.contracts.paths import PepoPaths
    from pepo.skills import library

    path = str(library.backup_dir(PepoPaths.from_env()))
    home = os.path.expanduser("~")
    return "~" + path[len(home) :] if path.startswith(home + os.sep) else path


def button_for(state: str | None) -> tuple[str, bool] | None:
    """(label, replace) of the one button a state offers; None when nothing is to do."""
    if state == "missing":
        return t("skill.install"), False
    if state == "outdated":
        return t("skill.update"), False
    if state == "other":
        return t("skill.replace"), True
    return None


async def read_states(ctx: SettingsContext) -> dict[str, dict[str, str]]:
    """skills.list as name -> {agent: state}."""
    res = await ctx.call("skills.list")
    return {s["name"]: dict(s.get("state") or {}) for s in res.get("skills", [])}


async def install(ctx: SettingsContext, names: list[str], agent: str, replace: bool) -> None:
    await ctx.call("skills.install", {"names": names, "agents": [agent], "replace": replace})
    shell = getattr(ctx.host, "shell", None)
    if shell is not None:
        await shell.refresh_skills()


class AgentSkillRow(Vertical):
    """One agent of one skill: its state, the one button it needs, the folder it writes."""

    def __init__(self, panel: SkillPanel, agent: str, **kw: Any) -> None:
        super().__init__(classes="sk-agent", **kw)
        self.panel = panel
        self.agent = agent
        self.state: str | None = None

    def compose(self) -> ComposeResult:
        with Horizontal(classes="sk-line"):
            yield Static(t(f"skill.agent.{self.agent}"), classes="sk-name")
            yield Static(t("skill.state.checking"), classes="sk-state", markup=False)
            yield FormButton("", classes="sk-do")
        yield Static("", classes="sk-where", markup=False)

    def show(self, state: str | None, busy: bool = False) -> None:
        self.state = state
        word = (
            t("skill.state.failed")
            if state is None
            else t("skill.installing")
            if busy
            else t(f"skill.state.{state}")
        )
        self.query_one(".sk-state", Static).update(Text(word, style=STATE_STYLE.get(state or "")))
        button = button_for(state)
        do = self.query_one(".sk-do", FormButton)
        do.display = button is not None
        do.disabled = busy
        if button:
            do.set_label(button[0])
        where = ""
        if button:
            where = t("skill.writes", folder=folder_for(self.panel.skill, self.agent))
            if button[1]:
                where += "  " + t("skill.replace_hint", folder=backup_folder())
        self.query_one(".sk-where", Static).update(where)


class SkillPanel(Vertical):
    DEFAULT_CSS = """
    SkillPanel { height: auto; margin-top: 1; }
    SkillPanel .sk-line { height: 1; margin-top: 1; }
    SkillPanel .sk-title { text-style: bold; height: 1; }
    SkillPanel .sk-desc { color: $text-muted; height: auto; }
    SkillPanel .sk-agent { height: auto; }
    SkillPanel .sk-name { width: 16; height: 1; }
    SkillPanel .sk-state { width: 1fr; height: 1; }
    SkillPanel .sk-where { color: $text-muted; height: auto; }
    SkillPanel .sk-error { color: $status-failed; height: auto; }
    SkillPanel .sk-recheck { margin-top: 1; }
    """

    def __init__(
        self,
        ctx: SettingsContext,
        skill: str,
        title: str,
        description: str,
        agents: tuple[str, ...] = AGENTS,
        **kw: Any,
    ):
        super().__init__(**kw)
        self.ctx = ctx
        self.skill = skill
        self.title = title
        self.description = description
        self.agents = agents
        self.states: dict[str, str] | None = None

    def compose(self) -> ComposeResult:
        yield Static(self.title, classes="sk-title", markup=False)
        yield Static(self.description, classes="sk-desc", markup=False)
        for agent in self.agents:
            yield AgentSkillRow(self, agent, id=f"sk-{self.skill}-{agent}")
        yield FormButton(t("skill.recheck"), classes="sk-recheck -first")
        yield Static("", classes="sk-error", markup=False)

    def on_mount(self) -> None:
        self.run_worker(self.check(), group=f"skill-{self.skill}", exclusive=True)

    async def check(self) -> None:
        try:
            self.states = (await read_states(self.ctx)).get(self.skill, {})
        except Exception as e:
            self.states = None
            self._draw(error=e)
            return
        self._draw()

    def _draw(self, error: BaseException | None = None, busy: str | None = None) -> None:
        if not self.is_attached:
            return
        for row in self.query(AgentSkillRow):
            state = None if self.states is None else self.states.get(row.agent, "missing")
            row.show(state, busy=busy == row.agent)
        self.query_one(".sk-error", Static).update(
            t("skill.failed", detail=error_text(error)) if error else ""
        )
        shell = getattr(self.ctx.host, "shell", None)
        if shell is not None and self.states is not None:
            shell.skills[self.skill] = dict(self.states)
            try:
                self.screen.rebuild()  # the menu badge  # type: ignore[attr-defined]
            except Exception:
                pass

    async def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        button = event.button
        if button.has_class("sk-recheck"):
            await self.check()
            return
        row = next((r for r in self.query(AgentSkillRow) if button in r.query(FormButton)), None)
        if row is None:
            return
        todo = button_for(row.state)
        if todo is None:
            return
        self._draw(busy=row.agent)
        try:
            await install(self.ctx, [self.skill], row.agent, todo[1])
        except Exception as e:
            log.info("skills.install %s failed: %s", self.skill, e)
            await self.check()
            self._draw(error=e)
            return
        await self.check()
