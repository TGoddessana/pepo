"""Settings > Orchestration (docs/08 section 4, AI Capabilities). orca: OrchestrationPane.tsx:98-180,
OrchestrationHostWorkerSettings.tsx:46-104. Words for the worker settings are the ones the
orchestration window used (en.d/orchestration.json, orca's)."""

from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.widgets import Static

from pepo.tui.i18n import t
from pepo.tui.settings import SearchEntry, SectionSpec, SettingsContext, register_section
from pepo.tui.settings.agent_rows import BelowChoiceRow, NumberRow
from pepo.tui.settings.rows import Group, SectionBody, ToggleRow
from pepo.tui.settings.skill_panel import SkillPanel

PERMISSIONS = ("full-access", "auto", "accept-edits", "ask", "own")
SWITCHES = (
    ("coordinator_approvals", "approvals"),
    ("worker_auto_close", "auto_close"),
    ("resume_work_on_restart", "resume"),
)


USAGE = (
    "handoff",
    "worktree",
    "sequence",
    "parallel",
    "prs",
)  # orca orchestration-usage-examples.ts
SKILL = "pepo-orchestration"


class OrchestrationSection(SectionBody):
    def compose_rows(self) -> ComposeResult:
        yield SkillPanel(
            self.ctx, SKILL, t("orch2.skill.title"), t("orch2.skill.description")
        )  # orca OrchestrationPane.tsx:98-180
        yield Group("WORKERS")
        yield BelowChoiceRow(  # five options: under the title, so the title is not cut
            "worker_permission",
            t("orch.settings.permission.title"),
            [(t(f"orch.settings.permission.{p}"), p) for p in PERMISSIONS],
            t("orch.settings.permission.description"),
            ctx=self.ctx,
        )
        yield NumberRow(
            "nested_worker_max_depth",
            t("orch2.depth.title"),
            1,
            10,
            t("orch2.depth.description"),
            ctx=self.ctx,
        )
        for key, word in SWITCHES:
            yield ToggleRow(
                key,
                t(f"orch.settings.{word}.title"),
                t(f"orch.settings.{word}.description"),
                ctx=self.ctx,
            )
        yield Group(t("orch2.usage.heading"))
        yield Static(t("orch2.usage.description"), classes="s-desc", markup=False)
        for name in USAGE:
            yield UsageExample(name)


class UsageExample(Static):
    """One example: its title, what it does, and the sentence to say to a coordinator."""

    DEFAULT_CSS = "UsageExample { height: auto; margin-top: 1; }"

    def __init__(self, name: str) -> None:
        text = Text()
        text.append(t(f"orch2.usage.{name}.title"), style="bold")
        text.append("\n" + t(f"orch2.usage.{name}.summary"), style="dim")
        text.append("\n" + t(f"orch2.usage.{name}.prompt"))
        super().__init__(text)


def make(ctx: SettingsContext) -> OrchestrationSection:
    return OrchestrationSection(
        ctx, "Orchestration", "Coordinate multiple coding agents through pepo."
    )


def register() -> None:
    register_section(
        SectionSpec(
            "orchestration",
            "ai",
            "Orchestration",
            "Coordinate multiple coding agents through pepo.",
            order=40,
            factory=make,
            search=tuple(
                SearchEntry(t(f"orch.settings.{w}.title"), t(f"orch.settings.{w}.description"))
                for w in ("permission", "approvals", "auto_close", "resume")
            )
            + (
                SearchEntry(
                    t("orch2.skill.title"), t("orch2.skill.description"), ("skill", "install")
                ),
                SearchEntry(
                    t("orch2.depth.title"),
                    t("orch2.depth.description"),
                    ("nested", "worker", "dispatch", "child agents"),
                ),
                SearchEntry(
                    t("orch2.usage.heading").capitalize(),
                    t("orch2.usage.description"),
                    ("examples", "handoff"),
                ),
            ),
        )
    )
