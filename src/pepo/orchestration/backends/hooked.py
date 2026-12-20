"""A terminal agent that reports through status hooks but is not Claude: Codex in a terminal,
every agent whose hooks the person keeps installed, and the OpenCode and Pi families through their
plugins (docs/10-p5.html sections 1 and 4).

v2.12 only read such a terminal. v2.14 also types into it, the way orca does for every agent it
recognizes (tmp/orca/src/main/runtime/...):

- wake: one pointer line and Enter, while the agent rests and, for the agents whose hooks tell
  pepo about every prompt, while it works ("agents queue or steer text sent mid-turn",
  terminal/wait/terminal-delivery-refusal.ts:8-26). The text goes first and everything is checked
  again right before its Enter (orchestration/mailbox/terminal-pointer/mailbox-pointer-submit.ts
  :150-240); one line per batch (mailbox-pointer-eligibility.ts:95-116).
- what holds typing: a prompt or a startup screen (the agent's state, and the bottom of its
  screen for a dialog's footer), and the person's own typing: a key pressed in the last 1.5 s, or
  text typed and not sent, for up to ten minutes (terminal/wait/terminal-delivery-hold.ts:17-21,
  39-98 ACTIVE_TYPING_HOLD_MS, USER_INPUT_HOLD_CAP_MS).
- interrupt: Esc, once per turn, never with input queued in the turn
  (terminal/stop/terminal-turn-stop-request.ts:283-310, terminal-turn-stops.ts:83-101).
- answer: a supervised worker's permission prompt is answered through the hook that waits for
  it, for the agents whose hook takes an answer (backends/terminal_answer.py, pepo.agents.
  hook_specs.HOOK_ANSWERS: Claude, and Codex, whose PermissionRequest hook has the same contract).
  Antigravity's prompt is read from its screen and answered with a digit key (agy_holds.py).
  Every other agent's own prompt is answered in its terminal, and the row says it waits.

How this differs from the Claude backend (terminal_io.py) and from orca:

- pepo cannot read these agents' prompt boxes. orca can for a few (OpenCode, Pi, Antigravity and
  the `❯ › »` composers, shared/terminal/input/); pepo knows what the person typed instead,
  because every key of an attached client passes through the daemon (PtyManager.input_facts).
- an agent whose hooks do not report its own permission prompts (QUIET_PROMPTS: its approval
  pause looks like "working") is typed into only while it rests. Enter typed into a prompt pepo
  cannot see would answer it. orca types into those too.
- the Enter that was lost: with no prompt box to look at, a line typed at rest is confirmed by
  the turn it starts (a hook event); when none comes in two seconds, Enter is pressed once more.
"""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import time
from typing import Any

from pepo.agents.blocked import blocked_reason
from pepo.agents.hook_specs import HOOK_SPECS
from pepo.contracts.models import Message
from pepo.contracts.rpc import RpcError
from pepo.orchestration import text

from . import agy_prompt, output
from .base import InterruptStatus, WakeStatus, WorkerRef
from .hold import Hold
from .terminal_answer import TerminalAnswer
from .terminal_io import ENTER_DELAY_S, ESC, TerminalIO, _Pointer, _Stop
from .terminal_life import TerminalLife

ACTIVE_TYPING_HOLD_S = 1.5  # terminal-delivery-hold.ts:17
USER_INPUT_HOLD_CAP_S = 600.0  # claude-open-dialog-hold.ts:4
DIALOG_LINES = 6
# the footers of agents' dialogs: Codex ("Press enter to confirm or esc to cancel"), OpenCode
# ("enter confirm"), agy ("↑/↓ ... esc to cancel"), y/n questions
_DIALOG_FOOTER = re.compile(
    r"\bpress (?:enter|return) to (?:confirm|continue|select|submit)"
    r"|\besc(?:ape)? to (?:cancel|reject|deny|go back)"
    r"|\benter\s+(?:to\s+)?confirm\b"
    r"|\(y/n\)|\[y/n\]|\by(?:es)?/n(?:o)?\b\s*[:?]?\s*$",
    re.IGNORECASE,
)

# Agents whose hooks do not say when the agent itself asks for a permission: nothing between
# PreToolUse and PostToolUse tells a pause for an approval from a slow tool (docs/10 section 4:
# gemini has four events, cursor and command-code none for prompts, kiro-events.ts:9 "approval
# pauses remain working", dsh-events.ts:136, amp's plugin allows every tool.call itself).
QUIET_PROMPTS = frozenset(
    {"gemini", "cursor", "command-code", "kiro", "dsh", "amp", "prime-agent", "mimo-code"}
)


