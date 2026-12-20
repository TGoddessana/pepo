"""How domain packages plug into the daemon, so lanes can work in parallel.

Each domain package (store, pty, agents, git, workspace, chat, bots, orchestration, skills) may
have a module `pepo/<domain>/rpc.py` with:

    from pepo.contracts.runtime import rpc_method, CallContext, DaemonContext

    async def setup(daemon: DaemonContext) -> None:      # optional, run once at daemon start
        daemon.register_service("pty", PtyManager(daemon))

    async def shutdown(daemon: DaemonContext) -> None:   # optional

    @rpc_method("terminal.create")
    async def terminal_create(cc: CallContext, p: TerminalCreateParams) -> Terminal: ...

The daemon imports every `pepo.<domain>.rpc` that exists, in SETUP_ORDER, and serves the methods
they decorate. Params arrive validated (rpc.METHODS); return the result model (or a dict).
Raise rpc.RpcError for refusals. Publish pushes with daemon.publish(topic, model).

Services talk to each other through daemon.service(name) and the Protocols below, never by
importing another lane's internals, so each lane can be tested with a fake.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel

from .paths import PepoPaths

SETUP_ORDER = [
    "store",
    "notify",  # before the domains, so their setup() can add attention sources
    "attention",
    "pty",
    # v2.13 (docs/11): before "agents", so that a start made while the daemon is still coming
    # up (a worker resumed after a restart, held mail) already finds the selected account and
    # the usage status line. Both stand alone: they need only the store.
    "accounts",
    "usage",
    "agents",
    "git",
    "workspace",
    "chat",
    "orchestration",
    "bots",
    "connectors",  # v2.3 lane K: service "connectors" (needs "bots"; finds "access" lazily)
    "automations",  # v2.3 lane J: service "automations" (needs "bots", "connectors" lazily)
    "skills",
    # v2.13 (docs/11): each stands alone
    "sessions",
    "mcp",
]

Handler = Callable[["CallContext", Any], Awaitable[Any]]
_HANDLERS: dict[str, Handler] = {}


def rpc_method(name: str) -> Callable[[Handler], Handler]:
    def deco(fn: Handler) -> Handler:
        if name in _HANDLERS and _HANDLERS[name] is not fn:
            raise RuntimeError(f"rpc method registered twice: {name}")
        _HANDLERS[name] = fn
        return fn

    return deco


def registered_handlers() -> dict[str, Handler]:
    return dict(_HANDLERS)


@runtime_checkable
class Store(Protocol):
    """SQLite in WAL mode with migrations applied. Single asyncio thread: plain sqlite3 is fine."""

    conn: sqlite3.Connection

    def tx(self) -> AbstractContextManager[sqlite3.Connection]:
        """BEGIN IMMEDIATE ... COMMIT (ROLLBACK on error). Nesting is allowed (savepoints)."""
        ...


class DaemonContext(Protocol):
    paths: PepoPaths
    store: Store
    started_at: int

    def publish(self, topic: str, data: BaseModel | dict[str, Any]) -> None: ...

    def register_service(self, name: str, service: Any) -> None: ...

    def service(self, name: str) -> Any:
        """KeyError when the lane providing it is absent."""
        ...

    def has_service(self, name: str) -> bool: ...

    def add_listener(self, topics: list[str], fn: Callable[[str, Any], None]) -> None:
        """In-process: fn(topic, data) after each publish of a listed topic ("*" = all), on the
        loop thread, with the same dumped payload subscribers get. fn must not block."""
        ...


StreamRunner = Callable[[Any, Any], Awaitable[None]]  # (asyncio.StreamReader, StreamWriter)


@dataclass
class StreamTakeover:
    """A handler (terminal.attach) returns this to take over the connection.

    The server (lane A) writes the JSON-RPC response line for `result`, then, with no await in
    between, calls `run(reader, writer)` and awaits it. `run` must take the snapshot and register
    the client before its first await (P0 S1 bug 6). After `run` returns the server closes the
    connection. While `run` is active the server reads nothing from this connection.
    """

    result: Any
    run: StreamRunner


@dataclass
class CallContext:
    daemon: DaemonContext
    caller: str = "owner"  # "owner" | "terminal:<id>" | "chat:<id>" | "bot-chat:<id>"
    conn_id: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
    client: str = "cli"  # v2.8: what system.hello said (HelloParams.client)

    @property
    def is_owner(self) -> bool:
        return self.caller == "owner"

    @property
    def is_person(self) -> bool:
        """v2.8. True only for the TUI. "owner" alone also covers a CLI call that came without a
        token, which an agent can make, so approvals and settings must check this instead
        (docs/07 section 4; orca never counts its CLI as a person either)."""
        return self.client == "tui" and self.caller == "owner"


# ---------------------------------------------------------------- cross-lane service protocols


class PtyService(Protocol):
    """service('pty'), lane C."""

    async def create(
        self,
        *,
        argv: list[str],
        cwd: str,
        env: dict[str, str],
        cols: int,
        rows: int,
        title: str,
        worktree_id: str | None,
        kind: str = "shell",
        terminal_id: str | None = None,
        before_spawn: Callable[[str], None] | None = None,
    ) -> Any:  # returns models.Terminal
        """`terminal_id` lets the caller pick the id; `before_spawn(terminal_id)` runs after the
        terminals row exists and before the child starts (so FK rows can be inserted before the
        child's first hook event)."""
        ...

    async def send(self, terminal_id: str, data: bytes) -> None: ...

    async def close(self, terminal_id: str) -> None: ...

    def snapshot(self, terminal_id: str) -> Any: ...  # rpc.TerminalSnapshot

    def resize(self, terminal_id: str, cols: int, rows: int) -> None: ...

    def attach(
        self, terminal_id: str, *, cols: int, rows: int, redraw: str, readonly: bool
    ) -> StreamTakeover: ...

    def add_exit_listener(self, fn: Callable[[str, int | None], Any]) -> None:
        """fn(terminal_id, exit_code) when a terminal's child exits."""
        ...


class AgentService(Protocol):
    """service('agents'), lane C. Launches terminal agents with hooks injected."""

    async def launch(
        self,
        *,
        worktree_id: str,
        agent: str,
        prompt: str | None,
        mode: str = "terminal",
        model: str | None = None,
        permission_mode: str | None = None,
        parent_session_id: str | None = None,
        extra_env: dict[str, str] | None = None,
        append_system_prompt: str | None = None,
        effort: str | None = None,
        resume: str | None = None,
        chat_owner: str | None = None,
        user_permission: bool = True,
    ) -> Any:  # models.AgentSession
        """v2.8: effort is the agent's own level name. resume = a provider_session_id: the new
        terminal (or chat) continues that conversation, with hooks attached again. chat_owner
        overrides chat_sessions.owner ("worker" for every orchestration worker). v2.9:
        user_permission False leaves out the Permissions choice of Settings > Agents (workers)."""
        ...

    async def stop(self, agent_session_id: str) -> None: ...


class WorkspaceService(Protocol):
    """service('workspace'), lane B."""

    async def create_worktree(
        self,
        *,
        project_id: str,
        name: str,
        branch: str | None = None,
        base: str | None = None,
        comment: str | None = None,
        run_setup: bool | None = None,
    ) -> Any: ...  # models.Worktree

    def get_worktree(self, worktree_id: str) -> Any: ...

    def get_project(self, project_id: str) -> Any: ...


class ChatService(Protocol):
    """service('chat'), lane E. Structured sessions (Claude Agent SDK)."""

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
    ) -> Any:  # models.ChatSession
        """tool_policy (v2.3, models.ToolPolicy): "read_only" / "none" force permission_mode
        "default" and decide every tool call in can_use_tool without a card."""
        ...

    async def send(
        self,
        chat_id: str,
        text: str,
        author: str | None = None,
        *,
        display: dict[str, Any] | None = None,
    ) -> None:
        """v2.6 display: {"display_text": str, "source": connectors.MessageSource dict}, merged
        into the stored user_message data; `text` is still what the agent gets.
        v2.5: when the turn for an owner's message (no author, "owner" or "you via <kind>")
        starts, the chat's unread notes ("system" events with automation_result) go to the agent
        ahead of the words, once (pepo.chat.notes); the stored user_message keeps the words.
        v2.8: a queued message is only promised. Right before its turn ChatManager.queue_gate (set
        by orchestration) may take agent mail back; the turn_started event names the message."""
        ...

    async def release(self, chat_id: str) -> None:
        """v2.4: stop the chat's agent process once its turn is over; the chat stays and its next
        message resumes the session. Idle processes are also stopped after PEPO_CHAT_IDLE_CLOSE_S
        (default 900 s)."""
        ...

    def last_turn_text(self, chat_id: str) -> str | None:
        """v2.3: the last assistant_text of the newest finished turn (not bot.reply notes), for
        connectors and automation results. None when the turn said nothing."""
        ...

    async def interrupt(self, chat_id: str) -> None:
        """The user's stop: ends the turn, cancels open cards and DROPS the queued messages."""
        ...

    async def interrupt_turn(self, chat_id: str) -> bool:
        """v2.8: end only the running turn; queued messages stay and the next one starts. False
        when no turn ran, or a card is open (a prompt is answered, never cancelled, by mail)."""
        ...

    async def respond_permission(
        self, chat_id: str, request_id: str, decision: Any, *, by: str | None = None
    ) -> None:
        """v2.8 by: who answered ("coordinator"), stored in permission_resolved as data.by."""
        ...

    def append_event(self, chat_id: str, kind: str, data: dict[str, Any]) -> Any:
        """Store and publish a ChatEvent that did not come from the agent, e.g. `pepo bot reply`
        notes (kind "assistant_text" with data.via="bot.reply") or system lines. Returns it."""
        ...

    def on_turn_end(self, callback: Callable[[str, str], Awaitable[None] | None]) -> None:
        """callback(chat_id, outcome) after each turn; bots/groups use it for hand-offs."""
        ...


