"""An ACP chat: one agent process per chat, speaking the Agent Client Protocol (JSON-RPC over
stdio, protocol version 1) (docs/10-p5.html section 2).

One client for every ACP agent; what differs per agent is a row in pepo.agents.acp_specs. The
flow is orca's (tmp/orca/src/main/acp/protocol/acp-session-runtime.ts:96-125 initialize,
tmp/orca/src/main/acp/session/ session setup, tmp/orca/src/main/acp/requests/ permission requests):

  initialize -> session/new | session/load | session/resume -> (set mode, set model)
  per turn: session/prompt, with session/update notifications until its response (stopReason)
  the agent asks: session/request_permission -> a card -> the option the person picked
  stop: the session/cancel notification; open requests answer `cancelled`

pepo advertises no client file system and no client terminal, as orca does
(acp-session-runtime.ts:100-104): the agent uses its own tools in the chat's folder.

v2.14 (docs/10 section 2) adds what orca does around that flow:
- before the start, the CLI's version is checked against the oldest that serves ACP
  (pepo.agents.acp_preflight);
- a chat's standing instructions go where each agent takes them, not ahead of the first message
  (pepo.agents.acp_instructions);
- each agent's own additions are read: subagents, background tasks, usage limits
  (pepo.chat.acp_dialects);
- a run that must use no tools (tool policy "none", Tidy up) starts in an empty folder, has every
  request refused and is stopped at its first tool call (orca's tool-free run,
  tmp/orca/src/main/acp/session/acp-tool-free-run.ts);
- chats of an agent named in settings `acp_shared_servers` share one process (pepo.chat.acp_pool).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from pepo.agents import acp_instructions, acp_preflight
from pepo.agents import launch_env as launching
from pepo.agents.acp_specs import CHOICE_OF_CHAT_MODE, AcpSpec, acp_spec
from pepo.agents.catalog import FAKE_AGENTS, get_spec, resolve_executable
from pepo.agents.stdio_rpc import PeerClosed, RpcFailure, StdioPeer, method_not_found
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import TurnOutcome

from . import acp_dialects
from .acp_pool import POOL, SharedServer
from .provider import (
    CanUseTool,
    ProviderClient,
    Reply,
    RequestContext,
    SessionStarted,
    TurnEnd,
    clip,
    deny_text,
    full_env,
    tool_result,
    tool_use,
)

log = logging.getLogger("pepo.chat.acp")

ACP_PROTOCOL_VERSION = 1  # tmp/orca/src/main/acp/generated/acp-protocol.generated.ts:201
HANDSHAKE_TIMEOUT_S = 60.0
SESSION_TIMEOUT_S = 120.0
CLIENT_INFO = {"name": "pepo", "title": "pepo", "version": "1"}
AUTH_REQUIRED = -32000

# ACP ToolKind -> the tool name pepo's cards and policies know
TOOL_OF_KIND = {
    "read": "Read",
    "edit": "Edit",
    "delete": "Delete",
    "move": "Move",
    "search": "Grep",
    "execute": "Bash",
    "think": "Think",
    "fetch": "WebFetch",
    "switch_mode": "SwitchMode",
}
_PATH_KEYS = ("file_path", "path", "filePath", "abs_path", "absolute_path", "filename")
_ALLOW_KINDS = ("allow_once", "allow_always")
_REJECT_KINDS = ("reject_once", "reject_always")
_STOP_ERRORS = {
    "refusal": "the model refused to answer",
    "max_tokens": "stopped: the model ran out of output tokens",
    "max_turn_requests": "stopped: the turn reached its limit of model requests",
}


def content_text(content: Any) -> str:
    """Text of a ContentBlock, or of a list of ToolCallContent."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(t for t in (content_text(c) for c in content) if t)
    if not isinstance(content, dict):
        return str(content)
    kind = content.get("type")
    if kind == "text":
        return str(content.get("text") or "")
    if kind == "content":
        return content_text(content.get("content"))
    if kind == "diff":
        return f"edited {content.get('path')}"
    if kind == "terminal":
        return f"[terminal {content.get('terminalId')}]"
    if kind in ("image", "audio"):
        return f"[{kind}]"
    if kind == "resource_link":
        return str(content.get("uri") or content.get("name") or "")
    if kind == "resource":
        res = content.get("resource") or {}
        return str(res.get("text") or res.get("uri") or "")
    return ""


