"""What the person's settings add to an agent start (docs/08 section 4 "Agents", section 5).

Read fresh from settings.json at every start (pepo.settings.read_settings), so a change applies to
the next agent and never to one already running. Everything that starts an agent goes through
AgentManager.launch, which asks here:

- disabled_agents: the start is refused (orca's per-agent "enabled" switch, AgentDetectionCatalog).
- agent_cmd_overrides: the command to run (orca "Command"); agent_default_args: its Arguments.
- permission: agent_permission_overrides[agent] else agent_permission_default
  (tmp/orca/src/shared/agent-launch/permissions/tui-agent-permission-choice.ts, the
  agentPermissionOverrides over agentPermissionDefault of AgentPermissionGlobalSettings).

Not given the person's permission (docs/08 section 5): bots and bot chats (the bot's own
permission_mode, passed explicitly), chat workers (their chat's) and terminal workers
(worker_permission, orchestration/permissions.py); they start with user_permission=False.
An explicit permission_mode on agent.launch wins over the choice.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field

from pepo.contracts.rpc import ErrorCode, RpcError, Settings

from .catalog import CHOICE_OF_MODE, AgentSpec, sets_permission, without_permission

# a chat's permission mode for each choice (orca: chat permission modes share the choice names,
# tui-agent-permission-choice.ts:7-19); `own` has no flag to leave out in a chat, so it asks
MODE_OF_CHOICE = {
    "ask": "default",
    "accept-edits": "acceptEdits",
    "auto": "auto",
    "full-access": "bypassPermissions",
    "own": "default",
}


@dataclass
class LaunchPlan:
    command: str | None = None  # None: the catalog's
    args: list[str] = field(default_factory=list)
    choice: str | None = None  # the permission choice to turn into flags (terminal) or a mode
    applied: str | None = None  # what to record in agent_sessions.permission


def effective_choice(settings: Settings, agent: str) -> str:
    return settings.agent_permission_overrides.get(agent) or settings.agent_permission_default


def split_args(raw: list[str]) -> list[str]:
    """Arguments typed in the page may hold several words in one entry (orca: a single string)."""
    out: list[str] = []
    for item in raw:
        try:
            out += shlex.split(item)
        except ValueError:
            out.append(item)
    return out


def plan_launch(
    settings: Settings,
    spec: AgentSpec,
    *,
    permission_mode: str | None,
    user_permission: bool,
) -> LaunchPlan:
    if spec.id in settings.disabled_agents:
        raise RpcError(
            ErrorCode.REFUSED,
            f"{spec.name} is turned off in Settings > Agents. Turn it on there to start it.",
        )
    plan = LaunchPlan(
        command=settings.agent_cmd_overrides.get(spec.id) or None,
        args=split_args(settings.agent_default_args.get(spec.id, [])),
    )
    if permission_mode or not user_permission:
        # a worker or a bot: its permission is given; the person's Arguments cannot raise it
        plan.args = without_permission(plan.args, spec.id)
        plan.applied = (
            CHOICE_OF_MODE.get(permission_mode, permission_mode) if permission_mode else "own"
        )
    elif sets_permission(plan.args, spec.id):
        # the person's Arguments say it themselves and pepo adds no flag (AgentCatalogRow.tsx):
        # record that, not a choice that is not in force
        plan.applied = "custom"
    else:
        plan.choice = plan.applied = effective_choice(settings, spec.id)
    return plan


def first_detected(settings: Settings) -> str:
    """Auto: the first agent in catalog order that is on the PATH and not turned off. Falls back to
    the catalog's first (claude) when none is found, so a start then says "not installed"."""
    import shutil

    from .catalog import listed

    specs = listed()
    for spec in specs:
        override = settings.agent_cmd_overrides.get(spec.id)
        names = [override.split()[0]] if override else [spec.command, *spec.aliases]
        if spec.teams:
            continue  # Claude with a team is a choice the person makes, never the automatic one
        if spec.id in settings.disabled_agents or not any(shutil.which(n) for n in names):
            continue
        if all(shutil.which(n) for n in spec.requires):
            return spec.id
    return specs[0].id


def default_agent(settings: Settings, *, blank_ok: bool = False) -> str:
    """The agent to start when none is named (Settings > Agents "Default agent").

    An environment variable still wins (PEPO_DEFAULT_AGENT, docs/08 section 4). "blank" means a
    plain terminal where an agent would start: callers that cannot start one (blank_ok False, a
    worker needs an agent) take Auto instead; with blank_ok the word "blank" comes back."""
    import os

    from .catalog import CATALOG

    chosen = os.environ.get("PEPO_DEFAULT_AGENT") or settings.default_agent
    if chosen == "blank" and blank_ok:
        return "blank"
    if chosen and chosen != "blank" and chosen in CATALOG:
        return chosen
    return first_detected(settings)
