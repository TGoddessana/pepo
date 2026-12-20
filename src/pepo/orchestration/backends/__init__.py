"""One WorkerBackend per kind of agent (base.py says what each part does)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pepo.agents.catalog import CATALOG
from pepo.agents.hook_specs import reports_state

from .base import BackendBase, WorkerRef
from .chat_answer import ChatAnswer
from .chat_io import ChatIO
from .chat_life import ChatLife
from .hooked import HookedTerminalBackend
from .terminal_answer import TerminalAnswer
from .terminal_io import TerminalIO
from .terminal_life import TerminalLife
from .unobserved import UnobservedBackend

if TYPE_CHECKING:
    from pepo.orchestration.service import Orchestrator


class ClaudeTerminalBackend(TerminalLife, TerminalIO, TerminalAnswer):
    name = "claude-terminal"


class ChatBackend(ChatLife, ChatIO, ChatAnswer):
    name = "chat"


class Backends:
    def __init__(self, orch: Orchestrator):
        self.chat: BackendBase = ChatBackend(orch)
        self.terminal: BackendBase = ClaudeTerminalBackend(orch)
        self.hooked: BackendBase = HookedTerminalBackend(orch)
        self.unobserved: BackendBase = UnobservedBackend(orch)
        self._paths = orch.daemon.paths

    def of(self, ref: WorkerRef) -> BackendBase:
        if ref.mode == "chat":
            return self.chat
        spec = CATALOG.get(ref.agent)
        if spec is not None and spec.hooks == "claude":
            return self.terminal
        # v2.12: another agent's terminal is read through its status hooks when it has them
        return self.hooked if reports_state(ref.agent, self._paths) else self.unobserved


__all__ = [
    "BackendBase",
    "Backends",
    "ChatBackend",
    "ClaudeTerminalBackend",
    "HookedTerminalBackend",
    "WorkerRef",
]
