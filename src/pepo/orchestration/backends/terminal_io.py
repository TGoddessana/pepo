"""A hook-reporting terminal agent (Claude): wake, interrupt, read.

wake types one pointer line and presses Enter, while the agent rests and while it works: Claude
queues a line typed mid-turn and reads it at the next tool boundary (docs/07 section 7, S3).
Ported from orca (tmp/orca/src/main/runtime/...):
- what holds typing: terminal/wait/terminal-delivery-hold.ts:51-98 (a dialog or the user's draft),
  terminal-delivery-refusal.ts:8-35 (only a recognized agent takes text mid-turn)
- the text goes first, and everything is checked again right before its Enter:
  orchestration/mailbox/terminal-pointer/mailbox-pointer-submit.ts:150-240. An Enter held back
  there leaves the line in the prompt, and goes out alone once it is safe (:201-221).
- one line per batch: no second line while the first is still to be read
  (mailbox-pointer-eligibility.ts:95-116, mailbox-pointer-state.ts:287-304)
- Esc: terminal/stop/terminal-turn-stop-request.ts:283-310 and terminal-turn-stops.ts:1-5,83-101.
  Once per turn, never with input queued in the turn, and no typing until the turn ended or 10 s.
Differences: pepo takes the turn from its hook events, has no foreground-process probe, and holds
a line mid-turn when it cannot see the prompt (orca types unless it sees a reason not to).
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from dataclasses import dataclass
from typing import Any

from pepo.contracts.models import Message
from pepo.contracts.rpc import RpcError
from pepo.orchestration import text

from . import output
from .base import BackendBase, InterruptStatus, WakeStatus, WorkerRef
from .composer import PromptScreen, read_prompt_screen, same_text
from .hold import Hold

ENTER_DELAY_S = 0.05
# the longest pepo waits to see its line in the prompt before the Enter (orca waits 500 ms always:
# mailbox-pointer-stage.ts:25)
ENTER_WAIT_S = 0.5
SETTLE_S = 0.05  # output and hook events already on their way, before the last check of an Esc
TURN_STOP_HOLD_S = 10.0  # orca: terminal-turn-stops.ts:2
CONFIRM_S = 2.0  # then a line whose Enter was lost gets one more
ESC = b"\x1b"

# hook events that end a turn (or a session); UserPromptSubmit starts one, or is queued in it
_TURN_ENDS = ("Stop", "StopFailure", "Interrupt", "SessionStart", "SessionEnd")


@dataclass(frozen=True)
class _Pointer:
    ids: tuple[str, ...]
    mid_turn: bool


@dataclass(frozen=True)
class _Stop:
    turn: str
    until: float


class TerminalIO(BackendBase):
    enter_wait_s = ENTER_WAIT_S
    settle_s = SETTLE_S
    stop_hold_s = TURN_STOP_HOLD_S
    confirm_s = CONFIRM_S

    def __init__(self, orch: Any):
        super().__init__(orch)
        self._pointers: dict[str, _Pointer] = {}  # terminal id -> the last line typed there
        self._stops: dict[str, _Stop] = {}  # terminal id -> the last turn pepo stopped there

    # ------------------------------------------------------------------ what holds typing

    def _session(self, terminal_id: str) -> sqlite3.Row | None:
        """The agent of a running terminal, None when it is gone."""
        row = self.orch.conn.execute(
            "SELECT a.id, a.state, a.state_at, a.last_text, a.ended_at, t.status"
            " FROM agent_sessions a JOIN terminals t ON t.id = a.terminal_id"
            " WHERE a.terminal_id=? ORDER BY a.created_at DESC LIMIT 1",
            (terminal_id,),
        ).fetchone()
        if row is None or row["ended_at"] is not None or row["status"] != "running":
            return None
        return row

    def _screen(self, terminal_id: str) -> PromptScreen:
        try:
            return read_prompt_screen(self.orch._svc("pty").snapshot(terminal_id))
        except (AttributeError, RpcError):
            return PromptScreen("blank")

    def _turn(self, row: sqlite3.Row) -> tuple[str, int]:
        """(the running turn's identity, how many prompts were submitted in it). More than one:
        something was typed while it ran."""
        prompts, first = 0, None
        for ev in self.orch.conn.execute(
            "SELECT id, event_name FROM hook_events WHERE agent_session_id=? AND event_name IN"
            f" ('UserPromptSubmit',{','.join('?' * len(_TURN_ENDS))}) ORDER BY id DESC LIMIT 20",
            (row["id"], *_TURN_ENDS),
        ):
            if ev["event_name"] != "UserPromptSubmit":
                break
            prompts, first = prompts + 1, ev["id"]
        return (f"hook:{first}" if first is not None else f"at:{row['state_at']}"), prompts

    def _unread(self, terminal_id: str) -> bool:
        """The last line typed in this turn names mail that is still to be read."""
        p = self._pointers.get(terminal_id)
        if p is None:
            return False
        row = self.orch.conn.execute(
            f"SELECT 1 FROM messages WHERE read=0 AND id IN ({','.join('?' * len(p.ids))}) LIMIT 1",
            p.ids,
        ).fetchone()
        return row is not None

    def _stopping(self, terminal_id: str, row: sqlite3.Row) -> bool:
        stop = self._stops.get(terminal_id)
        return (
            stop is not None
            and row["state"] == "working"
            and time.monotonic() < stop.until
            and self._turn(row)[0] == stop.turn
        )

    def rested(self, ref: WorkerRef) -> None:
        """Called before each delivery: at rest, the line of the last turn holds nothing back."""
        tid = ref.terminal_id or ""
        row = self._session(tid)
        if row is None or (row["state"] == "done" and tid not in self.orch._awaiting):
            self._pointers.pop(tid, None)

    def hold(self, ref: WorkerRef) -> Hold | None:
        """Why a line cannot be typed now; None when it can."""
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
        screen = self._screen(tid)
        if screen.kind == "dialog":
            return Hold("prompt")
        if screen.kind == "composer" and screen.draft and not text.is_message_pointer(screen.draft):
            return Hold("draft")
        if working and screen.kind != "composer":
            return Hold("unverified")
        return None

    def takes_input(self, terminal_id: str) -> bool:
        ref = self.orch.ref_for_handle(f"terminal:{terminal_id}")
        return ref is not None and self.hold(ref) is None

    # ------------------------------------------------------------------ read

    def read_page(
        self, ref: WorkerRef, source: str, cursor: output.Cursor | None, limit: int
    ) -> output.Page:
        if source == "terminal":
            return output.read_terminal(self.orch._svc("pty"), ref.terminal_id or "", cursor, limit)
        agent = self.orch.conn.execute(
            "SELECT * FROM agent_sessions WHERE id=?", (ref.agent_session_id,)
        ).fetchone()
        if agent is None:
            raise output.NoTranscript("session_not_reported")
        path = output.transcript_path(self.orch.daemon, agent)
        return output.read_transcript(path, cursor, limit)

    # ------------------------------------------------------------------ wake

    async def wake(self, ref: WorkerRef, pending: list[Message], done: list[str]) -> WakeStatus:
        tid = ref.terminal_id or ""
        pty = self.orch._svc("pty")
        if pty is None or self.hold(ref) is not None:
            return "held"
        ids = [m.id for m in pending]
        line = text.format_message_pointer(len(ids), ids)
        left = self._screen(tid).draft
        if text.is_message_pointer(left):
            line = left  # an earlier line still waits for its Enter: its check reads this mail too
        else:
            await pty.send(tid, line.encode())
        if not await self._enter_is_safe(tid, line):
            return "held"  # the line stays in the prompt; the recheck submits it once it is safe
        row = self._session(tid)
        self._pointers[tid] = _Pointer(tuple(ids), row is not None and row["state"] == "working")
        self.orch._awaiting[tid] = time.monotonic()
        await pty.send(tid, b"\r")
        done += ids
        asyncio.get_running_loop().call_later(self.confirm_s, self._confirm_soon, ref)
        return "woken"

    async def _enter_is_safe(self, terminal_id: str, line: str) -> bool:
        """A separate Enter submits instead of pasting a newline, so there is a wait before it: a
        dialog may open or the user may type meanwhile, and the Enter would answer or send that."""
        end = time.monotonic() + self.enter_wait_s
        while True:
            await asyncio.sleep(ENTER_DELAY_S)
            # no await from here to the caller's write
            row = self._session(terminal_id)
            if row is None or row["state"] not in ("done", "working"):
                return False
            screen = self._screen(terminal_id)
            if screen.kind == "dialog":
                return False
            if screen.kind != "composer":
                return row["state"] == "done"
            if same_text(screen.draft, line):
                return True
            if screen.draft and not _starts(line, screen.draft):
                return False  # not only pepo's words
            if time.monotonic() >= end:
                return True  # slow to paint; the Enter arrives after the line either way

    def _confirm_soon(self, ref: WorkerRef) -> None:
        if not self.orch._closed:
            self.orch._spawn(self._confirm(ref))

    async def _confirm(self, ref: WorkerRef) -> None:
        """The Enter did not submit the line: press it once more (orca: armMailNoticeSubmitCheck)."""
        tid = ref.terminal_id or ""
        pty = self.orch._svc("pty")
        async with self.orch._lock(ref.handle):
            row = self._session(tid)
            if pty is None or row is None or row["state"] not in ("done", "working"):
                return
            screen = self._screen(tid)
            if screen.kind == "composer" and text.is_message_pointer(screen.draft):
                await pty.send(tid, b"\r")

    # ------------------------------------------------------------------ interrupt

    def _may_stop(self, terminal_id: str) -> str | None:
        """The turn one Esc would end, or None when it could do anything else: answer a prompt,
        touch the user's text, or hand queued input back to the prompt."""
        row = self._session(terminal_id)
        if row is None or row["state"] != "working":
            return None
        turn, prompts = self._turn(row)
        stop = self._stops.get(terminal_id)
        pointer = self._pointers.get(terminal_id)
        if prompts > 1 or (pointer is not None and pointer.mid_turn):
            return None
        if stop is not None and stop.turn == turn:
            return None
        screen = self._screen(terminal_id)
        return turn if screen.kind == "composer" and not screen.draft else None

    async def interrupt(self, ref: WorkerRef) -> InterruptStatus:
        """The caller holds the mailbox lock, so no line of pepo's is half typed."""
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


def _starts(line: str, draft: str) -> bool:
    """The prompt shows the first part of the line: it is still being painted."""
    return "".join(line.split()).startswith("".join(draft.split()))
