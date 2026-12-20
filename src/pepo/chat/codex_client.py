"""A Codex chat: one `codex app-server` process per chat, driven over its JSON-RPC protocol
(docs/10-p5.html section 1).

The protocol was read from codex-cli 0.178.0 itself (`codex app-server generate-json-schema`), not
from memory; the methods used here are initialize, thread/start, thread/resume, turn/start,
turn/steer, turn/interrupt, the item/* and turn/* notifications and the server's approval requests.
orca drives Codex the same way: tmp/orca/src/main/codex/app-server/ (connection, handshake) and
tmp/orca/src/main/codex/structured/ (threads, turns, prompts, items). Rules taken from there are
cited where they are used.

What a chat's permission mode means for Codex is orca's table
(tmp/orca/src/shared/agent-launch/permissions/codex-permission-policy.ts:20-47): every field is
stated on the thread so the person's config.toml cannot widen it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import time
from typing import Any

from pepo.agents import launch_env as launching
from pepo.agents.catalog import get_spec, resolve_executable
from pepo.agents.stdio_rpc import PeerClosed, RpcFailure, StdioPeer, method_not_found
from pepo.contracts.status import TurnOutcome

from . import codex_items as items
from .provider import (
    CanUseTool,
    ProviderClient,
    Reply,
    RequestContext,
    SessionStarted,
    TurnEnd,
    deny_text,
    full_env,
)

log = logging.getLogger("pepo.chat.codex")

HANDSHAKE_TIMEOUT_S = 30.0
THREAD_TIMEOUT_S = 60.0
CLIENT_INFO = {"name": "pepo", "title": "pepo", "version": "1"}

# codex-permission-policy.ts:20-47. Codex has no edits-only mode: everything but auto and full
# access asks, in a read-only sandbox, so an edit or a command outside it needs an approval.
_FULL_ACCESS = {"approvalPolicy": "never", "sandbox": "danger-full-access"}
_ASK = {"approvalPolicy": "on-request", "sandbox": "read-only", "approvalsReviewer": "user"}
_AUTO = {
    "approvalPolicy": "on-request",
    "sandbox": "workspace-write",
    "approvalsReviewer": "auto_review",
}


# v2.14: a read-only Codex run (a bot's Look around or Tidy up): no plugins, no web search, and
# for a reply-only run every tool and configured hook off for its thread
# (codex-structured-read-only.ts:25-55 REPLY_ONLY_FEATURES_OFF, codexReadOnlyThreadConfig)
REPLY_ONLY_FEATURES_OFF = (
    "hooks",
    "shell_tool",
    "unified_exec",
    "view_image",
    "image_generation",
    "apps",
    "browser_use",
    "in_app_browser",
    "computer_use",
    "multi_agent",
    "memories",
)
MCP_NOT_OFF = (
    "pepo couldn't turn off this Codex's MCP servers, so it won't start a read-only run with them."
)
# layers Codex loads over a thread's own config, so a server they turn on stays on (:60-63)
_LAYERS_OVER_THREAD = ("legacyManagedConfigTomlFromFile", "legacyManagedConfigTomlFromMdm")
_SERVER_NAME = re.compile(r"^[A-Za-z0-9_-]+$")


def read_only_thread_config(reply_only: bool) -> dict[str, Any]:
    config: dict[str, Any] = {"features.plugins": False, "web_search": "disabled"}
    if reply_only:
        config.update({f"features.{name}": False for name in REPLY_ONLY_FEATURES_OFF})
    return config


def permission_policy(mode: str) -> dict[str, str]:
    if mode == "bypassPermissions":
        return dict(_FULL_ACCESS)
    return dict(_AUTO if mode == "auto" else _ASK)


# Root options of `codex` a chat may keep from the person's Arguments; permissions are set on the
# thread, never by flags. orca: codexStructuredLaunchArgs
# (tmp/orca/src/main/codex/structured/launch/codex-structured-launch-args.ts:6-112).
_VALUE_OPTIONS = frozenset(
    {"-c", "--config", "--enable", "--disable", "-m", "--model", "--local-provider"}
)
_DROPPED_VALUE_OPTIONS = frozenset(
    {
        "-a",
        "--ask-for-approval",
        "-s",
        "--sandbox",
        "-p",
        "--profile",
        "-C",
        "--cd",
        "--add-dir",
        "-i",
        "--image",
        "--remote",
        "--remote-auth-token-env",
    }
)
_SHORT_VALUE_OPTIONS = ("-a", "-c", "-m", "-s", "-p", "-C", "-i")
_PASSTHROUGH_SWITCHES = frozenset({"--search", "--oss", "--no-alt-screen", "--no-daemon"})
_PERMISSION_CONFIG_ROOTS = (
    "approval_policy",
    "sandbox_mode",
    "approvals_reviewer",
    "sandbox_workspace_write",
)


def structured_args(tokens: list[str]) -> list[str]:
    """The person's Codex Arguments as a chat takes them: config, feature and model options stay,
    everything that names a permission, a folder, an image or a prompt is left out."""
    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if tok == "--":
            break
        if tok.startswith("--"):
            name, eq, inline = tok.partition("=")
        elif len(tok) > 2 and tok[:2] in _SHORT_VALUE_OPTIONS:
            # clap drops one `=` after a short flag, so `-c=k=v` carries `k=v`
            name, eq, inline = tok[:2], "=", tok[2:].removeprefix("=")
        else:
            name, eq, inline = tok, "", ""
        if name in _PASSTHROUGH_SWITCHES and not eq:
            out.append(tok)
            continue
        if name in _VALUE_OPTIONS or name in _DROPPED_VALUE_OPTIONS:
            value = inline if eq else (tokens[i] if i < len(tokens) else "")
            if not eq:
                i += 1
            if name in _DROPPED_VALUE_OPTIONS or not value:
                continue
            if name in ("-c", "--config"):
                root = value.split("=", 1)[0].strip().split(".")[0]
                if root in _PERMISSION_CONFIG_ROOTS:
                    continue
            out += [name, value]
    return out


class CodexClient(ProviderClient):
    name = "codex"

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
        self.model = model
        self.system_prompt = system_prompt
        self.resume = resume
        self.env = env
        self.can_use_tool = can_use_tool
        self.peer: StdioPeer | None = None
        self.thread_id: str | None = None
        self.turn_id: str | None = None
        self._turn_started_at = 0.0
        self._last_error: str | None = None
        self._usage: dict[str, Any] | None = None
        self._tools = items.ItemTranslator()
        self._request_ids: set[str] = set()
        self._asking: dict[str, asyncio.Task[Any]] = {}
        self._interrupting = False
        self._watch: asyncio.Task[None] | None = None
        self._steers: set[asyncio.Task[None]] = set()
        # v2.14 tool policies (pepo.chat.tool_policy.sdk_tools): [] is "none", a reply-only run;
        # a list is "read_only"; None is an ordinary chat
        self.reply_only = tools == []
        self.read_only = tools is not None

    # ------------------------------------------------------------------ lifecycle

    def _argv(self) -> list[str]:
        spec = get_spec(self.agent)
        settings = launching.chat_launch_settings(self.agent, self.env)
        base = resolve_executable(spec, command=settings.command)
        return [*base, *structured_args(settings.args), "app-server"]

    async def connect(self) -> None:
        env = full_env(launching.chat_env(self.agent, self.env))
        self.peer = StdioPeer(
            self._argv(),
            cwd=self.cwd,
            env=env,
            on_request=self._on_request,
            on_notification=self._on_notification,
            name="codex app-server",
            jsonrpc_member=False,  # Codex's wire format leaves it out
        )
        await self.peer.start()
        self._watch = asyncio.get_running_loop().create_task(self._watch_exit(self.peer))
        try:
            # codex-app-server-handshake.ts:9-22
            await self.peer.request(
                "initialize",
                {"clientInfo": CLIENT_INFO, "capabilities": {"experimentalApi": True}},
                HANDSHAKE_TIMEOUT_S,
            )
            self.peer.notify("initialized")
            await self._open_thread()
        except BaseException:
            await self.disconnect()
            raise

    def _command_env(self) -> dict[str, str]:
        """What every command Codex runs must have: the chat's own pepo identity (socket, caller,
        token) and `pepo` on the PATH. Codex builds a command's environment itself: it starts a
        login shell and by default leaves out variables named like secrets (…TOKEN…), so the
        process environment alone does not reach `pepo orchestration ...` (hands-on, docs/10
        section 7). Set keys are merged after that filter. orca: shellEnvironmentSetConfig
        (tmp/orca/src/main/codex/structured/threads/codex-structured-thread-open.ts:80-86)."""
        env = {k: v for k, v in self.env.items() if k.startswith("PEPO_") and v}
        home = env.get("PEPO_HOME") or os.environ.get("PEPO_HOME")
        bin_dir = os.path.join(home, "bin") if home else None
        if bin_dir and os.path.isdir(bin_dir):
            rest = [p for p in os.environ.get("PATH", os.defpath).split(os.pathsep) if p != bin_dir]
            env["PATH"] = os.pathsep.join([bin_dir, *rest])
        return env

    async def _open_thread(self) -> None:
        assert self.peer is not None
        params: dict[str, Any] = {"cwd": self.cwd, **permission_policy(self.permission_mode)}
        config: dict[str, Any] = {
            f"shell_environment_policy.set.{k}": v for k, v in self._command_env().items()
        }
        if self.read_only:
            config.update(read_only_thread_config(self.reply_only))
            config.update(await self._mcp_servers_off())
        if config:
            params["config"] = config
        if self.reply_only and not self.resume:
            # a tool-free thread is never saved (codex-structured-launch-resolution.ts:254)
            params["ephemeral"] = True
        if self.model:
            params["model"] = self.model
        if self.system_prompt:
            # tmp/orca/src/main/codex/structured/threads/codex-structured-thread-open.ts:129
            params["developerInstructions"] = self.system_prompt
        if self.resume:
            res = await self.peer.request(
                "thread/resume", {"threadId": self.resume, **params}, THREAD_TIMEOUT_S
            )
        else:
            res = await self.peer.request("thread/start", params, THREAD_TIMEOUT_S)
        thread = (res or {}).get("thread") or {}
        self.thread_id = thread.get("id") or self.resume
        if not self.thread_id:
            raise RuntimeError("codex app-server opened no thread")

    async def _mcp_servers_off(self) -> dict[str, bool]:
        """`mcp_servers.<name>.enabled = false` for every MCP server this app-server would load
        from the chat's folder: there is no one switch for all of them, and a tool a server marks
        read-only would otherwise run without an approval to refuse. Raises when that cannot be
        read, or when a managed layer above the thread's own config turns a server on, so a
        read-only run never starts with them (orca codexReadOnlyMcpOff,
        tmp/orca/src/main/codex/structured/prompts/codex-structured-read-only.ts:63-110)."""
        assert self.peer is not None
        try:
            res = await self.peer.request("config/read", {"cwd": self.cwd}, THREAD_TIMEOUT_S)
        except (RpcFailure, TimeoutError) as e:
            raise RuntimeError(MCP_NOT_OFF) from e
        config = res.get("config") if isinstance(res, dict) else None
        origins = res.get("origins") if isinstance(res, dict) else None
        if not isinstance(config, dict) or not isinstance(origins, dict):
            raise RuntimeError(MCP_NOT_OFF)
        servers = config.get("mcp_servers") or {}
        if not isinstance(servers, dict):
            raise RuntimeError(MCP_NOT_OFF)
        for name in servers:
            origin = origins.get(f"mcp_servers.{name}.enabled")
            layer = origin.get("name") if isinstance(origin, dict) else None
            kind = layer.get("type") if isinstance(layer, dict) else None
            if not _SERVER_NAME.match(name) or kind in _LAYERS_OVER_THREAD:
                raise RuntimeError(MCP_NOT_OFF)
        return {f"mcp_servers.{name}.enabled": False for name in servers}

    async def disconnect(self) -> None:
        for task in list(self._asking.values()):
            task.cancel()
        self._asking.clear()
        peer, self.peer = self.peer, None
        watch, self._watch = self._watch, None
        if peer is not None:
            await peer.close()
        if watch is not None and not watch.done():
            watch.cancel()
            with contextlib.suppress(BaseException):
                await watch

    # ------------------------------------------------------------------ turns

    async def query(self, text: str) -> None:
        if self.peer is None or not self.peer.running or not self.thread_id:
            # the process died after its last turn (a crash, a kill): start another on the same
            # thread, as a chat released by the service does
            await self.disconnect()
            self.resume = self.thread_id or self.resume
            await self.connect()
        assert self.peer is not None
        self._begin()
        self._interrupting = False
        self._last_error = None
        self.turn_id = None
        self._turn_started_at = time.monotonic()
        self._out.put_nowait(SessionStarted(self.thread_id))
        res = await self.peer.request(
            "turn/start",
            {"threadId": self.thread_id, "input": [items.text_input(text)]},
            THREAD_TIMEOUT_S,
        )
        turn = (res or {}).get("turn") or {}
        self.turn_id = self.turn_id or turn.get("id")

    async def _watch_exit(self, peer: StdioPeer) -> None:
        """A process that dies mid-turn ends the turn as a failure instead of hanging it."""
        await peer.closed.wait()
        for task in list(self._asking.values()):
            task.cancel()  # nobody is left to hear an answer: close the cards
        if self._turn_open:
            self._end(
                TurnEnd(
                    TurnOutcome.CANCELLATION if self._interrupting else TurnOutcome.FAILURE,
                    error=None if self._interrupting else peer.failure_text(),
                    session_id=self.thread_id,
                )
            )

    async def interrupt(self) -> None:
        self._interrupting = True
        for task in list(self._asking.values()):
            task.cancel()
        if self.peer is None or not self.peer.running or not self.thread_id:
            return
        if not self.turn_id:
            for _ in range(20):  # turn/start has not answered yet
                await asyncio.sleep(0.05)
                if self.turn_id or not self._turn_open:
                    break
        if not self.turn_id or not self._turn_open:
            return
        with contextlib.suppress(RpcFailure, PeerClosed, TimeoutError):
            await self.peer.request(
                "turn/interrupt", {"threadId": self.thread_id, "turnId": self.turn_id}, 10.0
            )

    # ------------------------------------------------------------------ notifications

    def _ours(self, params: Any) -> bool:
        tid = params.get("threadId") if isinstance(params, dict) else None
        return tid is None or tid == self.thread_id

    async def _on_notification(self, method: str, params: Any) -> None:
        if not isinstance(params, dict) or not self._ours(params):
            return  # a subagent's thread reports through its parent's items
        match method:
            case "turn/started":
                turn = params.get("turn") or {}
                self.turn_id = turn.get("id") or self.turn_id
            case "item/started":
                self._emit(*self._tools.started(params.get("item") or {}))
            case "item/completed":
                self._emit(*self._tools.completed(params.get("item") or {}))
            case "thread/tokenUsage/updated":
                usage = params.get("tokenUsage")
                self._usage = usage if isinstance(usage, dict) else self._usage
            case "thread/compacted":
                self._emit(("system", {"text": "conversation compacted"}))
            case "error":
                err = params.get("error") or {}
                text = items.error_text(err)
                if params.get("willRetry"):
                    self._emit(("system", {"text": f"retrying: {text}", "level": "warning"}))
                else:
                    self._last_error = text
            case "serverRequest/resolved":
                # settled without us (another client, Codex's own timeout): close our card.
                # After our own answer the request is no longer being served and this does nothing.
                if self.peer is not None:
                    self.peer.cancel_serving(params.get("requestId"))
            case "turn/completed":
                self._turn_completed(params.get("turn") or {})

    def _turn_completed(self, turn: dict[str, Any]) -> None:
        status = turn.get("status")
        error = None
        if status == "completed":
            outcome = TurnOutcome.SUCCESS
        elif status == "interrupted":
            outcome = TurnOutcome.CANCELLATION
        else:
            outcome = TurnOutcome.FAILURE
            error = (
                items.error_text(turn.get("error") or {}) or self._last_error or "the turn failed"
            )
        duration = turn.get("durationMs")
        self._end(
            TurnEnd(
                outcome,
                error=error,
                session_id=self.thread_id,
                duration_ms=duration
                if isinstance(duration, int)
                else int((time.monotonic() - self._turn_started_at) * 1000),
                usage=items.usage_summary(self._usage),
            )
        )

    # ------------------------------------------------------------------ server requests

    def _request_id(self, wanted: Any) -> str:
        rid = str(wanted or "codex-request")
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

    def _steer_later(self, text: str | None) -> None:
        """Codex's decisions carry no words, so a deny's reason goes in as input to the same turn
        (turn/steer), right after the decision itself is answered. orca mails it instead
        (worker-approval-answer.ts:203-246); a chat has the turn open, so pepo says it there."""
        if text:
            task = asyncio.get_running_loop().create_task(self._steer(text))
            self._steers.add(task)
            task.add_done_callback(self._steers.discard)

    async def _steer(self, text: str) -> None:
        if self.peer is None or not self.turn_id or not self.thread_id or not self._turn_open:
            return
        with contextlib.suppress(RpcFailure, PeerClosed, TimeoutError):
            await self.peer.request(
                "turn/steer",
                {
                    "threadId": self.thread_id,
                    "expectedTurnId": self.turn_id,
                    "input": [items.text_input(text)],
                },
                10.0,
            )

    async def _on_request(self, method: str, params: Any) -> Any:
        params = params if isinstance(params, dict) else {}
        match method:
            case "item/commandExecution/requestApproval":
                rid = self._request_id(params.get("approvalId") or params.get("itemId"))
                reply = await self._ask(
                    "Bash",
                    items.command_input(params),
                    RequestContext(rid, description=params.get("reason") or None),
                )
                self._steer_later(deny_text(reply))
                return {"decision": items.decision(reply)}
            case "item/fileChange/requestApproval":
                rid = self._request_id(params.get("itemId"))
                reply = await self._ask(
                    "Edit",
                    self._tools.file_change_input(params),
                    RequestContext(
                        rid,
                        description=params.get("reason") or None,
                        blocked_path=params.get("grantRoot") or None,
                    ),
                )
                self._steer_later(deny_text(reply))
                return {"decision": items.decision(reply)}
            case "item/permissions/requestApproval":
                rid = self._request_id(params.get("itemId"))
                wanted = params.get("permissions") or {}
                reply = await self._ask(
                    "RequestPermissions",
                    {"permissions": wanted, "description": params.get("reason") or ""},
                    RequestContext(rid, description=params.get("reason") or None),
                )
                self._steer_later(deny_text(reply, what="these permissions"))
                return {
                    "permissions": wanted if reply.allowed else {},
                    "scope": "session" if reply.kind == "allow_session" else "turn",
                }
            case "item/tool/requestUserInput":
                rid = self._request_id(params.get("itemId"))
                inp = items.user_input_questions(params)
                reply = await self._ask("AskUserQuestion", inp, RequestContext(rid))
                return {"answers": items.user_input_answers(inp, reply)}
            case "mcpServer/elicitation/request":
                return await self._elicitation(params)
            case "applyPatchApproval":
                rid = self._request_id(params.get("callId"))
                reply = await self._ask(
                    "Edit",
                    items.legacy_patch_input(params),
                    RequestContext(rid, description=params.get("reason") or None),
                )
                return {"decision": items.legacy_decision(reply)}
            case "execCommandApproval":
                rid = self._request_id(params.get("approvalId") or params.get("callId"))
                reply = await self._ask(
                    "Bash",
                    items.legacy_command_input(params),
                    RequestContext(rid, description=params.get("reason") or None),
                )
                return {"decision": items.legacy_decision(reply)}
            case "item/tool/call":
                # pepo registers no dynamic tools (docs/10 section 5: orchestration stays a CLI)
                return {
                    "contentItems": [{"type": "inputText", "text": "pepo offers no such tool"}],
                    "success": False,
                }
        raise method_not_found(method)

    async def _elicitation(self, params: dict[str, Any]) -> dict[str, Any]:
        """An MCP server asks the person something through Codex. A form with fields is a question
        card (one question per field); a form without, and a URL, is an approval card.
        orca: tmp/orca/src/main/codex/structured/prompts/codex-mcp-form-elicitation.ts and
        codex-structured-prompt-replies.ts:94-106 (the accept / cancel reply)."""
        rid = self._request_id(
            params.get("elicitationId") or f"elicitation-{len(self._request_ids)}"
        )
        server = str(params.get("serverName") or "mcp")
        message = str(params.get("message") or "")
        form = items.elicitation_questions(params)
        if form is not None:
            reply = await self._ask(
                "AskUserQuestion", form, RequestContext(rid, display_name=f"{server} (MCP)")
            )
            if reply.kind != "answers":
                return {"action": "cancel", "content": None}
            return {"action": "accept", "content": items.elicitation_content(params, form, reply)}
        inp: dict[str, Any] = {"description": message, "server": server}
        if params.get("url"):
            inp["url"] = params["url"]
        reply = await self._ask(
            f"mcp__{server}__elicitation", inp, RequestContext(rid, description=message or None)
        )
        if not reply.allowed:
            return {
                "action": "cancel",
                "content": None,
                "_meta": {"codex_approval_cancellation_reason": "user"},
            }
        meta = {"persist": "session"} if reply.kind == "allow_session" else None
        return {"action": "accept", "content": None, "_meta": meta}
