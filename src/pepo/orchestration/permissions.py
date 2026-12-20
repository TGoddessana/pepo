"""What a new worker may do and where it runs: chat or terminal, and with whose permission
(docs/07 section 1, "worker default permission").
orca: tmp/orca/src/main/runtime/rpc/methods/orchestration/worker/start/worker-chat-permission.ts,
worker-chat-lineage.ts and structured-workers/orchestration-worker-start-mode.ts.

Who asked for the work never matters, only which chat starts the worker:
- a chat worker started by a chat inherits that chat's permission mode;
- every other worker follows settings.json worker_permission.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from pepo.agents.catalog import CATALOG
from pepo.contracts.models import AgentMode
from pepo.contracts.rpc import ErrorCode, RpcError

from .core import OrchestratorCore
from .lineage import in_bot_lineage

# orca: tmp/orca/src/shared/agent-launch/permissions/tui-agent-permission-choice.ts:38-62
CLAUDE_MODE = {
    "ask": "default",
    "accept-edits": "acceptEdits",
    "auto": "auto",
    "full-access": "bypassPermissions",
}
# Modes a chat hands on. Any other (plan, dontAsk) becomes ask, as in orca's savedChatPermissionMode.
INHERITED = frozenset(CLAUDE_MODE.values())

# orca: tmp/orca/src/main/agent-launch/agent-launch-mode-wording.ts:9
LINEAGE_CHATS = "Workers started from a bot's chat, and their workers, run as chats"


def has_chat(agent: str) -> bool:
    """Whether pepo can run this agent as a structured chat: Claude (Agent SDK), Codex
    (app-server) and every ACP agent (v2.12, docs/10)."""
    spec = CATALOG.get(agent)
    return spec is not None and spec.chat is not None


def worker_chat(agent: str | None) -> bool:
    """Whether a worker of this agent is a chat unless a terminal is asked for (Codex: only its
    app-server lets pepo answer its questions and stop its turn, docs/10 section 1)."""
    spec = CATALOG.get(agent or "")
    return spec is not None and spec.worker_chat


def _name(agent: str) -> str:
    spec = CATALOG.get(agent)
    return spec.name if spec is not None else agent


class PermissionsMixin(OrchestratorCore):
    def start_mode(
        self,
        caller: str,
        requested: AgentMode | None,
        *,
        agent: str | None = None,
        earlier: str | None = None,
    ) -> AgentMode:
        """Chat or terminal. A bot's chat and every worker under it start chats whatever was asked
        for (orca's worker-start has no way to ask for a terminal there); an agent with no chat of
        its own falls back to a terminal, never refuses. Elsewhere the caller's choice stands, and
        a chat that cannot run is refused before anything is created
        (tmp/orca/src/main/agent-launch/agent-launch-mode.ts:283-300).

        earlier: the Dispatch this start retries or follows up."""
        chat_ok = has_chat(agent) if agent else True
        if in_bot_lineage(self.conn, caller, earlier):
            return "chat" if chat_ok else "terminal"
        if requested == "chat" and not chat_ok:
            raise RpcError(
                ErrorCode.INVALID_PARAMS,
                f"{_name(agent or '')} can't open as a chat here because this agent has no"
                " structured session. Start it in a terminal instead.",
            )
        return requested or ("chat" if worker_chat(agent) else "terminal")

    def start_mode_warning(
        self,
        caller: str,
        requested: AgentMode | None,
        *,
        agent: str | None = None,
        earlier: str | None = None,
    ) -> str | None:
        """What to tell the caller when the worker runs somewhere else than it asked, for
        WorkerStarted.warnings."""
        if not in_bot_lineage(self.conn, caller, earlier):
            return None
        if agent and not has_chat(agent):
            return (
                f"{LINEAGE_CHATS}, but {_name(agent)} has no structured session; started a"
                " terminal agent worker instead. It follows its own permission settings, not"
                " the bot's."
            )
        if requested == "terminal":
            return f"{LINEAGE_CHATS}; started a chat instead of a terminal."
        return None

    def launch_permission(self, caller: str, agent: str, mode: AgentMode) -> dict[str, Any]:
        """Extra AgentService.launch arguments: permission_mode, chat_owner."""
        if mode == "chat":
            chat = self._caller_chat(caller)
            if chat is not None:
                inherited = chat["permission_mode"]
                pm = inherited if inherited in INHERITED else CLAUDE_MODE["ask"]
            else:
                # "own" has no flag to leave out in a chat: it asks
                pm = CLAUDE_MODE.get(self.settings.worker_permission, CLAUDE_MODE["ask"])
            return {"permission_mode": pm, "chat_owner": "worker"}
        choice = self.settings.worker_permission
        # own: no flag, so the agent's own configuration decides
        return {} if choice == "own" else {"permission_mode": CLAUDE_MODE[choice]}

    def _caller_chat(self, caller: str) -> sqlite3.Row | None:
        """The chat session that calls: "chat:<id>", or the one behind "bot-chat:<id>"."""
        kind, _, ref = caller.partition(":")
        if kind == "bot-chat":
            row = self.conn.execute(
                "SELECT chat_session_id FROM bot_chats WHERE id=?", (ref,)
            ).fetchone()
            ref = row[0] if row is not None else ""
        elif kind != "chat":
            return None
        return self.conn.execute("SELECT * FROM chat_sessions WHERE id=?", (ref,)).fetchone()
