"""A terminal agent whose state pepo cannot read (one with no status hooks, or whose managed
hooks are not installed): started, read from its screen, stopped; never woken, interrupted or
closed on its own (docs/07 section 5). Since v2.12 Codex is not one of them (docs/10 section 1):
its terminal reports through per-run hooks (backends/hooked.py) and its workers are chats."""

from __future__ import annotations

from typing import Any

from pepo.contracts.models import Message
from pepo.contracts.status import AgentListStatus, Liveness

from . import output
from .base import Observation, WakeStatus, WorkerRef
from .hold import Hold
from .terminal_life import TerminalLife


class UnobservedBackend(TerminalLife):
    name = "unobserved"
    auto_close = False  # nothing says when it rests

    def observe(self, ref: WorkerRef) -> Observation:
        a = self._agent_row(ref)
        if self._exited(ref, a):
            return Observation(
                liveness=Liveness.EXITED,
                phase="exited",
                last_text=a["last_text"] if a is not None else None,
            )
        return Observation(agent_status=AgentListStatus.UNVERIFIABLE)

    async def reopen(self, ref: WorkerRef, prompt: str | None, **launch: Any) -> Any | None:
        return None

    def hold(self, ref: WorkerRef) -> Hold | None:
        row = self.orch.conn.execute(
            "SELECT status FROM terminals WHERE id=?", (ref.terminal_id,)
        ).fetchone()
        return Hold("unsupported" if row is not None and row["status"] == "running" else "gone")

    async def wake(self, ref: WorkerRef, pending: list[Message], done: list[str]) -> WakeStatus:
        return "unsupported"

    def read_page(
        self, ref: WorkerRef, source: str, cursor: output.Cursor | None, limit: int
    ) -> output.Page:
        if source != "terminal":
            raise output.NoTranscript("provider_unsupported")
        return output.read_terminal(self.orch._svc("pty"), ref.terminal_id or "", cursor, limit)
