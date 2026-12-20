"""agent.* and hook.ingest handlers, service('agents') (lane C).

Decisions:
- Claude's hooks are injected only through inline `claude --settings '<json>'` (P0 S4); the hook
  command is `<daemon python> -m pepo.cli.hook claude` (absolute, fast; see pepo.agents.hooks).
  v2.12 (docs/10 section 4): Codex's ride on its command line too (pepo.agents.hook_inject), and
  every other agent with hooks gets them in its own config only when the person asks
  (agent.hooks.install, pepo.agents.hook_install).
- pepo picks the Claude session id (`--session-id`, stored as provider_session_id).
- A hook from a process launched as `terminal:<id>` may only report on that terminal's session.
- The Needs you source "agents" lists terminal agents as kind "agent" (the TUI opens them with
  attach), registered lazily because service('attention') is set up after 'agents'.
- Chat-mode agents follow their chat through daemon.add_listener("chat.event") (state, list
  status, last text/tool, agent.status news); their cards are the "chat" source's.
- On daemon start, terminal agents whose terminal the pty host kept stay live; the others end
  (with their terminal's exit code). Hook events spooled by `pepo hook` while no daemon ran are
  applied in order (AgentManager.ingest_spool).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from typing import Any

from pepo.contracts import rpc
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, DaemonContext, rpc_method

from .hook_events import VERBATIM
from .service import AgentManager


async def setup(daemon: DaemonContext) -> None:
    mgr = AgentManager(daemon)
    raw = os.environ.get("PEPO_AGENT_BLOCKED_AFTER_S")
    if raw:
        with contextlib.suppress(ValueError):
            mgr.blocked_after_s = float(raw)
    mgr.recover()
    daemon.register_service("agents", mgr)
    # v2.14: Claude Code Agent Teams (pepo.agents.teams). Before the agents' own listener, so a
    # lead's end frees its team first.
    from .teams import AgentTeams

    teams = AgentTeams(daemon)
    daemon.register_service("agent-teams", teams)
    if daemon.has_service("pty"):
        daemon.service("pty").add_exit_listener(teams.terminal_exited)
        daemon.service("pty").add_exit_listener(mgr.terminal_exited)
    # hooks that fired while no daemon ran (terminals outlive the daemon), then once more for
    # those that fired while the rest of the daemon was starting
    mgr.ingest_spool()
    asyncio.get_running_loop().call_later(2.0, mgr.ingest_spool)
    # chat-mode agents have no hooks: their rows follow their chat's events
    daemon.add_listener(["chat.event"], mgr.on_chat_event)
    # attention is set up after us: register our Needs you source once every setup has run
    asyncio.get_running_loop().call_soon(mgr.attention)
    # v2.12: status hooks the person keeps in an agent's own config are repaired at start
    # (docs/10 section 4). Never fatal, and nothing is written for an agent that is not kept.
    try:
        from pepo.settings import read_settings

        from . import hook_install

        hook_install.reconcile(daemon.paths, read_settings(daemon.paths).managed_agent_hooks)
    except Exception:
        logging.getLogger("pepo.agents").exception("could not repair managed agent hooks")


async def shutdown(daemon: DaemonContext) -> None:
    if daemon.has_service("agents"):
        daemon.service("agents").shutdown()


def _mgr(cc: CallContext) -> AgentManager:
    try:
        return cc.daemon.service("agents")
    except KeyError:
        raise RpcError(ErrorCode.UNAVAILABLE, "agents service not running") from None


@rpc_method("agent.launch")
async def agent_launch(cc: CallContext, p: rpc.AgentLaunchParams) -> Any:
    return await _mgr(cc).launch(
        worktree_id=p.worktree_id,
        agent=p.agent,
        prompt=p.prompt,
        mode=p.mode,
        model=p.model,
        permission_mode=p.permission_mode,
        parent_session_id=p.parent_session_id,
        # the person's Permissions choice (Settings > Agents) is for agents the person starts; an
        # agent starting one (terminal:, chat:, bot-chat:) does not pass it on (docs/08 s5)
        user_permission=cc.is_owner,
    )


@rpc_method("agent.list")
async def agent_list(cc: CallContext, p: rpc.AgentListParams) -> Any:
    return rpc.AgentList(agents=_mgr(cc).list(p.worktree_id, p.include_ended))


@rpc_method("agent.stop")
async def agent_stop(cc: CallContext, p: rpc.AgentRef) -> Any:
    await _mgr(cc).stop(p.agent_session_id)
    return rpc.Ok()


@rpc_method("hook.ingest")
async def hook_ingest(cc: CallContext, p: rpc.HookIngestParams) -> Any:
    mgr = _mgr(cc)
    state = mgr.ingest(p, cc.caller)
    agent = mgr.session_of_hook(p)
    response = None
    # only the agent's own hooks (its terminal's token) may open or close its permission prompt
    own = agent is not None and cc.caller == f"terminal:{agent.terminal_id}"
    if own and cc.daemon.has_service("orchestration"):
        orch = cc.daemon.service("orchestration")
        # v2.14: orchestration reads Claude's event names, so another agent's event is given to
        # it as the one that means the same (None: the event says nothing about the turn)
        said = mgr.last_said
        if p.source in VERBATIM or said is p.event:
            said = p.event
        if said is not None and said.get("hook_event_name") == "PermissionRequest":
            # v2.8: may wait for the coordinator's or the user's answer (lane D)
            response = await orch.permission_hook(agent, said)
            if response is None and agent.agent == "antigravity":
                # v2.14: agy's hooks take no answer; its prompt is read from the screen and
                # offered as an approval, without making the hook wait
                from pepo.orchestration.backends import agy_holds

                agy_holds.seen(orch, agent)
        elif said is not None:
            orch.agent_moved_on(agent, said)
    return rpc.HookIngestResult(ok=True, state=state, response=response)


@rpc_method("agent.detect")
async def agent_detect(cc: CallContext, p: rpc.Empty) -> Any:
    """v2.9 (docs/08): the agents on this computer, for Settings > Agents and onboarding."""
    from pepo.daemon import shell_path
    from pepo.settings import read_settings

    from .catalog import listed
    from .detect import detect

    settings = read_settings(cc.daemon.paths)
    # an agent installed after the daemon started, into a folder its PATH lacks (orca hydrates the
    # shell PATH before detection: ipc/command-path/agent-detection-shell-path.ts:11-22)
    await shell_path.refresh_if_missing(
        settings.agent_cmd_overrides.get(s.id) or s.command for s in listed()
    )
    return await detect(settings, cc.daemon.paths)


def _kept(cc: CallContext) -> list[str]:
    from pepo.settings import read_settings

    return list(read_settings(cc.daemon.paths).managed_agent_hooks)


def _kept_changed(cc: CallContext, kept: list[str]) -> None:
    """Write managed_agent_hooks and tell every screen, as settings.update does."""
    from pepo.settings import read_settings, update_settings

    update_settings(cc.daemon.paths, {"managed_agent_hooks": kept})
    cc.daemon.publish(
        "settings.changed",
        rpc.SettingsChangedEvent(
            settings=read_settings(cc.daemon.paths), changed=["managed_agent_hooks"]
        ),
    )


def _owner_only(cc: CallContext) -> None:
    # an agent must not be able to write into another agent's config, or take pepo's hooks out
    if not cc.is_owner:
        raise RpcError(ErrorCode.REFUSED, "only the person changes an agent's status hooks")


@rpc_method("agent.hooks.status")
async def agent_hooks_status(cc: CallContext, p: rpc.Empty) -> Any:
    """v2.12 (docs/10 section 4): every agent with status hooks, and where they stand."""
    from . import hook_install
    from .hook_specs import HOOK_SPECS
    from .hooks import HOOK_EVENTS

    kept = _kept(cc)
    out = []
    for spec in HOOK_SPECS.values():
        if spec.mode == "per-run":
            out.append(
                rpc.AgentHookStatus(
                    agent=spec.agent,
                    mode="per-run",
                    state="per-run",
                    events=list(spec.events or HOOK_EVENTS),
                )
            )
        else:
            out.append(hook_install.status(spec, cc.daemon.paths, kept=spec.agent in kept))
    return rpc.AgentHookStatusList(hooks=out)


@rpc_method("agent.hooks.install")
async def agent_hooks_install(cc: CallContext, p: rpc.AgentHookRef) -> Any:
    """Write pepo's hooks into the agent's own config and keep them there (the agent joins
    settings managed_agent_hooks, so a later daemon start repairs them)."""
    from . import hook_install

    _owner_only(cc)
    spec = hook_install.get_spec(p.agent)
    res = hook_install.install(spec, cc.daemon.paths)
    if res.state != "error":
        _kept_changed(cc, sorted({*_kept(cc), p.agent}))
        res.kept = True
    return res


@rpc_method("agent.hooks.remove")
async def agent_hooks_remove(cc: CallContext, p: rpc.AgentHookRef) -> Any:
    from . import hook_install

    _owner_only(cc)
    spec = hook_install.get_spec(p.agent)
    res = hook_install.remove(spec, cc.daemon.paths)
    _kept_changed(cc, [a for a in _kept(cc) if a != p.agent])
    return res


# ---------------------------------------------------------------------------- v2.14 agent teams


@rpc_method("agent.teams.tmux")
async def agent_teams_tmux(cc: CallContext, p: rpc.AgentTeamsTmuxParams) -> Any:
    """One tmux command of a Claude Code Agent Team, answered with pepo's terminal tabs
    (pepo.agents.teams). The team's token is the authority: it is only in the environment of the
    team's own tabs."""
    if not cc.daemon.has_service("agent-teams"):
        raise RpcError(ErrorCode.UNAVAILABLE, "agent teams are not running")
    res = await cc.daemon.service("agent-teams").tmux(
        team_id=p.team_id, token=p.token, env_pane=p.env_pane, argv=list(p.argv)
    )
    return rpc.AgentTeamsTmuxResult(
        ok=res.ok, stdout=res.stdout, stderr=res.stderr, exit_code=res.exit_code
    )