class BotService(Protocol):
    """service('bots'), lane F. Bot records, home folders, bot chats and who may ask."""

    def get_bot(self, ref: str) -> Any:
        """models.Bot by id or name; RpcError NOT_FOUND when missing."""
        ...

    def list_bots(self) -> list[Any]: ...

    async def ensure_chat(
        self, bot_id: str, *, kind: str = "home", title: str | None = None
    ) -> Any:
        """models.BotChat, creating the chat session (ChatService.start in the bot folder, with
        the preamble and PEPO_CALLER=bot-chat:<id>) when needed. kind "home": the one Home Chat."""
        ...

    async def wake(
        self,
        bot_id: str,
        text: str,
        *,
        bot_chat_id: str | None = None,
        author: str = "pepo",
        display: dict[str, Any] | None = None,
    ) -> None:
        """Deliver `text` as a new turn to the bot (its Home Chat unless bot_chat_id). Queues
        when a turn is running. Refuses paused bots with RpcError REFUSED. v2.6 display: passed
        to ChatService.send with the message (kept while queued)."""
        ...

    def bot_of_caller(self, caller: str) -> Any | None:
        """(models.Bot, models.BotChat) for a "bot-chat:<id>" caller, else None."""
        ...

    def request_refusal(
        self,
        target_ref: str,
        *,
        sender: str,
        type: str | None,
        to_other_chat: bool = False,
        from_worker: bool = False,
    ) -> Any:
        """None when caller `sender` may mail the bot, else an object with .code and .message
        (orca bot-request-policy.ts:106-133). Used by `orchestration send --to bot:<name>`."""
        ...

    def can_ask(self, bot_id: str, asker: str) -> bool:
        """Owner always; others only when listed in bot.members (docs/04 section 7)."""
        ...


