"""FakeClaudeTransport: a token-free stand-in for the Claude Code CLI under ClaudeSDKClient.

It speaks the CLI's stream-json + control protocol (the SDK's custom Transport extension point,
P0 S4), so pepo's chat code runs unchanged without the CLI, the network or tokens. pepo selects it
when a chat's agent is "fake" or the daemon (or the chat's env) has PEPO_CHAT_FAKE=1.

Each user message is a script, one directive per line:

  !say <text>        assistant text
  !think <text>      a thinking block
  !bash <command>    tool_use Bash. Asks permission first (can_use_tool, with an addRules
                     suggestion for this command) unless the permission mode is acceptEdits or
                     bypassPermissions or a session rule already allows it; on allow it really runs
                     the command (updated input wins) with /bin/sh in the chat's cwd and env and
                     returns stdout+stderr as the tool_result (is_error when the exit code is not
                     0). This is how `pepo bot reply` style CLI flows get tested without tokens.
  !ask <q>|<a>|<b>   AskUserQuestion with one single-select question and options a, b, ...
  !multi <q>|<a>|<b> the same with multiSelect
  !sleep <seconds>   wait (to test interrupt and queued sends)
  !fail <message>    end the turn as a failure (result is_error, subtype error_during_execution)

A message with no directive line gets an echo reply: "echo: <text>". Lines that are not
directives are ignored when the message has at least one directive.

interrupt: pending can_use_tool requests get a control_cancel_request (as the real CLI does), the
running script stops, an open tool gets an is_error tool_result, and the turn ends with a result
subtype "error_during_execution", terminal_reason "aborted_tools" (shape seen in the S4 traces).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import uuid
from collections.abc import AsyncIterator
from typing import Any

from claude_agent_sdk._internal.transport import Transport  # "exposed for custom transports"

FAKE_MODEL = "fake-model"
FAKE_TOOLS = ["Bash", "AskUserQuestion"]
BASH_TIMEOUT_S = 60.0
NO_ASK_MODES = frozenset({"acceptEdits", "bypassPermissions"})


def wants_fake(agent: str, env: dict[str, str] | None = None) -> bool:
    if agent == "fake":
        return True
    if os.environ.get("PEPO_CHAT_FAKE") == "1":
        return True
    return bool(env and env.get("PEPO_CHAT_FAKE") == "1")


def parse_script(text: str) -> list[tuple[str, str]]:
    """[(directive, argument)]; [("echo", text)] when no line is a directive."""
    steps: list[tuple[str, str]] = []
    for line in text.splitlines():
        s = line.strip()
        if not s.startswith("!"):
            continue
        name, _, arg = s[1:].partition(" ")
        if name in ("say", "think", "bash", "ask", "multi", "sleep", "fail"):
            steps.append((name, arg.strip()))
    return steps or [("echo", text)]


class _Aborted(Exception):
    pass


class FakeClaudeTransport(Transport):
    def __init__(
        self,
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        permission_mode: str = "default",
        model: str | None = None,
        session_id: str | None = None,
    ) -> None:
        self.cwd = cwd or os.getcwd()
        self.env = dict(env or {})
        self.permission_mode = permission_mode
        self.model = model or FAKE_MODEL
        self.session_id = session_id or str(uuid.uuid4())  # resume keeps the id, like the CLI
        self.out: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self.session_rules: list[dict[str, Any]] = []  # addRules with destination "session"
        self.pre_tool_use_ids: list[str] = []  # SDK hook callbacks, from initialize
        self.turn: asyncio.Task[None] | None = None
        self.turns = 0
        self.interrupts = 0
        self.ready = False
        self.prompts: list[str] = []

    # ------------------------------------------------------------------ Transport

    async def connect(self) -> None:
        self.ready = True

    def is_ready(self) -> bool:
        return self.ready

    async def end_input(self) -> None:
        pass

    async def close(self) -> None:
        self.ready = False
        if self.turn and not self.turn.done():
            self.turn.cancel()
            with contextlib.suppress(BaseException):
                await self.turn
        await self.out.put(None)

    async def read_messages(self) -> AsyncIterator[dict[str, Any]]:
        while (m := await self.out.get()) is not None:
            yield m

    async def write(self, data: str) -> None:
        for line in data.splitlines():
            if line.strip():
                await self._on_frame(json.loads(line))

    # ------------------------------------------------------------------ protocol

    async def _emit(self, frame: dict[str, Any]) -> None:
        await self.out.put(frame)

    async def _on_frame(self, f: dict[str, Any]) -> None:
        t = f.get("type")
        if t == "control_request":
            req = f["request"]
            sub = req.get("subtype")
            resp: dict[str, Any] = {}
            if sub == "initialize":
                # PreToolUse callbacks run before permission rules and can_use_tool, as in the CLI
                self.pre_tool_use_ids = [
                    cid
                    for m in ((req.get("hooks") or {}).get("PreToolUse") or [])
                    for cid in (m.get("hookCallbackIds") or [])
                ]
                resp = {"commands": [], "models": [], "pid": 0, "hook_on_failure_supported": True}
            elif sub == "set_permission_mode":
                self.permission_mode = req.get("mode") or self.permission_mode
            elif sub == "set_model":
                self.model = req.get("model") or FAKE_MODEL
            await self._emit(
                {
                    "type": "control_response",
                    "response": {
                        "subtype": "success",
                        "request_id": f["request_id"],
                        "response": resp,
                    },
                }
            )
            if sub == "interrupt":
                await self._interrupt()
        elif t == "control_response":
            r = f["response"]
            fut = self.pending.pop(r["request_id"], None)
            if fut and not fut.done():
                if r.get("subtype") == "error":
                    fut.set_result({"behavior": "deny", "message": r.get("error", "error")})
                else:
                    fut.set_result(r.get("response") or {})
        elif t == "user":
            content = f["message"]["content"]
            text = content if isinstance(content, str) else _text_of(content)
            self.prompts.append(text)
            # One turn at a time, like the CLI: a message sent mid-turn runs after it.
            prev = self.turn
            self.turn = asyncio.get_running_loop().create_task(self._run(text, prev))

    async def _interrupt(self) -> None:
        self.interrupts += 1
        for rid, fut in list(self.pending.items()):
            self.pending.pop(rid, None)
            if not fut.done():
                fut.cancel()
            await self._emit({"type": "control_cancel_request", "request_id": rid})
        if self.turn and not self.turn.done():
            self.turn.cancel()

    # ------------------------------------------------------------------ frames

    def _assistant(self, blocks: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "type": "assistant",
            "session_id": self.session_id,
            "parent_tool_use_id": None,
            "message": {
                "model": self.model,
                "content": blocks,
                "id": "msg_" + uuid.uuid4().hex[:12],
            },
        }

    def _tool_result(self, tid: str, text: str, is_error: bool) -> dict[str, Any]:
        return {
            "type": "user",
            "session_id": self.session_id,
            "parent_tool_use_id": None,
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": tid,
                        "content": text,
                        "is_error": is_error,
                    }
                ],
            },
        }

    def _result(self, *, text: str, started: float, error: bool, reason: str) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        return {
            "type": "result",
            "subtype": "error_during_execution" if error else "success",
            "duration_ms": int((loop.time() - started) * 1000),
            "duration_api_ms": 0,
            "is_error": error,
            "num_turns": 1,
            "session_id": self.session_id,
            "result": text,
            "terminal_reason": reason,
            "stop_reason": "end_turn",
            "total_cost_usd": 0.0,
        }

    async def _pre_tool_use(self, tool: str, inp: dict[str, Any], tid: str) -> str | None:
        """Run the SDK's PreToolUse hooks; a deny reason, or None to go on."""
        for cid in self.pre_tool_use_ids:
            rid = "req_" + uuid.uuid4().hex[:12]
            fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
            self.pending[rid] = fut
            await self._emit(
                {
                    "type": "control_request",
                    "request_id": rid,
                    "request": {
                        "subtype": "hook_callback",
                        "callback_id": cid,
                        "tool_use_id": tid,
                        "input": {
                            "hook_event_name": "PreToolUse",
                            "tool_name": tool,
                            "tool_input": inp,
                            "tool_use_id": tid,
                        },
                    },
                }
            )
            try:
                out = await fut
            except asyncio.CancelledError:
                raise _Aborted() from None
            if out.get("behavior") == "deny":  # the callback failed: on_failure "block"
                return str(out.get("message") or "hook failed")
            spec = out.get("hookSpecificOutput") or {}
            if spec.get("permissionDecision") == "deny":
                return str(spec.get("permissionDecisionReason") or "denied by hook")
        return None

    async def _ask(self, tool: str, inp: dict[str, Any], tid: str, suggestions: list[Any]) -> Any:
        rid = "req_" + uuid.uuid4().hex[:12]
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        await self._emit(
            {
                "type": "control_request",
                "request_id": rid,
                "request": {
                    "subtype": "can_use_tool",
                    "tool_name": tool,
                    "input": inp,
                    "tool_use_id": tid,
                    "permission_suggestions": suggestions,
                    "display_name": tool,
                    "description": inp.get("description"),
                },
            }
        )
        try:
            return await fut
        except asyncio.CancelledError:
            raise _Aborted() from None

    # ------------------------------------------------------------------ the scripted turn

    async def _run(self, prompt: str, prev: asyncio.Task[None] | None) -> None:
        if prev is not None and not prev.done():
            with contextlib.suppress(BaseException):
                await prev
        self.turns += 1
        loop = asyncio.get_running_loop()
        started = loop.time()
        await self._emit(
            {
                "type": "system",
                "subtype": "init",
                "session_id": self.session_id,
                "model": self.model,
                "permissionMode": self.permission_mode,
                "cwd": self.cwd,
                "tools": FAKE_TOOLS,
            }
        )
        last_text = ""
        open_tool: str | None = None
        try:
            for name, arg in parse_script(prompt):
                if name == "echo":
                    last_text = f"echo: {arg}"
                    await self._emit(self._assistant([{"type": "text", "text": last_text}]))
                elif name == "say":
                    last_text = arg
                    await self._emit(self._assistant([{"type": "text", "text": arg}]))
                elif name == "think":
                    await self._emit(
                        self._assistant([{"type": "thinking", "thinking": arg, "signature": "x"}])
                    )
                elif name == "sleep":
                    await asyncio.sleep(float(arg or "1"))
                elif name == "fail":
                    await self._emit(
                        self._result(text=arg or "failed", started=started, error=True, reason="")
                    )
                    return
                elif name == "bash":
                    open_tool = "toolu_fake_" + uuid.uuid4().hex[:10]
                    text, is_error = await self._bash(open_tool, arg)
                    await self._emit(self._tool_result(open_tool, text, is_error))
                    open_tool = None
                elif name in ("ask", "multi"):
                    open_tool = "toolu_fake_" + uuid.uuid4().hex[:10]
                    text, is_error = await self._question(open_tool, arg, multi=name == "multi")
                    await self._emit(self._tool_result(open_tool, text, is_error))
                    open_tool = None
            await self._emit(
                self._result(text=last_text, started=started, error=False, reason="completed")
            )
        except (asyncio.CancelledError, _Aborted):
            if not self.ready:
                raise
            if open_tool:
                await self._emit(
                    self._tool_result(
                        open_tool,
                        "The user doesn't want to proceed with this tool use. "
                        "This call was stopped while running.",
                        True,
                    )
                )
            await self._emit(
                self._result(text="", started=started, error=True, reason="aborted_tools")
            )

    def _allowed_by_session(self, tool: str, command: str) -> bool:
        for rule_set in self.session_rules:
            for r in rule_set.get("rules") or []:
                if r.get("toolName") != tool:
                    continue
                content = r.get("ruleContent")
                if content is None or content == command:
                    return True
        return False

    async def _bash(self, tid: str, command: str) -> tuple[str, bool]:
        inp = {"command": command, "description": f"Run {command}"}
        await self._emit(
            self._assistant([{"type": "tool_use", "id": tid, "name": "Bash", "input": inp}])
        )
        denied = await self._pre_tool_use("Bash", inp, tid)
        if denied is not None:
            return denied, True
        if self.permission_mode not in NO_ASK_MODES and not self._allowed_by_session(
            "Bash", command
        ):
            suggestion = {
                "type": "addRules",
                "rules": [{"toolName": "Bash", "ruleContent": command}],
                "behavior": "allow",
                "destination": "localSettings",
            }
            decision = await self._ask("Bash", inp, tid, [suggestion])
            if decision.get("behavior") != "allow":
                if decision.get("interrupt"):
                    raise _Aborted()
                return decision.get("message") or "denied", True
            for upd in decision.get("updatedPermissions") or []:
                if upd.get("destination") == "session" and upd.get("type") == "addRules":
                    self.session_rules.append(upd)
            inp = decision.get("updatedInput") or inp
        return await self._run_shell(str(inp.get("command", "")))

    async def _run_shell(self, command: str) -> tuple[str, bool]:
        env = {**os.environ, **self.env}
        proc = await asyncio.create_subprocess_exec(
            "/bin/sh",
            "-c",
            command,
            cwd=self.cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), BASH_TIMEOUT_S)
        except (TimeoutError, asyncio.CancelledError):
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()
            raise
        text = out.decode(errors="replace").rstrip("\n")
        if proc.returncode:
            text = f"{text}\nexit code {proc.returncode}".strip()
        return text, proc.returncode != 0

    async def _question(self, tid: str, arg: str, *, multi: bool) -> tuple[str, bool]:
        parts = [p.strip() for p in arg.split("|")]
        q = parts[0] or "?"
        inp = {
            "questions": [
                {
                    "question": q,
                    "header": q[:12],
                    "multiSelect": multi,
                    "options": [{"label": o, "description": ""} for o in parts[1:] if o],
                }
            ]
        }
        await self._emit(
            self._assistant(
                [{"type": "tool_use", "id": tid, "name": "AskUserQuestion", "input": inp}]
            )
        )
        decision = await self._ask("AskUserQuestion", inp, tid, [])
        if decision.get("behavior") != "allow":
            if decision.get("interrupt"):
                raise _Aborted()
            return decision.get("message") or "dismissed", True
        answers = (decision.get("updatedInput") or {}).get("answers") or {}
        shown = []
        for k, v in answers.items():
            val = ", ".join(v) if isinstance(v, list) else v
            shown.append(f'"{k}"="{val}"')
        return "Your questions have been answered: " + ". ".join(shown), False


def _text_of(content: list[Any]) -> str:
    out = []
    for b in content:
        if isinstance(b, dict) and b.get("type") == "text":
            out.append(str(b.get("text", "")))
    return "\n".join(out)