@rpc_method("agent.teams.list")
async def agent_teams_list(cc: CallContext, p: rpc.Empty) -> Any:
    teams = cc.daemon.service("agent-teams").list() if cc.daemon.has_service("agent-teams") else []
    return rpc.AgentTeamList(
        teams=[
            rpc.AgentTeam(
                id=t.id,
                worktree_id=t.worktree_id,
                leader_terminal_id=t.leader_terminal_id,
                leader_session_id=t.leader_session_id,
                panes=[
                    rpc.AgentTeamPane(
                        pane=t.panes[k].pane,
                        terminal_id=t.panes[k].terminal_id,
                        agent_session_id=t.panes[k].agent_session_id,
                        leader=k == "%1",
                    )
                    for k in t.order
                ],
            )
            for t in teams
        ]
    )


@rpc_method("agent.models")
async def agent_models(cc: CallContext, p: rpc.AgentModelsParams) -> Any:
    """v2.14 (docs/10 section 2): the models an ACP agent offers. The agent is started in an
    empty folder, asked, and ended; no prompt is sent."""
    from pepo.accounts.service import account_env

    from . import acp_models
    from .catalog import get_spec

    get_spec(p.agent)  # an unknown agent is said so
    env = account_env(cc.daemon, p.agent, {}) or {}
    got = await acp_models.probe(p.agent, env, home=str(cc.daemon.paths.home), refresh=p.refresh)
    return rpc.AgentModelList(
        agent=got.agent,
        models=[rpc.AgentModel(**m) for m in got.models],
        current=got.current,
        detail=got.detail,
        cached=got.cached,
    )
