"""The models an ACP agent offers, asked from the agent itself (contracts v2.14, docs/10-p5.html
section 2). v2.12 could only set a model the person already knew the id of. orca lists them by
starting the agent and opening a session it then throws away
(tmp/orca/src/main/acp/discovery/acp-model-catalog-probe.ts, acp-listing-session-models.ts): the
answer to session/new carries `models` (availableModels, currentModelId) or a config option of
category "model".

pepo does the same: the agent's ACP command, in an empty folder of pepo's own, initialize and
session/new, read the list, end the process. No prompt is sent, so no model is called. The answer
is remembered per program file (path, size, modification time) and environment for an hour;
`pepo agent models <agent> --refresh` asks again.

An agent that is signed out answers session/new with "authentication required": the list is then
empty and says why, with the sign-in command (acp-listing-signed-out.ts).
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any

from pepo.contracts.rpc import ErrorCode, RpcError

from . import launch_env as launching
from .acp_specs import acp_spec
from .catalog import FAKE_AGENTS, get_spec, resolve_executable
from .stdio_rpc import PeerClosed, RpcFailure, StdioPeer, method_not_found

CACHE_S = 3600.0
PROBE_TIMEOUT_S = 60.0
AUTH_REQUIRED = -32000


@dataclass
class ModelList:
    agent: str
    models: list[dict[str, Any]] = field(default_factory=list)  # {id, name, description, current}
    current: str | None = None
    detail: str | None = None  # why the list is empty
    at: float = 0.0
    cached: bool = False


_cache: dict[tuple[Any, ...], ModelList] = {}


def read_models(session: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    """The models a session/new answer lists: its `models`, else a select config option of
    category "model" (orca reads both, tmp/orca/src/main/acp/options/acp-model-menu.ts)."""
    models = session.get("models")
    if isinstance(models, dict) and isinstance(models.get("availableModels"), list):
        current = models.get("currentModelId")
        out = [
            {
                "id": str(m.get("modelId")),
                "name": str(m.get("name") or m.get("modelId")),
                "description": m.get("description")
                if isinstance(m.get("description"), str)
                else None,
                "current": m.get("modelId") == current,
            }
            for m in models["availableModels"]
            if isinstance(m, dict) and m.get("modelId")
        ]
        return out, current if isinstance(current, str) else None
    for opt in session.get("configOptions") or []:
        if not isinstance(opt, dict) or opt.get("category") != "model":
            continue
        flat: list[Any] = []
        for o in opt.get("options") or []:
            if isinstance(o, dict):
                flat += o.get("options") if isinstance(o.get("options"), list) else [o]
        current = opt.get("currentValue")
        out = [
            {
                "id": str(o.get("value")),
                "name": str(o.get("name") or o.get("value")),
                "description": o.get("description")
                if isinstance(o.get("description"), str)
                else None,
                "current": o.get("value") == current,
            }
            for o in flat
            if isinstance(o, dict) and o.get("value") is not None
        ]
        return out, current if isinstance(current, str) else None
    return [], None


def _argv(agent: str, env: dict[str, str]) -> list[str]:
    spec = acp_spec(agent)
    if spec is None:
        raise RpcError(ErrorCode.INVALID_PARAMS, f"{agent} has no ACP chat to ask for its models")
    if agent in FAKE_AGENTS:
        return [*resolve_executable(get_spec(agent)), *spec.args]
    command = spec.command
    settings = launching.chat_launch_settings(agent, env)
    if settings.command and not spec.ignore_command_setting:
        command = settings.command.split()[0]
    exe = shutil.which(command)
    if not exe:
        raise RpcError(
            ErrorCode.UNAVAILABLE, f"{get_spec(agent).name} is not installed ({command})"
        )
    return [exe, *spec.args]


async def probe(agent: str, env: dict[str, str], *, home: str, refresh: bool = False) -> ModelList:
    """Ask `agent` for its models. `env`: what a chat of it would start with (the selected
    account's folder included). `home`: $PEPO_HOME, where the empty probe folder is made."""
    from pepo.chat.provider import full_env

    spec = acp_spec(agent)
    argv = _argv(agent, env)
    assert spec is not None
    name = get_spec(agent).name
    run_env = full_env(launching.chat_env(agent, env))
    for key in spec.scrub_env:
        run_env.pop(key, None)
    run_env.update(spec.env)
    try:
        st = os.stat(argv[0])
        key: tuple[Any, ...] = (
            agent,
            argv[0],
            st.st_size,
            st.st_mtime_ns,
            tuple(sorted((k, v) for k, v in env.items() if not k.startswith("PEPO_"))),
        )
    except OSError:
        key = (agent, argv[0])
    known = _cache.get(key)
    if known is not None and not refresh and time.time() - known.at < CACHE_S:
        return ModelList(agent, known.models, known.current, known.detail, known.at, cached=True)
    base = os.path.join(home, "acp-model-probe")
    os.makedirs(base, mode=0o700, exist_ok=True)
    folder = os.path.realpath(tempfile.mkdtemp(prefix="probe-", dir=base))

    async def refuse(method: str, params: Any) -> Any:
        # nobody is there to answer: a listing asks for nothing (acp-tool-free-run.ts:84-88)
        raise method_not_found(method)

    async def ignore(method: str, params: Any) -> None:
        return None

    peer = StdioPeer(
        argv, cwd=folder, env=run_env, on_request=refuse, on_notification=ignore, name=name
    )
    out = ModelList(agent, at=time.time())
    try:
        await peer.start()
        init = await peer.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                },
                "clientInfo": {"name": "pepo", "title": "pepo", "version": "1"},
            },
            PROBE_TIMEOUT_S,
        )
        del init
        session = await peer.request(
            "session/new", {"cwd": folder, "mcpServers": []}, PROBE_TIMEOUT_S
        )
        out.models, out.current = read_models(session if isinstance(session, dict) else {})
        if not out.models:
            out.detail = f"{name} lists no models to choose from"
    except RpcFailure as e:
        if e.code == AUTH_REQUIRED:
            login = " ".join(spec.login)
            out.detail = f"{name} is signed out." + (
                f" Sign in with `{login}` in a terminal." if login else ""
            )
        else:
            out.detail = f"{name} did not list its models: {e}"
    except (PeerClosed, TimeoutError) as e:
        need = spec.min_version
        out.detail = f"{name} did not list its models: {e or 'no answer'}." + (
            f" Its chat needs version {need} or newer." if need else ""
        )
    finally:
        with contextlib.suppress(Exception):
            await peer.close()
        shutil.rmtree(folder, ignore_errors=True)
    if out.models:
        _cache[key] = out
    return out
