"""The setup checklist (docs/08 section 8): seven steps in two parts, what counts as done, and the
state it reads. orca: tmp/orca/src/shared/feature-education/explore/feature-wall-setup-steps.ts:
25-79 (words), SetupGuideModal.tsx (the "Getting started" window). orca's eighth step, "Use
Orca's browser", has no pepo counterpart, so there are seven.

Done is read from what the TUI already has (settings, projects, worktrees, skills.list) and two
checks it makes itself: is gh signed in, is a Linear connector up. Nothing here is stored: the
checklist is true or not by looking.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any

from pepo.contracts.rpc import Settings
from pepo.skills.library import AGENT_SKILL_DIRS

log = logging.getLogger("pepo.tui.checklist")

SKILLS = ("pepo-orchestration", "pepo-cli")  # check.skill.orchestration / check.skill.cli


@dataclass(frozen=True)
class Step:
    id: str
    part: str  # "setup" | "milestones"


STEPS: tuple[Step, ...] = (
    Step("notifications", "setup"),
    Step("default-agent", "setup"),
    Step("agent-capabilities", "setup"),
    Step("task-sources", "setup"),
    Step("setup-script", "setup"),
    Step("add-two-repos", "setup"),
    Step("two-worktrees", "milestones"),
)
STEP_IDS = tuple(s.id for s in STEPS)


async def gh_status() -> str:
    """ "connected" | "not_installed" | "sign_in_needed": `gh auth status` (the binary is
    PEPO_GH_BIN, as for the GitHub connector). Tests replace this function."""
    binary = os.environ.get("PEPO_GH_BIN") or "gh"
    if shutil.which(binary) is None:
        return "not_installed"
    try:
        proc = await asyncio.create_subprocess_exec(
            binary,
            "auth",
            "status",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), 8)
    except (OSError, TimeoutError):
        return "sign_in_needed"
    return "connected" if proc.returncode == 0 else "sign_in_needed"


def skill_agent(settings: Settings) -> str:
    """The agent the skills are for: the default agent when pepo installs skills for it, else
    Claude Code (what "Auto" finds first)."""
    return settings.default_agent if settings.default_agent in AGENT_SKILL_DIRS else "claude"


def project_setup_script(project: Any) -> str:
    """The setup script a project has: its own setting, else pepo.yaml / orca.yaml in its
    checkout (the same files the daemon runs, pepo.workspace.hooks)."""
    local = (project.hook_settings or {}).get("setup_script") or ""
    if local.strip():
        return local.strip()
    try:
        from pepo.workspace.hooks import load_hooks

        hooks = load_hooks(project.path)
    except Exception:
        return ""
    return (hooks.setup or "") if hooks else ""


def committed_hooks(checkout: str) -> bool:
    """The checkout has a pepo.yaml / orca.yaml with a setup or archive script."""
    try:
        from pepo.workspace.hooks import load_hooks

        hooks = load_hooks(checkout)
    except Exception:
        return False
    return bool(hooks and (hooks.setup or hooks.archive))


async def mark_notifications_done(ctx: Any) -> None:
    """The person turned notifications on or sent a test: step 1 is done from now on (orca ticks
    it from an interaction, "desktop notifications enabled or tested", tmp/orca/src/shared/
    feature-education/interactions/feature-interaction-catalog.ts:143). Nothing is written for
    someone who never saw onboarding (that would count as seen) or on a daemon that has no
    onboarding state."""
    shell = ctx.host.shell
    ob = ctx.settings.onboarding
    if ob is None or shell.daemon_old or ob.checklist.notifications_done:
        return
    data = ob.model_dump(mode="json")
    data["checklist"]["notifications_done"] = True
    try:
        await ctx.update({"onboarding": data})
    except Exception:
        log.info("could not remember the notifications step", exc_info=True)


class Checklist:
    """What the app knows about the steps. refresh_remote() asks gh and the connectors;
    done() reads everything else at the moment it is asked."""

    def __init__(self, shell: Any) -> None:
        self.shell = shell
        self.gh = "checking"
        self.linear = False

    @property
    def app(self) -> Any:
        return self.shell.app

    async def refresh_remote(self) -> None:
        self.gh = await gh_status()
        self.linear = False
        try:
            res = await self.app.client.call("connectors.list", {})
        except Exception:
            return  # no daemon or no connectors: Linear is not up
        self.linear = any(
            s.get("kind") == "linear" and s.get("state") == "connected"
            for s in res.get("statuses", [])
        )

    def done(self) -> dict[str, bool]:
        settings: Settings = self.shell.settings or Settings()
        state = self.app.state
        n = settings.notifications
        projects = list(state.projects.values())
        skills = self.shell.skills
        agent = skill_agent(settings)
        ob = settings.onboarding
        return {
            # on AND the person did it (a fresh install has the defaults on and nothing done)
            "notifications": bool(ob and ob.checklist.notifications_done)
            and n.enabled
            and n.agent_task_complete,
            "default-agent": settings.default_agent is not None,
            "agent-capabilities": all(skills.get(s, {}).get(agent) == "installed" for s in SKILLS),
            "task-sources": self.gh == "connected" or self.linear,
            "setup-script": any(project_setup_script(p) for p in projects),
            "add-two-repos": len(projects) >= 2,
            "two-worktrees": any(
                not w.is_main and w.archived_at is None for w in state.worktrees.values()
            ),
        }

    def count(self) -> tuple[int, int]:
        d = self.done()
        return sum(d.values()), len(STEPS)

    def first_open(self) -> str:
        """The first step not done, Setup before Milestones (SetupGuideModal)."""
        d = self.done()
        return next((s.id for s in STEPS if not d[s.id]), STEPS[0].id)

    def all_done(self) -> bool:
        return all(self.done().values())

    def shows_in_sidebar(self) -> bool:
        """docs/08 section 8: not when everything is done, nor after Hide, nor after Skip, nor
        when a real onboarding was closed before this start (orca onboarding-normalization.ts:
        256-262). Someone marked completed by the upgrade rule (no page seen) keeps the row."""
        if self.shell.daemon_old:
            return False  # an old daemon cannot keep the row's state
        settings = self.shell.settings
        ob = settings.onboarding if settings else None
        if ob is not None:
            if ob.checklist.sidebar_hidden or ob.checklist.dismissed:
                return False
            was_real = ob.last_completed_step >= 0 or ob.outcome == "dismissed"
            if self.shell.closed_at_start and was_real:
                return False
        return not self.all_done()
