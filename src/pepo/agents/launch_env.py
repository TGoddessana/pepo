"""The one place every agent start builds its environment (docs/10-p5.html section 6).

Terminal agents (AgentManager.launch), Claude chats (pepo.chat.adapter), Codex chats
(pepo.chat.codex_client) and ACP chats (pepo.chat.acp_client) all call launch_env() right before
they spawn. So a feature that changes what an agent runs as, such as the selected account
(docs/11-p5-accounts.html), registers one function here and reaches every surface:

    from pepo.agents.launch_env import register_env_applier
    register_env_applier(lambda agent, surface, env: {"CODEX_HOME": "/path"} if agent == "codex" else None)

An applier returns the variables to set (a value of None removes one), or None for no change. It
must be quick and must not raise: a failing applier is logged and skipped, never fatal to a start.

v2.14: a removed variable is also named in the environment's remove list
(pepo.contracts.launchenv.ENV_REMOVE), so it is gone from the child even when the daemon's own
environment has it. The catalog's own list (AgentSpec.env_remove, orca `envToDelete`) and a
caller's list travel the same way: launch_removed() puts them together.
"""

from __future__ import annotations

import logging
import shlex
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from pepo.contracts.launchenv import merge_env, with_removed

log = logging.getLogger("pepo.agents")

Surface = Literal["terminal", "chat"]
EnvApplier = Callable[[str, Surface, dict[str, str]], dict[str, str | None] | None]

_appliers: list[EnvApplier] = []


def register_env_applier(fn: EnvApplier) -> None:
    if fn not in _appliers:
        _appliers.append(fn)


def unregister_env_applier(fn: EnvApplier) -> None:
    if fn in _appliers:
        _appliers.remove(fn)


def launch_env(agent: str, surface: Surface, env: dict[str, str]) -> dict[str, str]:
    """`env` with every registered applier's changes, in registration order."""
    out = dict(env)
    for fn in list(_appliers):
        try:
            changes = fn(agent, surface, dict(out))
        except Exception:
            log.exception("launch env applier %r failed for %s", fn, agent)
            continue
        for k, v in (changes or {}).items():
            if v is None:
                out = with_removed(out, [k])
            else:
                # set after "leave it out" means set: the later word wins (launchenv.merge_env)
                out = merge_env(out, {k: v})
    return out


def launch_removed(agent: str, env: dict[str, str]) -> dict[str, str]:
    """`env` with the variables this agent must never inherit (catalog AgentSpec.env_remove)."""
    from .catalog import CATALOG

    spec = CATALOG.get(agent)
    return with_removed(env, spec.env_remove) if spec is not None and spec.env_remove else env


@dataclass
class ChatLaunchSettings:
    """What Settings > Agents says about starting this agent as a chat."""

    command: str | None = None  # the person's Command override
    args: list[str] = field(default_factory=list)  # the person's Arguments, split into words
    env: dict[str, str] = field(default_factory=dict)  # the person's per-agent environment


def chat_launch_settings(agent: str, env: dict[str, str]) -> ChatLaunchSettings:
    """Read from the settings.json of the PEPO_HOME the chat runs under. A chat has no daemon
    handle, and reading at spawn means a change applies to the next process, as for terminals."""
    from pathlib import Path

    from pepo.contracts import paths as P
    from pepo.settings import read_settings

    try:
        paths = P.PepoPaths.from_env()
        home = env.get(P.ENV_HOME)
        if home and Path(home) != paths.home:
            import dataclasses

            paths = dataclasses.replace(paths, home=Path(home))
        settings = read_settings(paths)
    except Exception:
        log.debug("could not read settings for a %s chat", agent, exc_info=True)
        return ChatLaunchSettings()
    words: list[str] = []
    for item in settings.agent_default_args.get(agent, []):
        try:
            words += shlex.split(item)
        except ValueError:
            words.append(item)
    return ChatLaunchSettings(
        command=settings.agent_cmd_overrides.get(agent) or None,
        args=words,
        env=dict(settings.agent_default_env.get(agent, {})),
    )


def chat_env(agent: str, env: dict[str, str]) -> dict[str, str]:
    """A chat's environment as it is spawned with: the person's per-agent variables
    (settings agent_default_env) under the chat's own, then every registered applier."""
    merged = {**chat_launch_settings(agent, env).env, **env}
    return launch_env(agent, "chat", launch_removed(agent, merged))