def tool_input(call: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """(tool name, input) of an ACP tool call. A command is taken only from the agent's own
    input, never from the title: the `pepo ...` auto-allow reads it."""
    kind = call.get("kind")
    title = str(call.get("title") or "").strip()
    name = TOOL_OF_KIND.get(str(kind)) or (title.split()[0] if title else "Tool")
    raw = call.get("rawInput")
    inp: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    if name == "Bash":
        cmd = inp.get("command") if "command" in inp else inp.get("cmd")
        if isinstance(cmd, list):
            cmd = " ".join(str(w) for w in cmd)
        if isinstance(cmd, str) and cmd.strip():
            inp["command"] = cmd
        else:
            inp.pop("command", None)
    if name in ("Read", "Edit", "Delete", "Move") and not inp.get("file_path"):
        path = next((inp[k] for k in _PATH_KEYS if isinstance(inp.get(k), str)), None)
        locations = call.get("locations") or []
        if path is None and locations and isinstance(locations[0], dict):
            path = locations[0].get("path")
        if path:
            inp["file_path"] = path
    diffs = [
        {"path": c.get("path"), "old": clip(c.get("oldText")), "new": clip(c.get("newText"))}
        for c in call.get("content") or []
        if isinstance(c, dict) and c.get("type") == "diff"
    ]
    if diffs:
        inp["changes"] = diffs
        inp.setdefault("file_path", diffs[0]["path"])
    if title and "description" not in inp:
        inp["description"] = title
    return name, inp


def pick_option(options: list[dict[str, Any]], reply: Reply) -> dict[str, Any]:
    """The RequestPermissionOutcome for a card's answer. "This session" is the agent's
    allow_always; a deny is reject_once. An answer the agent offered no option for cancels."""

    def first(*kinds: str) -> str | None:
        for kind in kinds:
            for o in options:
                if o.get("kind") == kind and o.get("optionId") is not None:
                    return o["optionId"]
        return None

    if reply.kind == "allow":
        chosen = first("allow_once", "allow_always")
    elif reply.kind == "allow_session":
        chosen = first("allow_always", "allow_once")
    elif reply.kind == "deny":
        chosen = first("reject_once", "reject_always")
    else:
        chosen = None
    if chosen is None:
        return {"outcome": {"outcome": "cancelled"}}
    return {"outcome": {"outcome": "selected", "optionId": chosen}}


def is_choice_request(options: list[dict[str, Any]]) -> bool:
    """A request whose options are not one allow and one reject: several ways to say yes (a plan
    approval's "and accept edits" / "and approve each"), or kinds pepo does not know. It is shown
    as a question with the agent's own words."""
    kinds = [o.get("kind") for o in options]
    if any(k not in (*_ALLOW_KINDS, *_REJECT_KINDS) for k in kinds):
        return True
    return kinds.count("allow_once") > 1 or kinds.count("reject_once") > 1


class AcpClient(ProviderClient):
    name = "acp"

    def __init__(
        self,
        *,
        agent: str,
        cwd: str,
        permission_mode: str,
        model: str | None,
        system_prompt: str | None,
        resume: str | None,
        env: dict[str, str],
        can_use_tool: CanUseTool,
        tools: list[str] | None = None,
        pre_tool_use: Any = None,
    ):
        super().__init__()
        self.agent = agent
        self.cwd = cwd
        self.permission_mode = permission_mode
        self.choice = CHOICE_OF_CHAT_MODE.get(permission_mode, "ask")
        self.model = model
        self.system_prompt = system_prompt
        self.resume = resume
        self.env = env
        self.can_use_tool = can_use_tool
        spec = acp_spec(agent)
        if spec is None:
            raise RpcError(ErrorCode.INVALID_PARAMS, f"{agent} does not speak ACP")
        self.spec: AcpSpec = spec
        self.display = get_spec(agent).name
        self.peer: StdioPeer | None = None
        self.session_id: str | None = None
        self.self_approve = False  # full access with no mode for it: pepo approves each request
        self._fresh = True  # a new session: the system prompt goes with its first message
        self._replaying = False
        self._text: list[str] = []
        self._thought: list[str] = []
        self._tools: dict[str, dict[str, Any]] = {}
        self._request_ids: set[str] = set()
        self._asking: dict[str, asyncio.Task[Any]] = {}
        self._carry: list[str] = []  # deny reasons the agent reads with the next message
        self._prompt: asyncio.Task[None] | None = None
        self._watch: asyncio.Task[None] | None = None
        self._interrupting = False
        self._started_at = 0.0
        self._cost: float | None = None
        self._notes: list[tuple[str, dict[str, Any]]] = []  # said with the first turn
        # v2.14
        # the test double stands in for the agent named in PEPO_FAKE_ACP_AS: that agent's
        # dialect and its place for instructions, with the double's program
        self.shape = (
            (env.get("PEPO_FAKE_ACP_AS") or os.environ.get("PEPO_FAKE_ACP_AS") or agent)
            if agent in FAKE_AGENTS
            else agent
        )
        self.tool_free = tools == []  # tool policy "none": a run that must use no tools
        self.shared: SharedServer | None = None  # the shared process this chat is on
        self.roster = acp_dialects.Roster()  # subagents and background tasks
        self.version: str | None = None  # the CLI's, when the preflight could read it
        self._delivery: acp_instructions.Delivery | None = None
        self._prepend = False  # the instructions go ahead of the first message (the fallback)
        self._quota: acp_dialects.QuotaFailure | None = None  # this turn ended on a usage limit
        self._tool_free_dir: str | None = None
        self._stopped_for_tool = False

    # ------------------------------------------------------------------ lifecycle

    def _program(self) -> list[str]:
        """The words that start the agent's program, before its ACP arguments."""
        spec = get_spec(self.agent)
        if self.agent in FAKE_AGENTS:
            return list(resolve_executable(spec))
        settings = launching.chat_launch_settings(self.agent, self.env)
        command = self.spec.command
        if settings.command and not self.spec.ignore_command_setting:
            # the person's Command names the program; its terminal words are not ACP's
            command = settings.command.split()[0]
        exe = shutil.which(command)
        if not exe:
            raise RpcError(ErrorCode.UNAVAILABLE, f"{self.display} is not installed ({command})")
        return [exe]

    def _argv(self) -> list[str]:
        # a tool-free run asks, whatever the chat chose (acp-tool-free-run.ts:60-71)
        full = self.choice == "full-access" and not self.tool_free
        args = [*self.spec.args, *(self.spec.full_access_args if full else ())]
        if self._delivery is not None:
            args += self._delivery.args
        return [*self._program(), *args]

    def _env(self) -> dict[str, str]:
        env = full_env(launching.chat_env(self.agent, self.env))
        for key in self.spec.scrub_env:
            env.pop(key, None)
        env.update(self.spec.env)
        if self._delivery is not None:
            env.update(self._delivery.env)
        return env

    def _pepo_home(self) -> Path:
        from pepo.contracts import paths as P

        return Path(
            self.env.get(P.ENV_HOME) or os.environ.get(P.ENV_HOME) or P.PepoPaths.from_env().home
        )

    def shareable(self) -> bool:
        """Whether this chat may run on a shared process (pepo.chat.acp_pool): its agent is named
        in settings acp_shared_servers, and it is a chat the person started. A worker's or a
        bot's chat reports through `pepo` as itself, which a shared process cannot do."""
        from pepo.contracts import paths as P

        caller = self.env.get(P.ENV_CALLER) or ""
        owner = self.env.get("PEPO_CHAT_OWNER") or "user"
        if self.tool_free or not caller.startswith("chat:") or owner != "user":
            return False
        try:
            import dataclasses

            from pepo.settings import read_settings

            paths = dataclasses.replace(P.PepoPaths.from_env(), home=self._pepo_home())
            return self.agent in read_settings(paths).acp_shared_servers
        except Exception:
            return False

    async def _preflight(self, argv: list[str], env: dict[str, str]) -> None:
        """Refuse a CLI older than the oldest that serves ACP, before anything is started."""
        floors = self.spec.min_versions or (
            (self.spec.min_version,) if self.spec.min_version else ()
        )
        if self.agent in FAKE_AGENTS and not floors:
            return
        program = self._program()
        got = await acp_preflight.check(
            program[0],
            prefix_args=tuple(program[1:]),
            agent=self.agent,
            floors=tuple(floors),
            version_args=self.spec.version_args,
            cwd=self.cwd if os.path.isdir(self.cwd) else None,
            env=env,
        )
        self.version = got.version
        if got.status == "too_old":
            raise RuntimeError(acp_preflight.too_old_message(self.display, got))

    def _deliver_instructions(self) -> None:
        """Where this agent takes the chat's standing instructions (pepo.agents.acp_instructions).
        A tool-free run's go in its own empty folder, never the chat's."""
        self._delivery, self._prepend = None, False
        if not self.system_prompt:
            return
        from pepo.contracts import paths as P

        key = (self.env.get(P.ENV_CALLER) or "").replace(":", "-") or f"acp-{id(self):x}"
        ctx = acp_instructions.Context(
            agent=self.shape,
            text=self.system_prompt,
            cwd=self._run_cwd(),
            env=self.env,
            home=self._pepo_home(),
            key=key,
            version=self.version,
            fresh=not self.resume,
        )
        try:
            self._delivery = acp_instructions.deliver(ctx)
        except Exception:
            log.exception("%s: could not place its instructions", self.display)
            self._delivery = acp_instructions.Delivery(fallback=True)
        self._prepend = self._delivery.fallback

    def _run_cwd(self) -> str:
        if not self.tool_free:
            return self.cwd
        if self._tool_free_dir is None:
            base = self._pepo_home() / "acp-tool-free"
            base.mkdir(parents=True, exist_ok=True, mode=0o700)
            # agents compare the session folder with their own resolved cwd (/var is /private/var)
            self._tool_free_dir = os.path.realpath(tempfile.mkdtemp(prefix="run-", dir=base))
        return self._tool_free_dir

    async def _initialize(self, peer: StdioPeer) -> dict[str, Any]:
        caps: dict[str, Any] = {
            "fs": {"readTextFile": False, "writeTextFile": False},
            "terminal": False,
        }
        meta = acp_dialects.client_meta(self.shape)
        if meta:
            caps["_meta"] = meta
        init = await peer.request(
            "initialize",
            {
                "protocolVersion": ACP_PROTOCOL_VERSION,
                "clientCapabilities": caps,
                "clientInfo": CLIENT_INFO,
            },
            HANDSHAKE_TIMEOUT_S,
        )
        init = init if isinstance(init, dict) else {}
        if init.get("protocolVersion") != ACP_PROTOCOL_VERSION:
            raise RuntimeError(
                f"{self.display} speaks ACP version {init.get('protocolVersion')},"
                f" pepo speaks {ACP_PROTOCOL_VERSION}"
            )
        return init

    async def connect(self) -> None:
        self._delivery = None
        argv, env = self._argv(), self._env()  # the appliers run once per start
        await self._preflight(argv, env)
        self._deliver_instructions()
        if self._delivery is not None:
            argv, env = self._argv(), {**env, **self._delivery.env}
        try:
            if self.shareable():
                self.shared = await POOL.lease(self, argv, env, self.display, self._initialize)
                self.peer = self.shared.peer
                init = self.shared.init
            else:
                self.peer = StdioPeer(
                    argv,
                    cwd=self._run_cwd(),
                    env=env,
                    on_request=self._on_request,
                    on_notification=self._on_notification,
                    name=self.display,
                )
                await self.peer.start()
                init = None
            self._watch = asyncio.get_running_loop().create_task(self._watch_exit(self.peer))
            if init is None:
                init = await self._initialize(self.peer)
            delivery = self._delivery
            if (
                delivery is not None
                and delivery.session_meta is not None
                and delivery.takes_meta is not None
                and not delivery.takes_meta(init)
            ):
                delivery.session_meta = None  # this release takes none: ahead of the message
                self._prepend = True
            undo = delivery.around_open() if delivery and delivery.around_open else None
            try:
                if self.shared is not None:
                    async with self.shared.open_lock:
                        self.shared.opening = self
                        try:
                            session = await self._open_session(init.get("agentCapabilities") or {})
                            if self.session_id:
                                self.shared.sessions[self.session_id] = self
                        finally:
                            self.shared.opening = None
                else:
                    session = await self._open_session(init.get("agentCapabilities") or {})
            finally:
                if undo is not None:
                    undo()
            await self._apply_permission(session)
            await self._apply_model(session)
        except PeerClosed as e:
            # the program ended before it spoke ACP: most often a CLI older than its ACP server
            await self.disconnect()
            need = self.spec.min_version
            hint = f" {self.display}'s chat needs version {need} or newer." if need else ""
            raise RuntimeError(f"{e}.{hint}") from None
        except BaseException:
            await self.disconnect()
            raise

    async def _open_session(self, caps: dict[str, Any]) -> dict[str, Any]:
        assert self.peer is not None
        base: dict[str, Any] = {"cwd": self._run_cwd(), "mcpServers": []}
        fresh = dict(base)
        if self._delivery is not None and self._delivery.session_meta is not None:
            fresh["_meta"] = self._delivery.session_meta  # the agent's own place for instructions
        try:
            if self.resume and caps.get("loadSession"):
                self._replaying = True  # session/load replays the conversation as updates
                try:
                    res = await self.peer.request(
                        "session/load", {"sessionId": self.resume, **base}, SESSION_TIMEOUT_S
                    )
                finally:
                    self._replaying = False
                self.session_id, self._fresh = self.resume, False
                return res if isinstance(res, dict) else {}
            if self.resume and (caps.get("sessionCapabilities") or {}).get("resume") is not None:
                res = await self.peer.request(
                    "session/resume", {"sessionId": self.resume, **base}, SESSION_TIMEOUT_S
                )
                self.session_id, self._fresh = self.resume, False
                return res if isinstance(res, dict) else {}
            if self.resume:
                self._notes.append(
                    (
                        "system",
                        {
                            "text": f"{self.display} cannot reopen an earlier conversation;"
                            " this is a new one.",
                            "level": "warning",
                        },
                    )
                )
            res = await self.peer.request("session/new", fresh, SESSION_TIMEOUT_S)
        except RpcFailure as e:
            if e.code == AUTH_REQUIRED:
                login = " ".join(self.spec.login)
                how = f" Sign in with `{login}` in a terminal, then send again." if login else ""
                raise RuntimeError(f"{self.display} is signed out.{how}") from None
            raise
        res = res if isinstance(res, dict) else {}
        self.session_id = res.get("sessionId")
        if not self.session_id:
            raise RuntimeError(f"{self.display} opened no session")
        return res

    async def _set_value(self, session: dict[str, Any], value: str, *, category: str) -> bool:
        """Pick `value` where the session offers it: a session mode, or a select config option
        (orca reads both, tmp/orca/src/main/acp/options/)."""
        assert self.peer is not None
        modes = session.get("modes") or {}
        if category == "mode" and any(
            m.get("id") == value for m in modes.get("availableModes") or [] if isinstance(m, dict)
        ):
            if modes.get("currentModeId") != value:
                await self.peer.request(
                    "session/set_mode", {"sessionId": self.session_id, "modeId": value}, 30.0
                )
            return True
        for opt in session.get("configOptions") or []:
            if not isinstance(opt, dict) or opt.get("type", "select") != "select":
                continue
            flat = []
            for o in opt.get("options") or []:
                if isinstance(o, dict):
                    flat += o.get("options") if isinstance(o.get("options"), list) else [o]
            if any(isinstance(o, dict) and o.get("value") == value for o in flat):
                if opt.get("currentValue") != value:
                    await self.peer.request(
                        "session/set_config_option",
                        {"sessionId": self.session_id, "configId": opt.get("id"), "value": value},
                        30.0,
                    )
                return True
        return False

    async def _apply_permission(self, session: dict[str, Any]) -> None:
        if self.tool_free:
            # "A tool-free run starts in its folder and asks, whatever the chat chose, so a mode
            # an agent enforces itself never approves for it" (acp-tool-free-run.ts:60-71)
            ask = self.spec.modes.get("ask")
            if ask is not None:
                with contextlib.suppress(RpcFailure, TimeoutError):
                    await self._set_value(session, ask, category="mode")
            self.self_approve = False
            return
        value = self.spec.modes.get(self.choice)
        applied = False
        if value is not None:
            try:
                applied = await self._set_value(session, value, category="mode")
            except (RpcFailure, TimeoutError) as e:
                log.info("%s: could not set mode %s: %s", self.display, value, e)
        if self.choice == "full-access":
            # no mode for it (or one that covers only some requests): pepo answers each request,
            # as orca does ("full access approves permission requests individually")
            self.self_approve = not applied or self.spec.full_access_answers
        elif value is not None and not applied and self.choice != "ask":
            self._notes.append(
                (
                    "system",
                    {
                        "text": f"{self.display} did not offer its {value} mode; it asks instead.",
                        "level": "warning",
                    },
                )
            )

    async def _apply_model(self, session: dict[str, Any]) -> None:
        if not self.model or self.peer is None:
            return
        models = session.get("models") or {}
        try:
            if models.get("availableModels") is not None:
                if models.get("currentModelId") != self.model:
                    await self.peer.request(
                        "session/set_model",
                        {"sessionId": self.session_id, "modelId": self.model},
                        30.0,
                    )
                return
            if await self._set_value(session, self.model, category="model"):
                return
            raise RpcFailure(0, "the agent lists no models to choose from")
        except (RpcFailure, TimeoutError) as e:
            self._notes.append(
                (
                    "system",
                    {"text": f"model {self.model} was not set: {e}", "level": "warning"},
                )
            )

    async def disconnect(self) -> None:
        for task in list(self._asking.values()):
            task.cancel()
        self._asking.clear()
        peer, self.peer = self.peer, None
        tasks = [t for t in (self._prompt, self._watch) if t is not None and not t.done()]
        self._prompt = self._watch = None
        shared, self.shared = self.shared, None
        if shared is not None:
            await POOL.release(shared, self)  # the process stays for the chats still on it
        elif peer is not None:
            await peer.close()
        delivery, self._delivery = self._delivery, None
        if delivery is not None and delivery.release is not None:
            with contextlib.suppress(Exception):
                delivery.release()
        if self._tool_free_dir is not None:
            shutil.rmtree(self._tool_free_dir, ignore_errors=True)
            self._tool_free_dir = None
        for t in tasks:
            t.cancel()
            with contextlib.suppress(BaseException):
                await t

    async def _watch_exit(self, peer: StdioPeer) -> None:
        await peer.closed.wait()
        for task in list(self._asking.values()):
            task.cancel()
        if self._turn_open:
            self._flush()
            self._end(
                TurnEnd(
                    TurnOutcome.CANCELLATION if self._interrupting else TurnOutcome.FAILURE,
                    error=None if self._interrupting else peer.failure_text(),
                    session_id=self.session_id,
                )
            )

    # ------------------------------------------------------------------ turns

    async def query(self, text: str) -> None:
        if self.peer is None or not self.peer.running or not self.session_id:
            # the process died after its last turn: start another and reopen the session
            await self.disconnect()
            self.resume = self.session_id or self.resume
            await self.connect()
        assert self.peer is not None
        self._begin()
        self._interrupting = False
        self._started_at = time.monotonic()
        self._out.put_nowait(SessionStarted(self.session_id))
        notes, self._notes = self._notes, []
        self._emit(*notes)
        blocks: list[dict[str, Any]] = []
        if self._fresh and self.system_prompt and self._prepend:
            # no place of this agent's own took the instructions (pepo.agents.acp_instructions):
            # a new session reads them ahead of its first message
            blocks.append({"type": "text", "text": self.system_prompt})
        self._fresh = False
        self._quota = None
        self._stopped_for_tool = False
        carried, self._carry = self._carry, []
        for note in carried:
            blocks.append({"type": "text", "text": note})
        blocks.append({"type": "text", "text": text})
        self._prompt = asyncio.get_running_loop().create_task(self._run_prompt(self.peer, blocks))

    async def _run_prompt(self, peer: StdioPeer, blocks: list[dict[str, Any]]) -> None:
        try:
            res = await peer.request(
                "session/prompt", {"sessionId": self.session_id, "prompt": blocks}
            )
        except PeerClosed:
            return  # _watch_exit ends the turn
        except RpcFailure as e:
            self._flush()
            quota = acp_dialects.prompt_failure(
                self.shape, e.code, str(e), getattr(e, "data", None)
            )
            if quota is not None:
                self._end(self._turn_end(TurnOutcome.FAILURE, self._quota_words(quota)))
                return
            self._end(self._turn_end(TurnOutcome.FAILURE, str(e) or "the prompt was refused"))
            return
        stop = (res or {}).get("stopReason") if isinstance(res, dict) else None
        self._flush()
        if self._stopped_for_tool:
            self._end(
                self._turn_end(
                    TurnOutcome.FAILURE,
                    f"pepo stopped {self.display}: it tried to use a tool in a run that needs none",
                )
            )
        elif self._quota is not None:
            self._end(self._turn_end(TurnOutcome.FAILURE, self._quota_words(self._quota)))
        elif stop == "cancelled":
            self._end(self._turn_end(TurnOutcome.CANCELLATION))
        elif stop in _STOP_ERRORS:
            self._end(self._turn_end(TurnOutcome.FAILURE, _STOP_ERRORS[stop]))
        else:
            self._end(self._turn_end(TurnOutcome.SUCCESS))

    def _quota_words(self, quota: acp_dialects.QuotaFailure) -> str:
        """A usage limit as the turn's failure, with when it resets if the agent said."""
        window = " weekly" if quota.window == "weekly" else ""
        said = f" ({quota.detail[:300]})" if quota.detail else ""
        self._emit(
            (
                "system",
                {
                    "text": f"{self.display} reached its{window} usage limit."
                    + acp_dialects.describe_reset(quota.resets_at),
                    "level": "warning",
                    "usage_limit": {"resets_at": quota.resets_at, "window": quota.window},
                },
            )
        )
        return (
            f"{self.display} reached its{window} usage limit."
            f"{acp_dialects.describe_reset(quota.resets_at)}{said}"
        )

    def _helpers(self, updates: list[acp_dialects.HelperUpdate]) -> None:
        """Subagents and background tasks this agent reports its own way: the chat says when one
        starts or ends, and carries the roster (pepo.chat.acp_dialects)."""
        for update in updates:
            words = self.roster.apply(update)
            if words:
                self._flush()
                self._emit(("system", {"text": words, "helpers": self.roster.snapshot()}))

    def _turn_end(self, outcome: TurnOutcome, error: str | None = None) -> TurnEnd:
        for tid in list(self._tools):  # a tool the agent never closed
            self._tools.pop(tid)
            if outcome != TurnOutcome.SUCCESS:
                self._emit(tool_result(tid, "interrupted", is_error=True))
        running = self.roster.running()
        if running:
            names = ", ".join(h.label or h.id for h in running[:5])
            more = f" and {len(running) - 5} more" if len(running) > 5 else ""
            self._emit(
                (
                    "system",
                    {
                        "text": f"Still running after this turn: {names}{more}",
                        "helpers": self.roster.snapshot(),
                    },
                )
            )
        self.roster.settle_turn(outcome == TurnOutcome.SUCCESS)
        return TurnEnd(
            outcome,
            error=error,
            session_id=self.session_id,
            duration_ms=int((time.monotonic() - self._started_at) * 1000),
            cost_usd=self._cost,
        )

    async def interrupt(self) -> None:
        self._interrupting = True
        for task in list(self._asking.values()):
            task.cancel()
        if self.peer is not None and self.peer.running and self.session_id and self._turn_open:
            self.peer.notify("session/cancel", {"sessionId": self.session_id})

    # ------------------------------------------------------------------ updates

    def _flush(self) -> None:
        thought, self._thought = "".join(self._thought), []
        text, self._text = "".join(self._text), []
        if thought.strip():
            self._emit(("thinking", {"text": thought}))
        if text.strip():
            self._emit(("assistant_text", {"text": text}))

    async def _on_notification(self, method: str, params: Any) -> None:
        if method != "session/update" or not isinstance(params, dict):
            if not self._replaying and self._turn_open:
                # an agent's own notification (OpenCode's child sessions)
                self._helpers(acp_dialects.notification(self.shape, method, params))
            return
        if self._replaying or not self._turn_open:
            return  # history replayed by session/load, or chatter outside a turn
        if params.get("sessionId") not in (None, self.session_id):
            return
        update = params.get("update")
        if not isinstance(update, dict):
            return
        kind = update.get("sessionUpdate")
        if self.tool_free and kind in ("tool_call", "tool_call_update"):
            # stopAtToolWork (acp-tool-free-run.ts:96-109): a run that needs no tools is stopped
            # at its first tool call
            if not self._stopped_for_tool:
                self._stopped_for_tool = True
                if self.peer is not None and self.peer.running and self.session_id:
                    self.peer.notify("session/cancel", {"sessionId": self.session_id})
            return
        if kind in ("tool_call", "tool_call_update"):
            tid = str(update.get("toolCallId") or "")
            merged = {
                **self._tools.get(tid, {}),
                **{k: v for k, v in update.items() if v is not None},
            }
            name, inp = tool_input(merged)
            self._helpers(acp_dialects.tool_update(self.shape, merged, name, inp))
        else:
            self._helpers(acp_dialects.session_update(self.shape, update))
        match kind:
            case "agent_message_chunk":
                if self._thought:
                    self._flush()
                chunk = content_text(update.get("content"))
                notice = acp_dialects.reply_notice(self.shape, chunk)
                if notice is not None:
                    self._quota = notice  # the agent's own notice, not the model's reply
                    return
                self._text.append(chunk)
            case "agent_thought_chunk":
                if self._text:
                    self._flush()
                self._thought.append(content_text(update.get("content")))
            case "tool_call":
                self._flush()
                self._tool_call(update)
            case "tool_call_update":
                self._flush()
                self._tool_update(update)
            case "plan":
                self._flush()
                entries = [e for e in update.get("entries") or [] if isinstance(e, dict)]
                marks = {"completed": "x", "in_progress": "~"}
                lines = [
                    f"[{marks.get(str(e.get('status')), ' ')}] {e.get('content')}" for e in entries
                ]
                if lines:
                    self._emit(("system", {"text": "plan\n" + "\n".join(lines), "plan": entries}))
            case "usage_update":
                cost = update.get("cost")
                if isinstance(cost, dict) and str(cost.get("currency", "USD")).upper() == "USD":
                    amount = cost.get("amount")
                    self._cost = float(amount) if isinstance(amount, int | float) else self._cost

    def _tool_call(self, call: dict[str, Any]) -> None:
        tid = str(call.get("toolCallId") or "")
        if not tid:
            return
        seen = tid in self._tools
        self._tools[tid] = {**self._tools.get(tid, {}), **call}
        if not seen:
            name, inp = tool_input(self._tools[tid])
            self._emit(tool_use(tid, name, inp))
        self._tool_done(tid, call)

    def _tool_update(self, call: dict[str, Any]) -> None:
        tid = str(call.get("toolCallId") or "")
        if not tid:
            return
        if tid not in self._tools:
            self._tool_call(call)
            return
        self._tools[tid].update({k: v for k, v in call.items() if v is not None})
        self._tool_done(tid, call)

    def _tool_done(self, tid: str, call: dict[str, Any]) -> None:
        status = call.get("status")
        if status not in ("completed", "failed"):
            return
        merged = self._tools.pop(tid, call)
        text = content_text(merged.get("content"))
        if not text and merged.get("rawOutput") is not None:
            raw = merged["rawOutput"]
            text = raw if isinstance(raw, str) else content_text(raw) or str(raw)
        self._emit(tool_result(tid, text, is_error=status == "failed"))

    # ------------------------------------------------------------------ requests

    def _request_id(self, wanted: Any) -> str:
        rid = str(wanted or "acp-request")
        n, base = 1, rid
        while rid in self._request_ids:
            n += 1
            rid = f"{base}:{n}"
        self._request_ids.add(rid)
        return rid

    async def _ask(self, tool: str, inp: dict[str, Any], ctx: RequestContext) -> Reply:
        task = asyncio.current_task()
        if task is not None:
            self._asking[ctx.tool_use_id] = task
        try:
            reply = await self.can_use_tool(tool, inp, ctx)
        except asyncio.CancelledError:
            if task is not None:
                task.uncancel()  # the card is closed; the request still gets its answer
            return Reply("cancel")
        finally:
            self._asking.pop(ctx.tool_use_id, None)
        return reply if isinstance(reply, Reply) else Reply("cancel")

    async def _on_request(self, method: str, params: Any) -> Any:
        if method != "session/request_permission" or not isinstance(params, dict):
            raise method_not_found(method)
        options = [o for o in params.get("options") or [] if isinstance(o, dict)]
        call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        tid = str(call.get("toolCallId") or "")
        merged = {**self._tools.get(tid, {}), **{k: v for k, v in call.items() if v is not None}}
        name, inp = tool_input(merged)
        self._flush()
        if self.tool_free:
            # "A tool-free run turns every permission request down" (acp-tool-free-run.ts:73-90)
            return pick_option(options, Reply("deny"))
        if self.self_approve and not is_choice_request(options):
            return pick_option(options, Reply("allow"))
        rid = self._request_id(tid)
        if is_choice_request(options):
            question = str(merged.get("title") or name)
            asked = {
                "questions": [
                    {
                        "question": question,
                        "header": name,
                        "options": [
                            {"label": str(o.get("name") or o.get("optionId"))} for o in options
                        ],
                        "multiSelect": False,
                    }
                ]
            }
            reply = await self._ask("AskUserQuestion", asked, RequestContext(rid))
            picked = next(iter((reply.answers or {}).values()), None)
            picked = picked[0] if isinstance(picked, list) and picked else picked
            for o in options:
                if reply.kind == "answers" and str(o.get("name") or o.get("optionId")) == picked:
                    return {"outcome": {"outcome": "selected", "optionId": o.get("optionId")}}
            return {"outcome": {"outcome": "cancelled"}}
        reply = await self._ask(name, inp, RequestContext(rid, title=merged.get("title") or None))
        why = deny_text(reply)
        if why:
            # ACP's answer is one option id: the reason goes with the person's next message
            self._carry.append(why)
        return pick_option(options, reply)