def shows_dialog_footer(lines: list[str]) -> bool:
    bottom = [ln for ln in lines if ln.strip()][-DIALOG_LINES:]
    return any(_DIALOG_FOOTER.search(ln) for ln in bottom)


class HookedIO(TerminalIO):
    """TerminalIO for an agent whose prompt box pepo cannot read."""

    def _lines(self, terminal_id: str) -> list[str]:
        try:
            return list(self.orch._svc("pty").snapshot(terminal_id).lines)
        except (AttributeError, RpcError):
            return []

    def _dialog_up(self, terminal_id: str) -> bool:
        lines = self._lines(terminal_id)
        if shows_dialog_footer(lines) or blocked_reason(lines) is not None:
            return True
        # agy's own permission dialog: a wake line holds a "1", which picks its first option at
        # once (terminal/wait/antigravity-mail-screen-guard.ts:36-49)
        return self._agent(terminal_id) == "antigravity" and agy_prompt.has_dialog(lines)

    def _typing(self, terminal_id: str) -> bool:
        """The person is typing there, or left text unsent."""
        pty = self.orch._svc("pty")
        facts = getattr(pty, "input_facts", None)
        if facts is None:
            return False
        at, pending = facts(terminal_id)
        if at is None:
            return False
        since = time.monotonic() - at
        return since < ACTIVE_TYPING_HOLD_S or (pending and since <= USER_INPUT_HOLD_CAP_S)

    def _agent(self, terminal_id: str) -> str:
        row = self.orch.conn.execute(
            "SELECT agent FROM agent_sessions WHERE terminal_id=? ORDER BY created_at DESC LIMIT 1",
            (terminal_id,),
        ).fetchone()
        return row["agent"] if row is not None else ""

    def hold(self, ref: WorkerRef) -> Hold | None:
        tid = ref.terminal_id or ""
        row = self._session(tid)
        if row is None:
            return Hold("gone")
        if row["state"] is None:
            return Hold("starting")
        if row["state"] == "waiting":
            return Hold("prompt")
        if row["state"] == "blocked":
            return Hold("blocked", row["last_text"])
        working = row["state"] == "working"
        if working and self._stopping(tid, row):
            return Hold("stopping")
        if working and self._unread(tid):
            return Hold("unread")
        typed = self.orch._awaiting.get(tid)
        if typed is not None and time.monotonic() - typed <= self.orch.pointer_grace_s:
            return Hold("unread")  # its turn has not started yet
        if self._dialog_up(tid):
            return Hold("prompt")
        if self._typing(tid):
            return Hold("draft")
        if working and self._agent(tid) in QUIET_PROMPTS:
            return Hold("unverified")  # a prompt of its own would look like this
        return None

    async def wake(self, ref: WorkerRef, pending: list[Message], done: list[str]) -> WakeStatus:
        tid = ref.terminal_id or ""
        pty = self.orch._svc("pty")
        if pty is None or self.hold(ref) is not None:
            return "held"
        ids = [m.id for m in pending]
        line = text.format_message_pointer(len(ids), ids)
        before = self._session(tid)
        at_rest = before is not None and before["state"] == "done"
        events = self._event_mark(before)
        await pty.send(tid, line.encode())
        if not await self._enter_is_safe(tid, line):
            # the line stays typed; the person sees it, and pepo types no second one over it
            self.orch._awaiting[tid] = time.monotonic()
            return "held"
        row = self._session(tid)
        self._pointers[tid] = _Pointer(tuple(ids), row is not None and row["state"] == "working")
        self.orch._awaiting[tid] = time.monotonic()
        await pty.send(tid, b"\r")
        done += ids
        if at_rest:
            asyncio.get_running_loop().call_later(
                self.confirm_s, self._confirm_started, ref, events
            )
        return "woken"

    def _event_mark(self, row: sqlite3.Row | None) -> int:
        if row is None:
            return 0
        got = self.orch.conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM hook_events WHERE agent_session_id=?", (row["id"],)
        ).fetchone()
        return int(got[0])

    async def _enter_is_safe(self, terminal_id: str, line: str) -> bool:
        """The wait orca always makes before the Enter (mailbox-pointer-stage.ts:25, 500 ms), and
        then the same look as before the line: a dialog may have opened, the person may have
        typed, the agent may have gone."""
        end = time.monotonic() + self.enter_wait_s
        while time.monotonic() < end:
            await asyncio.sleep(ENTER_DELAY_S)
        # no await from here to the caller's write
        row = self._session(terminal_id)
        if row is None or row["state"] not in ("done", "working"):
            return False
        return not self._dialog_up(terminal_id) and not self._typing(terminal_id)

    def _confirm_started(self, ref: WorkerRef, events: int) -> None:
        if not self.orch._closed:
            self.orch._spawn(self._confirm_by_events(ref, events))

    async def _confirm_by_events(self, ref: WorkerRef, events: int) -> None:
        """A line typed at rest starts a turn, and a turn sends a hook event. None since the
        Enter: it was lost (the agent was still painting), so it is pressed once more
        (orca: armMailNoticeSubmitCheck)."""
        tid = ref.terminal_id or ""
        pty = self.orch._svc("pty")
        async with self.orch._lock(ref.handle):
            row = self._session(tid)
            if pty is None or row is None or row["state"] != "done":
                return
            if self._event_mark(row) != events or self._dialog_up(tid) or self._typing(tid):
                return
            await pty.send(tid, b"\r")

    def _may_stop(self, terminal_id: str) -> str | None:
        row = self._session(terminal_id)
        if row is None or row["state"] != "working":
            return None
        if self._agent(terminal_id) in QUIET_PROMPTS:
            return None  # Esc would answer a prompt pepo cannot see
        turn, prompts = self._turn(row)
        stop = self._stops.get(terminal_id)
        pointer = self._pointers.get(terminal_id)
        if prompts > 1 or (pointer is not None and pointer.mid_turn):
            return None
        if stop is not None and stop.turn == turn:
            return None
        if self._dialog_up(terminal_id) or self._typing(terminal_id):
            return None
        return turn

    async def interrupt(self, ref: WorkerRef) -> InterruptStatus:
        tid = ref.terminal_id or ""
        pty = self.orch._svc("pty")
        turn = self._may_stop(tid) if pty is not None else None
        if turn is None:
            return "unavailable"
        await asyncio.sleep(self.settle_s)
        if self._may_stop(tid) != turn:  # no await from here to the key
            return "unavailable"
        self._stops[tid] = _Stop(turn, time.monotonic() + self.stop_hold_s)
        await pty.send(tid, ESC)
        return "requested"

    def read_page(
        self, ref: WorkerRef, source: str, cursor: output.Cursor | None, limit: int
    ) -> output.Page:
        if source != "terminal":
            raise output.NoTranscript("provider_unsupported")
        return output.read_terminal(self.orch._svc("pty"), ref.terminal_id or "", cursor, limit)


