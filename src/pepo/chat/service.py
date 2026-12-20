"""service('chat'): structured chat sessions (runtime.ChatService, lane E).

Decisions (P0 S4 section 6 and the lane brief):
- One ClaudeSDKClient per chat, kept alive across turns; connected lazily on the first send, so a
  chat that outlives a daemon restart resumes from provider_session_id on its next send.
- permission_mode is always passed explicitly (the user's default may be "auto").
- can_use_tool opens a request (chat_requests row + permission_request / question event) and
  waits on a Future that chat.permission.respond / chat.question.answer resolve. request_id is
  the SDK's tool_use_id.
- Sends that arrive during a running turn are queued (user_message with queued=true is stored at
  once) and run in order after it. interrupt() drops the queue.
- interrupt_turn() (v2.8, `orchestration send --interrupt`) ends only the running turn: the queue
  stays and its next message starts the next turn.
- interrupt() closes open cards with permission_resolved{decision:"canceled"} (for question cards
  too), answers their callbacks with deny+interrupt, then interrupts the SDK; the CLI's
  control_cancel_request (CancelledError in the callback) is handled the same way.
- The env given to start() is kept in chat_sessions.env (migration 002) for resumes. The daemon's
  own tmux and caller identity is blanked out of the process env (process_env).
- Every chat process gets PEPO_SOCKET, PEPO_HOME, PEPO_CALLER and PEPO_CALLER_TOKEN. Default caller
  "chat:<id>" with a fresh token; a caller passed in env (lane F: "bot-chat:<id>") is kept and its
  token stored in chat_sessions.caller_token, which system.hello checks.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from pepo.accounts.service import account_env
from pepo.agents.catalog import CATALOG, has_chat
from pepo.contracts import paths as P
from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.models import ChatEvent, ChatSession, NeedsYouEntry, PermissionDecision
from pepo.contracts.rpc import ChatEventPush, ChatHistory, ErrorCode, RpcError
from pepo.contracts.runtime import DaemonContext
from pepo.contracts.status import ChatTurnStatus, TurnOutcome
from pepo.orchestration.lineage import in_bot_lineage

from . import notes
from . import tool_policy as tool_policies
from .auto_allow import auto_allowed


def _adapter(agent: str | None = None) -> Any:
    """The adapter of a chat's agent, imported on first use: pepo.chat.provider for Codex and ACP
    agents (v2.12, docs/10), pepo.chat.adapter for Claude. claude_agent_sdk (with mcp) costs
    ~45 MB at import; a daemon with no Claude chat should not pay it."""
    if agent is not None:
        spec = CATALOG.get(agent)
        if spec is not None and spec.chat in ("codex", "acp"):
            from . import provider

            return provider
    from . import adapter

    return adapter


log = logging.getLogger("pepo.chat")

IDLE_CLOSE_S = 900.0
ENV_IDLE_CLOSE_S = "PEPO_CHAT_IDLE_CLOSE_S"

TOPIC = "chat.event"
AGENTS = ("claude", "fake")  # the Claude Agent SDK chats; every catalog agent with `chat` runs
# what a chat of each kind can be held to (contracts v2.3 tool policies). Claude takes a tool
# list. Codex has a read-only sandbox whose every write or outside command is an approval, which
# the policy answers, and v2.14 a reply-only thread with its tools switched off (orca
# codex-structured-read-only.ts). An ACP agent has no way to hold a run to reads, so "read_only"
# is not offered (orca: Look around runs on Claude and Codex, bot-look-around.ts:10-15); v2.14
# "none" is orca's tool-free run: an empty folder, every request refused, stopped at its first
# tool call (acp-tool-free-run.ts).
POLICIES_OF_KIND = {
    "claude": tool_policies.POLICIES,
    "codex": tool_policies.POLICIES,
    "acp": ("default", "none"),
}
OWNERS = ("user", "bot", "worker", "group")
# Identity of whoever started the daemon (a tmux pane, an agent terminal): never passed on to a
# chat's process. The SDK starts the CLI with os.environ merged under options.env and cannot drop
# a key, so these are set to "" (pepo's CLI reads an empty value as unset).
_INHERITED_IDENTITY = (
    "TMUX",
    "TMUX_PANE",
    P.ENV_CALLER,
    P.ENV_CALLER_TOKEN,
    P.ENV_TERMINAL_ID,
    P.ENV_WORKTREE_ID,
    P.ENV_AGENT_SESSION_ID,
)
# (chat_id, the seq of a waiting message's user_message event) -> may its turn start now
QueueGate = Callable[[str, int], bool]
TurnEndCallback = Callable[[str, str], Awaitable[None] | None]
ClientFactory = Callable[..., Any]

_STATUS_OF_OUTCOME = {
    TurnOutcome.SUCCESS: ChatTurnStatus.DONE,
    TurnOutcome.FAILURE: ChatTurnStatus.FAILED,
    TurnOutcome.CANCELLATION: ChatTurnStatus.INTERRUPTED,
    TurnOutcome.SUPERSEDED: ChatTurnStatus.INTERRUPTED,
    TurnOutcome.INTERRUPTION: ChatTurnStatus.INTERRUPTED,
    TurnOutcome.UNCONFIRMED: ChatTurnStatus.FAILED,
}


class _InterruptedBeforeQuery(Exception):
    pass


@dataclass
class _Pending:
    kind: str  # "permission" | "question"
    future: asyncio.Future[Any]
    tool_name: str
    input: dict[str, Any]
    suggestions: list[Any] = field(default_factory=list)


@dataclass
class _Runtime:
    chat_id: str
    client: Any = None
    agent: str | None = None  # the chat's agent, read once: it picks the adapter
    # (text, author, seq of its user_message event)
    queue: deque[tuple[str, str | None, int]] = field(default_factory=deque)
    worker: asyncio.Task[None] | None = None
    turn_running: bool = False
    interrupting: bool = False
    superseding: bool = False  # interrupting, but only this turn: the queue runs next
    # set once the turn it was made for is over (one per turn, so a waiter never meets a later one)
    turn_over: asyncio.Event = field(default_factory=asyncio.Event)
    pending: dict[str, _Pending] = field(default_factory=dict)
    idle: asyncio.Event = field(default_factory=asyncio.Event)
    last_active: float = field(default_factory=time.monotonic)

    def __post_init__(self) -> None:
        self.idle.set()


class ChatManager:
    def __init__(self, daemon: DaemonContext, *, client_factory: ClientFactory | None = None):
        self.daemon = daemon
        self.client_factory = client_factory or (
            lambda *a, **kw: _adapter(kw.get("agent")).make_client(*a, **kw)
        )
        self._rt: dict[str, _Runtime] = {}
        self._turn_end: list[TurnEndCallback] = []
        # asked right before a waiting message starts a turn (pepo.orchestration.delivery): mail
        # its sender or its Dispatch took back meanwhile starts none
        self.queue_gate: QueueGate | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self._closing = False
        self.interrupt_grace_s = 5.0
        # v2.4: an agent process idle this long is stopped; the next message resumes the session
        # (provider_session_id). Thread chats, automation runs, looks and tidy-ups would
        # otherwise each keep a `claude` process until the daemon exits.
        self.idle_close_s = float(os.environ.get(ENV_IDLE_CLOSE_S, "") or IDLE_CLOSE_S)
        self._reaper: asyncio.Task[None] | None = None

    @property
    def conn(self) -> Any:
        return self.daemon.store.conn

    # ------------------------------------------------------------------ rows

    def _row(self, chat_id: str) -> Any:
        row = self.conn.execute("SELECT * FROM chat_sessions WHERE id=?", (chat_id,)).fetchone()
        if row is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"chat not found: {chat_id}", {"chat_id": chat_id})
        return row

    def get(self, chat_id: str) -> ChatSession:
        r = self._row(chat_id)
        return ChatSession(
            id=r["id"],
            agent=r["agent"],
            cwd=r["cwd"],
            title=r["title"],
            model=r["model"],
            permission_mode=r["permission_mode"],
            provider_session_id=r["provider_session_id"],
            status=ChatTurnStatus(r["status"]),
            owner=r["owner"],
            tool_policy=r["tool_policy"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )

    def last_turn_text(self, chat_id: str) -> str | None:
        """The last assistant_text (not a bot.reply note) after the newest turn_started, once that
        turn has finished (contracts v2.3, runtime.ChatService.last_turn_text)."""
        rows = self.conn.execute(
            "SELECT kind, data FROM chat_events WHERE chat_id=? AND seq > COALESCE("
            "(SELECT MAX(seq) FROM chat_events WHERE chat_id=? AND kind='turn_started'), 0)"
            " ORDER BY seq",
            (chat_id, chat_id),
        ).fetchall()
        if not any(r["kind"] == "turn_finished" for r in rows):
            return None
        text = None
        for r in rows:
            if r["kind"] != "assistant_text":
                continue
            data = json.loads(r["data"])
            if data.get("via") == "bot.reply":
                continue
            if (data.get("text") or "").strip():
                text = data["text"]
        return text

    def status(self, chat_id: str) -> ChatTurnStatus:
        return ChatTurnStatus(self._row(chat_id)["status"])

    def history(self, chat_id: str, after_seq: int = 0, limit: int = 500) -> ChatHistory:
        chat = self.get(chat_id)
        rows = self.conn.execute(
            "SELECT * FROM chat_events WHERE chat_id=? AND seq>? ORDER BY seq LIMIT ?",
            (chat_id, after_seq, max(0, limit)),
        ).fetchall()
        return ChatHistory(chat=chat, events=[_event(r) for r in rows])

    # ------------------------------------------------------------------ events and status

    def append_event(self, chat_id: str, kind: str, data: dict[str, Any]) -> ChatEvent:
        at = now_ms()
        with self.daemon.store.tx() as c:
            row = c.execute("SELECT status FROM chat_sessions WHERE id=?", (chat_id,)).fetchone()
            if row is None:
                raise RpcError(ErrorCode.NOT_FOUND, f"chat not found: {chat_id}")
            seq = c.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM chat_events WHERE chat_id=?", (chat_id,)
            ).fetchone()[0]
            c.execute(
                "INSERT INTO chat_events(chat_id, seq, kind, data, at) VALUES (?,?,?,?,?)",
                (chat_id, seq, kind, json.dumps(data, ensure_ascii=False, default=str), at),
            )
            c.execute("UPDATE chat_sessions SET updated_at=? WHERE id=?", (at, chat_id))
        ev = ChatEvent(chat_id=chat_id, seq=seq, kind=kind, data=data, at=at)  # type: ignore[arg-type]
        self.daemon.publish(TOPIC, ChatEventPush(event=ev, chat_status=row["status"]))
        return ev

    def _set_status(self, chat_id: str, status: ChatTurnStatus) -> None:
        row = self.conn.execute(
            "SELECT status FROM chat_sessions WHERE id=?", (chat_id,)
        ).fetchone()
        if row is None or row["status"] == status.value:
            return
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE chat_sessions SET status=?, updated_at=? WHERE id=?",
                (status.value, now_ms(), chat_id),
            )
        self.append_event(chat_id, "status", {"status": status.value})

    def _set_provider_session(self, chat_id: str, sid: str | None) -> None:
        if not sid:
            return
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE chat_sessions SET provider_session_id=? WHERE id=? "
                "AND (provider_session_id IS NULL OR provider_session_id<>?)",
                (sid, chat_id, sid),
            )

    # ------------------------------------------------------------------ env

    def _save_env(self, chat_id: str, env: dict[str, str]) -> None:
        """chat_sessions.env (migration 002), so a resume after a daemon restart gets it back."""
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE chat_sessions SET env=? WHERE id=?",
                (json.dumps(env, ensure_ascii=False), chat_id),
            )

    def _legacy_env(self, chat_id: str) -> dict[str, str] | None:
        """Before contracts 1.6 the env was a 0600 file PEPO_HOME/chat/<id>.env.json. It is read
        once, moved into the row, then removed."""
        f = self.daemon.paths.home / "chat" / f"{chat_id}.env.json"
        try:
            env = json.loads(f.read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(env, dict):
            return None
        self._save_env(chat_id, env)
        with contextlib.suppress(OSError):
            f.unlink()
        return env

    def _load_env(self, chat_id: str) -> dict[str, str]:
        row = self._row(chat_id)
        env: dict[str, str] | None = None
        if row["env"]:
            with contextlib.suppress(ValueError):
                env = json.loads(row["env"])
        if env is None:
            env = self._legacy_env(chat_id) or {}
        env.setdefault(P.ENV_CALLER, f"chat:{chat_id}")
        if row["caller_token"]:
            env[P.ENV_CALLER_TOKEN] = row["caller_token"]
        env[P.ENV_SOCKET] = str(self.daemon.paths.socket)
        env[P.ENV_HOME] = str(self.daemon.paths.home)
        return process_env(env)

    # ------------------------------------------------------------------ ChatService

    async def start(
        self,
        *,
        cwd: str,
        agent: str = "claude",
        title: str | None = None,
        model: str | None = None,
        permission_mode: str = "default",
        system_prompt: str | None = None,
        prompt: str | None = None,
        owner: str = "user",
        env: dict[str, str] | None = None,
        resume: str | None = None,
        tool_policy: str = "default",
    ) -> ChatSession:
        if tool_policy not in tool_policies.POLICIES:
            raise RpcError(ErrorCode.INVALID_PARAMS, f"unknown tool policy {tool_policy!r}")
        if tool_policy != "default":
            permission_mode = "default"  # every call must reach can_use_tool (contracts v2.3)
        if not has_chat(agent):
            raise RpcError(
                ErrorCode.INVALID_PARAMS,
                f"{agent!r} has no structured session; chats run agents with one"
                " (`pepo agent catalog` lists them)",
            )
        if tool_policy not in POLICIES_OF_KIND[CATALOG[agent].chat or "claude"]:
            raise RpcError(
                ErrorCode.INVALID_PARAMS,
                f"{CATALOG[agent].name} cannot be held to the {tool_policy!r} tool policy",
            )
        if owner not in OWNERS:
            raise RpcError(ErrorCode.INVALID_PARAMS, f"owner must be one of {', '.join(OWNERS)}")
        if not os.path.isdir(cwd):
            raise RpcError(ErrorCode.NOT_FOUND, f"cwd does not exist: {cwd}")
        cid = new_id("chat_session")
        # v2.13 (docs/11 section 4): every chat starts on the selected AI provider account, also
        # one that does not come through agent.launch (a bot's chat, chat.start). A caller that
        # already has the folder (agent.launch) keeps it.
        env = dict(account_env(self.daemon, agent, env) or {})
        if env.get(P.ENV_CALLER):
            # lane F passes "bot-chat:<id>" and its token; keep both.
            token = env.get(P.ENV_CALLER_TOKEN) or secrets.token_urlsafe(24)
        else:
            env[P.ENV_CALLER] = f"chat:{cid}"
            token = secrets.token_urlsafe(24)
        env[P.ENV_CALLER_TOKEN] = token
        env[P.ENV_SOCKET] = str(self.daemon.paths.socket)
        env[P.ENV_HOME] = str(self.daemon.paths.home)
        at = now_ms()
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT INTO chat_sessions(id, agent, cwd, title, model, permission_mode,"
                " system_prompt, provider_session_id, status, owner, caller_token, created_at,"
                " updated_at, tool_policy) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cid,
                    agent,
                    cwd,
                    title,
                    model,
                    permission_mode,
                    system_prompt,
                    resume,
                    ChatTurnStatus.IDLE.value,
                    owner,
                    token,
                    at,
                    at,
                    tool_policy,
                ),
            )
        self._save_env(cid, env)
        self._rt[cid] = _Runtime(cid)
        if prompt:
            await self.send(cid, prompt)
        return self.get(cid)

    async def send(
        self,
        chat_id: str,
        text: str,
        author: str | None = None,
        *,
        display: dict[str, Any] | None = None,
    ) -> None:
        """display (v2.6): {"display_text", "source"} stored with the user_message; `text` is
        still what the agent gets."""
        self._row(chat_id)
        if not text.strip():
            raise RpcError(ErrorCode.INVALID_PARAMS, "empty message")
        rt = self._runtime(chat_id)
        busy = rt.turn_running or bool(rt.queue)
        data: dict[str, Any] = {"text": text}
        if author:
            data["author"] = author
        if busy:
            data["queued"] = True
        if display:
            data.update({k: v for k, v in display.items() if k in ("display_text", "source")})
        ev = self.append_event(chat_id, "user_message", data)
        rt.queue.append((text, author, ev.seq))
        rt.idle.clear()
        if rt.worker is None or rt.worker.done():
            rt.worker = asyncio.get_running_loop().create_task(self._work(rt))

    async def interrupt(self, chat_id: str) -> None:
        self._row(chat_id)
        rt = self._rt.get(chat_id)
        if rt is None:
            return
        dropped = [seq for _, _, seq in rt.queue]
        rt.queue.clear()
        if dropped:
            self._record_dropped(chat_id, dropped, "dropped")
        rt.superseding = False  # the user's stop wins over one for mail
        if not rt.turn_running:
            self._cancel_requests(rt)
            return
        rt.interrupting = True
        self._cancel_requests(rt)
        await self._end_turn(rt)

    def _record_dropped(self, chat_id: str, seqs: list[int], what: str) -> None:
        """`messages` names the user_message events that start no turn. Mail among them is held
        mail again (pepo.orchestration.delivery)."""
        data = {"text": f"{len(seqs)} queued message(s) {what}", "dropped": len(seqs)}
        self.append_event(chat_id, "system", {**data, "messages": seqs})

    async def interrupt_turn(self, chat_id: str) -> bool:
        """End only the running turn; queued messages stay and the next turn starts with them.
        False with nothing changed when no turn runs, when a card is open (mail never answers a
        prompt) or when the user is already stopping it."""
        self._row(chat_id)
        rt = self._rt.get(chat_id)
        if rt is None or self._closing or not rt.turn_running or rt.pending:
            return False
        if rt.interrupting:
            return rt.superseding  # a second mail that interrupts: the turn is ending already
        rt.interrupting = rt.superseding = True
        await self._end_turn(rt)
        return True

    async def _end_turn(self, rt: _Runtime) -> None:
        """Stop the turn that runs now (rt.interrupting is set) and wait until it is over."""
        over = rt.turn_over
        if rt.client is not None:
            try:
                await asyncio.wait_for(rt.client.interrupt(), self.interrupt_grace_s)
            except Exception:
                log.warning("chat %s: interrupt failed", rt.chat_id, exc_info=True)
        try:
            await asyncio.wait_for(over.wait(), self.interrupt_grace_s)
        except TimeoutError:
            # The session did not end the turn: cancel it and drop the client. Only this turn: the
            # worker task lives on (_turn takes the cancel) and runs what is queued. No await
            # between this check and the cancel, or a later turn could be hit.
            if over.is_set() or rt.worker is None or rt.worker.done():
                return
            log.warning("chat %s: turn did not stop after interrupt, cancelling", rt.chat_id)
            rt.worker.cancel()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(over.wait(), 10.0)  # dropping the client takes up to 5 s

    def on_turn_end(self, callback: TurnEndCallback) -> None:
        if callback not in self._turn_end:
            self._turn_end.append(callback)

    # ------------------------------------------------------------------ requests

    async def respond_permission(
        self,
        chat_id: str,
        request_id: str,
        decision: PermissionDecision,
        *,
        by: str | None = None,
    ) -> None:
        rt, p = self._open_request(chat_id, request_id, "permission")
        ad = self._ad(rt)
        reply = ad.permission_reply(
            decision, p.suggestions, plan=ad.is_plan(p.tool_name, p.input), by=by
        )
        data: dict[str, Any] = {"request_id": request_id, "decision": decision.decision}
        if by:
            data["by"] = by  # v2.8: not the person at this chat
        if decision.message:
            data["message"] = decision.message
        if decision.updated_input is not None:
            data["updated_input"] = decision.updated_input
        self._resolve(rt, request_id, "permission_resolved", data, reply)

    async def answer_question(
        self, chat_id: str, request_id: str, answers: dict[str, str | list[str]]
    ) -> None:
        rt, p = self._open_request(chat_id, request_id, "question")
        ad = self._ad(rt)
        try:
            reply, sent = ad.question_reply(p.input, answers)
        except ad.ReplyError as e:
            raise RpcError(ErrorCode.INVALID_PARAMS, str(e)) from None
        self._resolve(
            rt, request_id, "question_answered", {"request_id": request_id, "answers": sent}, reply
        )

    def _open_request(self, chat_id: str, request_id: str, kind: str) -> tuple[_Runtime, _Pending]:
        self._row(chat_id)
        rt = self._rt.get(chat_id)
        p = rt.pending.get(request_id) if rt else None
        if rt is None or p is None:
            row = self.conn.execute(
                "SELECT status FROM chat_requests WHERE request_id=? AND chat_id=?",
                (request_id, chat_id),
            ).fetchone()
            if row is None:
                raise RpcError(ErrorCode.NOT_FOUND, f"no request {request_id}")
            raise RpcError(ErrorCode.BAD_STATE, f"request {request_id} is {row['status']}")
        if p.kind != kind:
            raise RpcError(ErrorCode.INVALID_PARAMS, f"request {request_id} is a {p.kind}")
        return rt, p

    def _resolve(
        self,
        rt: _Runtime,
        request_id: str,
        kind: str,
        data: dict[str, Any],
        reply: Any,
        *,
        status: str = "resolved",
    ) -> None:
        p = rt.pending.pop(request_id, None)
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE chat_requests SET status=?, resolution=?, resolved_at=? "
                "WHERE request_id=? AND status='open'",
                (status, json.dumps(data, default=str), now_ms(), request_id),
            )
        self.append_event(rt.chat_id, kind, data)
        if p is not None and not p.future.done():
            p.future.set_result(reply)
        if not rt.pending and rt.turn_running and not rt.interrupting:
            self._set_status(rt.chat_id, ChatTurnStatus.WORKING)
        self._attention_changed()

    def _cancel_requests(self, rt: _Runtime) -> None:
        for rid in list(rt.pending):
            self._resolve(
                rt,
                rid,
                "permission_resolved",
                {"request_id": rid, "decision": "canceled"},
                self._ad(rt).canceled_reply(),
                status="expired",
            )

    def _starts_chats(self, chat_id: str) -> bool:
        """Whether a worker this chat starts is always a chat, with this chat's permission."""
        return in_bot_lineage(self.conn, f"chat:{chat_id}")

    async def _can_use_tool(
        self, rt: _Runtime, tool_name: str, inp: dict[str, Any], ctx: Any
    ) -> Any:
        ad = self._ad(rt)
        if rt.interrupting or self._closing:
            return ad.canceled_reply()  # a late request after Esc: no new card
        policy = tool_policies.decide(self._row(rt.chat_id)["tool_policy"], tool_name, inp)
        if policy is not None:
            allowed, why = policy
            log.debug("chat %s: tool policy %s %s", rt.chat_id, tool_name, allowed)
            decision = (
                PermissionDecision(decision="allow_once")
                if allowed
                else PermissionDecision(decision="deny", message=why)
            )
            return ad.permission_reply(decision, [])
        owner = self._row(rt.chat_id)["owner"]
        if auto_allowed(owner, tool_name, inp, starts_chats=lambda: self._starts_chats(rt.chat_id)):
            # a bot chat's or chat worker's plain `pepo ...` Bash call runs without a card, except
            # what could give somebody more than the chat has (pepo.chat.auto_allow)
            log.debug("chat %s: auto-allowed %r", rt.chat_id, inp.get("command"))
            return ad.permission_reply(PermissionDecision(decision="allow_once"), [])
        rid = getattr(ctx, "tool_use_id", None) or f"req_{secrets.token_hex(6)}"
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        if tool_name == "AskUserQuestion":
            kind = "question"
            data: dict[str, Any] = {
                "request_id": rid,
                "questions": [q.model_dump(mode="json") for q in ad.to_questions(inp)],
            }
            ev_kind = "question"
        else:
            kind = "permission"
            data = ad.permission_data(rid, tool_name, inp, ctx)
            ev_kind = "permission_request"
        rt.pending[rid] = _Pending(
            kind, fut, tool_name, inp, list(getattr(ctx, "suggestions", None) or [])
        )
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO chat_requests(request_id, chat_id, kind, data, status,"
                " created_at) VALUES (?,?,?,?, 'open', ?)",
                (rid, rt.chat_id, kind, json.dumps(data, default=str), now_ms()),
            )
        self.append_event(rt.chat_id, ev_kind, data)
        self._set_status(rt.chat_id, ChatTurnStatus.WAITING)
        self._attention_changed()
        try:
            return await fut
        except asyncio.CancelledError:
            # The CLI sent control_cancel_request (interrupt): close the card.
            if rid in rt.pending and not self._closing:
                self._resolve(
                    rt,
                    rid,
                    "permission_resolved",
                    {"request_id": rid, "decision": "canceled"},
                    None,
                    status="expired",
                )
            raise

    # ------------------------------------------------------------------ turns

    def _runtime(self, chat_id: str) -> _Runtime:
        rt = self._rt.get(chat_id)
        if rt is None:
            rt = self._rt[chat_id] = _Runtime(chat_id)
        return rt

    def _ad(self, rt: _Runtime) -> Any:
        """The adapter of this chat's agent (replies, events, results)."""
        if rt.agent is None:
            rt.agent = self._row(rt.chat_id)["agent"]
        return _adapter(rt.agent)

    async def _ensure_client(self, rt: _Runtime) -> Any:
        if rt.client is not None:
            return rt.client
        row = self._row(rt.chat_id)

        async def can_use_tool(tool_name: str, inp: dict[str, Any], ctx: Any) -> Any:
            return await self._can_use_tool(rt, tool_name, inp, ctx)

        client = self.client_factory(
            agent=row["agent"],
            cwd=row["cwd"],
            permission_mode=row["permission_mode"],
            model=row["model"],
            system_prompt=row["system_prompt"],
            resume=row["provider_session_id"],
            # v2.14: who the chat is for rides along, so a client can tell a chat the person
            # started from a worker's or a bot's (pepo.chat.acp_client.AcpClient.shareable)
            env={**self._load_env(rt.chat_id), "PEPO_CHAT_OWNER": row["owner"]},
            can_use_tool=can_use_tool,
            tools=tool_policies.sdk_tools(row["tool_policy"]),
            pre_tool_use=tool_policies.pre_tool_use_hook(row["tool_policy"]),
        )
        await client.connect()
        rt.client = client
        return client

    def _releasable(self, rt: _Runtime) -> bool:
        return (
            rt.client is not None
            and not rt.turn_running
            and not rt.queue
            and not rt.pending
            and rt.idle.is_set()
        )

    async def release(self, chat_id: str) -> None:
        """Stop the chat's agent process once its turn is over (contracts v2.4). The chat stays;
        its next message starts a new process that resumes the same session."""
        rt = self._rt.get(chat_id)
        if rt is None or rt.client is None:
            return
        await rt.idle.wait()
        if self._releasable(rt):
            log.debug("chat %s: releasing its agent process", chat_id)
            await self._drop_client(rt)

    def start_reaper(self) -> None:
        if self._reaper is None and self.idle_close_s > 0:
            self._reaper = asyncio.get_running_loop().create_task(self._reap_loop())

    async def _reap_loop(self) -> None:
        every = max(1.0, min(60.0, self.idle_close_s / 2))
        while not self._closing:
            await asyncio.sleep(every)
            await self.reap_idle()

    async def reap_idle(self, now: float | None = None) -> int:
        """Stop agent processes idle longer than idle_close_s. Returns how many."""
        now = time.monotonic() if now is None else now
        n = 0
        for rt in list(self._rt.values()):
            if self._releasable(rt) and now - rt.last_active >= self.idle_close_s:
                await self._drop_client(rt)
                n += 1
        return n

    async def _drop_client(self, rt: _Runtime) -> None:
        client, rt.client = rt.client, None
        if client is not None:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(client.disconnect(), 5.0)

    async def _work(self, rt: _Runtime) -> None:
        try:
            while rt.queue and not self._closing:
                text, author, seq = rt.queue.popleft()
                if self.queue_gate is not None and not self.queue_gate(rt.chat_id, seq):
                    self._record_dropped(rt.chat_id, [seq], "taken back before it was read")
                    continue
                rt.turn_over = asyncio.Event()
                try:
                    await self._turn(rt, text, author, seq)
                finally:
                    rt.turn_over.set()
        finally:
            rt.idle.set()

    async def _turn(self, rt: _Runtime, text: str, author: str | None, seq: int) -> None:
        cid = rt.chat_id
        # v2.5: the owner's words carry the chat's unread notes (automation results), once
        carried: dict[str, Any] = {}
        try:
            text, carried = notes.carry(self.conn, cid, text, author)
        except Exception:
            log.exception("chat %s: could not read its notes; the message goes without them", cid)
        rt.turn_running = True
        rt.interrupting = rt.superseding = False
        rt.idle.clear()
        started = time.monotonic()
        outcome = TurnOutcome.SUCCESS
        error: str | None = None
        cost: float | None = None
        duration: int | None = None
        usage: dict[str, Any] | None = None
        sent = False
        ad = self._ad(rt)
        self.append_event(cid, "turn_started", {**carried, "message": seq})
        self._set_status(cid, ChatTurnStatus.WORKING)
        try:
            client = await self._ensure_client(rt)
            if rt.interrupting:
                raise _InterruptedBeforeQuery  # Esc while connecting: do not send the message
            sent = True
            await client.query(text)
            got_result = False
            async for msg in client.receive_response():
                self._set_provider_session(cid, ad.init_session_id(msg))
                for kind, data in ad.message_events(msg):
                    self.append_event(cid, kind, data)
                end = ad.turn_end(msg)
                if end is not None:
                    got_result = True
                    self._set_provider_session(cid, end.session_id)
                    outcome = end.outcome
                    cost, duration, usage = end.cost_usd, end.duration_ms, end.usage
                    if outcome == TurnOutcome.FAILURE:
                        error = end.error
            if not got_result:
                outcome = TurnOutcome.FAILURE
                error = "the session ended without a result"
                await self._drop_client(rt)
        except asyncio.CancelledError:
            if self._closing:
                raise
            # interrupt() gave up waiting and cancelled us
            task = asyncio.current_task()
            if task is not None:
                task.uncancel()
            outcome = TurnOutcome.CANCELLATION
            await self._drop_client(rt)
        except _InterruptedBeforeQuery:
            outcome = TurnOutcome.CANCELLATION
        except Exception as e:
            log.warning("chat %s: turn failed", cid, exc_info=True)
            outcome = TurnOutcome.FAILURE
            error = str(e) or type(e).__name__
            await self._drop_client(rt)
        if rt.interrupting and outcome != TurnOutcome.SUCCESS:
            outcome = TurnOutcome.CANCELLATION
        requeued = rt.superseding and not sent
        if requeued:
            rt.queue.appendleft((text, author, seq))  # its message never reached the agent
        self._cancel_requests(rt)
        data: dict[str, Any] = {
            "outcome": outcome.value,
            "duration_ms": duration
            if duration is not None
            else int((time.monotonic() - started) * 1000),
        }
        if cost is not None:
            data["cost_usd"] = cost
        if usage:
            data["usage"] = usage  # v2.12: the provider's token counts for this turn
        if error:
            data["error"] = error
        if requeued:
            data["not_sent"] = True
        elif rt.interrupting and not sent:
            data["unread"] = True  # the user's stop came before the agent got the message
        rt.turn_running = False
        rt.last_active = time.monotonic()
        self.append_event(cid, "turn_finished", data)
        self._set_status(cid, _STATUS_OF_OUTCOME[outcome])
        rt.interrupting = rt.superseding = False
        if outcome == TurnOutcome.FAILURE:
            self._record_failure(cid, error)
        self._fire_turn_end(cid, outcome.value)

    def _fire_turn_end(self, chat_id: str, outcome: str) -> None:
        for cb in list(self._turn_end):
            try:
                r = cb(chat_id, outcome)
            except Exception:
                log.exception("on_turn_end callback failed")
                continue
            if asyncio.iscoroutine(r):
                task = asyncio.get_running_loop().create_task(r)
                self._tasks.add(task)
                task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("on_turn_end callback failed", exc_info=task.exception())

    # ------------------------------------------------------------------ attention

    def _attention(self) -> Any | None:
        if self.daemon.has_service("attention"):
            return self.daemon.service("attention")
        return None

    def _attention_changed(self) -> None:
        att = self._attention()
        if att is not None:
            att.changed()

    def _record_failure(self, chat_id: str, error: str | None) -> None:
        att = self._attention()
        if att is None:
            return
        row = self._row(chat_id)
        name = row["title"] or os.path.basename(row["cwd"]) or chat_id
        try:
            att.record(
                kind="failed", subject=f"chat:{chat_id}", title=f"{name}: turn failed", body=error
            )
        except Exception:
            log.exception("attention.record failed")

    def needs_you(self) -> list[NeedsYouEntry]:
        """Needs you source "chat": open permission requests and questions, oldest first."""
        rows = self.conn.execute(
            "SELECT r.request_id, r.chat_id, r.kind, r.data, r.created_at, c.title, c.cwd, c.agent,"
            " (SELECT a.id FROM agent_sessions a WHERE a.chat_session_id = c.id LIMIT 1) AS ag,"
            " (SELECT b.bot_id FROM bot_chats b WHERE b.chat_session_id = c.id LIMIT 1) AS bot"
            " FROM chat_requests r JOIN chat_sessions c ON c.id = r.chat_id"
            " WHERE r.status='open' ORDER BY r.created_at, r.rowid"
        ).fetchall()
        out = []
        for r in rows:
            data = json.loads(r["data"])
            if r["kind"] == "permission":
                title = f"Permission · {data.get('tool_name', '?')}"
                detail = data.get("summary") or None
            else:
                qs = data.get("questions") or [{}]
                title = qs[0].get("text") or "Question"
                detail = qs[0].get("header")
            name = r["title"] or os.path.basename(r["cwd"].rstrip("/")) or r["chat_id"]
            out.append(
                NeedsYouEntry(
                    key=f"{r['kind']}:{r['request_id']}",
                    kind=r["kind"],
                    ref=r["request_id"],
                    title=title,
                    detail=detail,
                    source=f"{name} ({r['agent']})",
                    bot_id=r["bot"],
                    chat_id=r["chat_id"],
                    agent_session_id=r["ag"],
                    at=r["created_at"],
                )
            )
        return out

    # ------------------------------------------------------------------ lifecycle

    def recover(self) -> None:
        """After a daemon restart: SDK callbacks were in memory, so open requests expire and turns
        that were running end as interrupted (resume happens lazily on the next send)."""
        open_rows = self.conn.execute(
            "SELECT request_id, chat_id FROM chat_requests WHERE status='open'"
        ).fetchall()
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE chat_requests SET status='expired', resolved_at=? WHERE status='open'",
                (now_ms(),),
            )
        for r in open_rows:
            self.append_event(
                r["chat_id"],
                "permission_resolved",
                {
                    "request_id": r["request_id"],
                    "decision": "canceled",
                    "message": "daemon restarted",
                },
            )
        busy = self.conn.execute(
            "SELECT id FROM chat_sessions WHERE status IN ('working','waiting','blocked')"
        ).fetchall()
        for r in busy:
            self.append_event(
                r["id"],
                "turn_finished",
                {"outcome": TurnOutcome.INTERRUPTION.value, "error": "daemon restarted"},
            )
            self._set_status(r["id"], ChatTurnStatus.INTERRUPTED)

    async def shutdown(self) -> None:
        self._closing = True
        if self._reaper is not None:
            self._reaper.cancel()
            with contextlib.suppress(BaseException):
                await self._reaper
        for rt in list(self._rt.values()):
            for p in rt.pending.values():
                if not p.future.done():
                    p.future.cancel()
            if rt.worker and not rt.worker.done():
                rt.worker.cancel()
                with contextlib.suppress(BaseException):
                    await rt.worker
            await self._drop_client(rt)
        # v2.14: a shared ACP process outlives its last chat by a few seconds; a stopping daemon
        # ends it now instead of leaving it behind
        from . import acp_pool

        await acp_pool.POOL.close_all()
        for t in list(self._tasks):
            t.cancel()


def process_env(own: dict[str, str]) -> dict[str, str]:
    """The env for a chat process: the daemon's inherited identity blanked out, then the
    session's own values on top."""
    env = {k: "" for k in _INHERITED_IDENTITY if k in os.environ}
    env.update(own)
    return env


def _event(r: Any) -> ChatEvent:
    return ChatEvent(
        chat_id=r["chat_id"], seq=r["seq"], kind=r["kind"], data=json.loads(r["data"]), at=r["at"]
    )


__all__ = ["ChatManager"]