class BotActivityService(Protocol):
    """service('bot_activity'), v2.6 lane O. Records what bots did (table bot_activity) and
    publishes each new line on "bot.activity.entry". Callers that may run without it check
    daemon.has_service("bot_activity") first; record never raises (logs instead)."""

    def record(self, bot_id: str, kind: str, **fields: Any) -> Any:
        """Store a models.BotActivityEntry (fields as in the model) and return it, or None."""
        ...

    def list(
        self, bot_id: str | None = None, limit: int = 20, before: int | None = None
    ) -> list[Any]: ...


class MailService(Protocol):
    """service('orchestration'), lane I. Delivers mail and wakes the recipient: a terminal agent
    gets one line typed into its PTY, a chat session gets a turn (docs/04 section 9).
    Handles: "terminal:<id>", "chat:<id>", "bot:<name>" (BotService.wake), "owner"."""

    async def send(
        self,
        *,
        frm: str,
        to: str,
        subject: str,
        body: str = "",
        type: str = "status",
        priority: str = "normal",
        run_id: str | None = None,
        payload: dict[str, Any] | None = None,
        thread_id: str | None = None,
    ) -> Any: ...  # models.Message


class AttentionService(Protocol):
    """service('attention'), lane A. The global Needs you list is the union of named sources.

    Lanes register a source once in setup(), then call changed() whenever their part may have
    changed. The service recomputes and publishes needs_you.changed when the list differs. pepo
    never writes tmux options (v2.0); `pepo status --needs-count` is for the user's status-right.
    """

    def add_source(self, name: str, fn: Callable[[], list[Any]]) -> None:
        """fn() -> list[models.NeedsYouEntry], read from the store, cheap and synchronous."""
        ...

    def changed(self) -> None: ...

    def record(
        self, *, kind: str, subject: str, title: str, body: str | None = None, notify: bool = True
    ) -> Any:
        """Add an Activity inbox entry (models.ActivityEntry) and, if notify, a desktop
        notification (macOS osascript / Linux notify-send, skipped when PEPO_NO_NOTIFY=1)."""
        ...


def iter_domain_modules() -> Iterator[str]:
    for name in SETUP_ORDER:
        yield f"pepo.{name}.rpc"