class HookedTerminalBackend(TerminalLife, HookedIO, TerminalAnswer):
    name = "hooked-terminal"

    def resume_of(self, ref: WorkerRef) -> str | None:
        """What `resume=` reopens this worker's conversation: the catalog's rule over what its
        hooks reported (an id, or the session file for the agents that resume by path). orca
        keeps a terminal worker's conversation for the same use
        (worker-resume-session-capture.ts:12-26, agent-resume-argv.ts:46-68)."""
        from pepo.agents.catalog import can_resume, resume_target

        a = self._agent_row(ref)
        if a is None or a["state"] is None or not can_resume(ref.agent):
            return None
        path = a["transcript_path"]
        if isinstance(path, str) and path and not os.path.exists(os.path.expanduser(path)):
            path = None
        target = resume_target(ref.agent, self._conversation(a), path)
        return target or None

    async def reopen(self, ref: WorkerRef, prompt: str | None, **launch: Any) -> Any | None:
        """The agent's own resume words in a new terminal of the same worktree, when its hooks
        told pepo which conversation it is in. None otherwise: the caller starts a fresh agent
        and tells it the earlier work."""
        target = self.resume_of(ref)
        if target is None or not ref.worktree_id:
            return None
        launch.pop("display", None)
        return await self.orch._svc("agents").launch(
            worktree_id=ref.worktree_id,
            agent=ref.agent,
            prompt=prompt,
            mode="terminal",
            resume=target,
            user_permission=False,  # a worker follows worker_permission (docs/08 s5)
            **launch,
        )

    async def answer(
        self, ref: WorkerRef, approval: Any, decision: str, message: str | None
    ) -> Any:
        from pepo.agents.hook_specs import answers_permission_hook

        from .base import AnswerResult

        if ref.agent == "antigravity":
            # v2.14: agy's prompt is read from its screen and answered with the digit of its
            # single-use option (agy_holds.py; imported here: it needs the orchestrator's holds,
            # which import this package)
            from . import agy_holds

            return await agy_holds.answer(self.orch, approval, decision)
        if not answers_permission_hook(ref.agent):
            return AnswerResult("unsupported")  # its prompt is answered in its terminal
        return await super().answer(ref, approval, decision, message)


__all__ = ["HOOK_SPECS", "HookedIO", "HookedTerminalBackend", "QUIET_PROMPTS"]
