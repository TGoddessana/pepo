"""agent.detect (v2.9, docs/08 section 4 "Agents"; v2.12, docs/10 section 3): every catalog agent,
whether it is on this computer, and what it can do.
orca: AgentDetectionCatalog (tmp/orca/src/renderer/src/components/settings/agents/launch/
AgentDetectionCatalog.tsx) over getTuiAgentDetectCommands (tui-agent-config.ts:353-355: the detect
command or one of its aliases, and every required command); the version is the first line of
`<command> --version`."""

from __future__ import annotations

import asyncio
import shutil
import subprocess

from pepo.contracts import rpc
from pepo.contracts.paths import PepoPaths
from pepo.contracts.rpc import Settings

from . import hook_install
from .acp_specs import acp_spec
from .catalog import CATALOG, AgentSpec, can_resume, listed, permission_choices
from .hook_specs import HOOK_SPECS, hook_mode

CHAT_AGENTS = tuple(a for a, s in CATALOG.items() if s.chat)  # agents that can open as a chat
VERSION_TIMEOUT_S = 5.0
# Bare `hermes --version` checks for updates over the network first (hermes-acp-launch-spec.ts:87)
NO_VERSION_PROBE = frozenset({"hermes"})


async def _version(path: str) -> str | None:
    try:
        proc = await asyncio.create_subprocess_exec(
            path,
            "--version",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), VERSION_TIMEOUT_S)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return None
    line = out.decode(errors="replace").strip().splitlines()
    return line[0][:80] if line and proc.returncode == 0 else None


def find(spec: AgentSpec, settings: Settings) -> tuple[str, str | None]:
    """(the command pepo runs, its path or None when the agent is not installed)."""
    override = settings.agent_cmd_overrides.get(spec.id)
    if override:
        return override, shutil.which(override.split()[0])
    if not all(shutil.which(name) for name in spec.requires):
        return spec.command, None
    for name in (spec.command, *spec.aliases):
        path = shutil.which(name)
        if path:
            return name, path
    return spec.command, None


async def detect(settings: Settings, paths: PepoPaths | None = None) -> rpc.AgentDetectList:
    """Every catalog agent but the test doubles, found or not, in catalog order."""

    async def one(spec: AgentSpec) -> rpc.AgentDetected:
        command, path = find(spec, settings)
        probe = path is not None and spec.id not in NO_VERSION_PROBE
        acp = acp_spec(spec.id)
        hooks = hook_mode(spec.id) or ("per-run" if spec.hooks else None)
        state = None
        if hooks == "managed" and paths is not None:
            state = hook_install.status(HOOK_SPECS[spec.id], paths).state
        return rpc.AgentDetected(
            id=spec.id,
            name=spec.name,
            command=command,
            path=path,
            version=await _version(path) if probe and path else None,
            chat=spec.chat is not None,
            disabled=spec.id in settings.disabled_agents,
            chat_kind=spec.chat,
            prompt_mode=spec.prompt_mode,
            permissions=permission_choices(spec.id),
            resume=can_resume(spec.id),
            hooks=hooks,
            hooks_state=state,
            min_chat_version=acp.min_version if acp is not None else None,
            login=list(acp.login) if acp is not None else [],
        )

    return rpc.AgentDetectList(agents=list(await asyncio.gather(*(one(s) for s in listed()))))
