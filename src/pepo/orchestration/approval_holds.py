"""The terminal side of worker approvals: one record per PermissionRequest hook that waits for an
answer. Port of tmp/orca/src/main/runtime/orchestration/workers/approvals/
{terminal-worker-approval-hold,terminal-worker-approval-holds,terminal-worker-approval-book,
terminal-helper-approval-hold}.ts and agent-hooks/server/claude-permission-hook-hold.ts.

`pepo hook claude` waits for hook.ingest's response, and that handler waits here. Claude draws its
dialog at the same time, so the user can answer in the terminal, and Claude then leaves the hook
waiting (docs/07 S1). A hold therefore ends, with no answer, when
- a hook event says the call went on (agent_moved_on),
- the dialog left the worker's screen (an allowed command posts nothing until it finishes),
- the hook hung up, the budget ran out, or the worker ended.
An answer is written only to a dialog that is still up, and counts only once Claude took it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pepo.agents.hook_specs import answers_permission_hook, shows_own_dialog
from pepo.contracts.models import WorkerApproval
from pepo.contracts.status import AgentState

from . import approval_text, claude_dialog
from .core import ACTIVE_DISPATCH, OrchestratorCore

log = logging.getLogger("pepo.orchestration")

# orca: claude-permission-hook-hold.ts:8, "past Claude's 2:00 auto-block, inside the script's 126 s
# curl and the entry's 130 s timeout" (here: cli/hook.py HOLD_TIMEOUT_S and agents/hooks.py
# PERMISSION_HOOK_TIMEOUT_S)
HOLD_S = 122.0
POLL_S = 0.5  # orca: terminal-worker-approval-holds.ts DIALOG_POLL_MS
EVIDENCE_S = 3.0  # orca: first-within.ts WAIT_MS
EVIDENCE_STEP_S = 0.1
# with no transcript to ask: how long a hook event that contradicts pepo's answer may take (the
# user's "No" posts Interrupt within 0.1-0.5 s, docs/07 S3)
CONTRARY_S = 0.5
OPEN_CALLS_MAX = 32  # orca: claude-tool-request-identity.ts MAX_OPEN_TOOL_USES
ENDING_WORKER = ("stopping", "stopped", "stop_unknown", "failed", "succeeded", "abandoned")

TERMINAL_ONLY: claude_dialog.Close = ("terminal-only", None)
ENDED: claude_dialog.Close = ("worker-ended", None)
UNKNOWN: claude_dialog.Close = ("unknown", None)


@dataclass
class OpenCall:
    tool_use_id: str
    tool: str | None
    input: str  # fingerprint()
    helper: str | None


def fingerprint(tool_input: Any) -> str:
    """Tells one call's input from another's without keeping it: a Write carries a whole file."""
    raw = json.dumps(tool_input, sort_keys=True, default=str).encode()
    return hashlib.sha1(raw, usedforsecurity=False).hexdigest()


@dataclass
class Hold:
    approval_id: str
    dispatch_id: str
    session_id: str
    terminal_id: str
    tool: str | None
    input: str
    helper: str | None  # the subagent that asked; Claude draws its dialog only after the hook ends
    tool_use_id: str | None
    transcript: str | None
    answer: asyncio.Future[dict[str, Any] | None]
    gone: Callable[[], bool]  # the hook process hung up
    dialog_seen: bool = False
    answering: bool = False  # claimed: only the answer may end it now
    how: claude_dialog.Close | None = None  # what a hook event said while answering
    ran: bool = False
    started: float = field(default_factory=time.monotonic)
    # v2.14: the agent's own dialog is up while its hook waits (Claude). False for an agent that
    # asks its hooks first and prompts only when none decides (Codex).
    shows_dialog: bool = True


def permission_response(decision: str, message: str | None) -> dict[str, Any]:
    """What the hook prints. Never updatedPermissions: an answer covers this one request only
    (claude-permission-hook-hold.ts:44-52)."""
    verdict: dict[str, Any] = {"behavior": "allow"}
    if decision != "allow":
        verdict = {"behavior": "deny", "message": message or approval_text.DEFAULT_DENY}
    return {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": verdict}}


class ApprovalHoldsMixin(OrchestratorCore):
    def __init__(self, daemon: Any):
        super().__init__(daemon)
        self.hold_s = HOLD_S
        self.hold_poll_s = POLL_S
        self.hold_evidence_s = EVIDENCE_S
        self.hold_contrary_s = CONTRARY_S
        self._holds: dict[str, Hold] = {}
        self._open_calls: dict[str, list[OpenCall]] = {}  # agent session -> calls not finished
        # how a prompt closed when Claude did not take pepo's answer (terminal_answer.py -> _answer)
        self._not_taken: dict[str, claude_dialog.Close] = {}

    # -- implemented by approvals.py

    def _open_approval(self, d: sqlite3.Row, **fields: Any) -> WorkerApproval:
        raise NotImplementedError

    def _approval_row(self, approval_id: str) -> sqlite3.Row | None:
        raise NotImplementedError

    def _close_approval(self, approval_id: str, how: claude_dialog.Close) -> None:
        raise NotImplementedError

    def _note_warning(self, approval_id: str, warning: str) -> None:
        raise NotImplementedError

    # ------------------------------------------------------------------ the hook waits

    async def permission_hook(self, agent: Any, event: dict[str, Any]) -> dict[str, Any] | None:
        """A terminal agent's PermissionRequest hook waits here for an answer. Returns what
        `pepo hook` prints (hookSpecificOutput) or None to leave the prompt to the terminal."""
        if event.get("tool_name") == "AskUserQuestion":
            return None  # a question, not a permission
        if not answers_permission_hook(str(getattr(agent, "agent", ""))):
            # v2.14: only an agent whose hook takes an answer is held (Claude, Codex); another
            # agent's hook would wait for nothing and its own prompt would be late
            return None
        d = self._held_dispatch(agent)
        if d is None:
            return None  # not a supervised worker: the terminal's own prompt is all there is
        helper = event.get("agent_id") if isinstance(event.get("agent_id"), str) else None
        if helper is not None:
            # Holding hides a helper's dialog, so only where someone in pepo can answer or see it
            # (terminal-helper-approval-hold.ts:34-44)
            if not (
                self.settings.coordinator_approvals
                or approval_text.is_chat_handle(d["creator_handle"] or "")
            ):
                return None
        else:
            other = next(
                (
                    h
                    for h in self._holds.values()
                    if h.session_id == agent.id and h.helper is None and not h.answer.done()
                ),
                None,
            )
            if other is not None:
                # two prompts in one terminal: the screen cannot say which one it shows, so
                # neither is answered here (terminal-worker-approval-holds.ts:75-81)
                self.release_hold(other, TERMINAL_ONLY)
                return None
        hold = self._admit(agent, d, event, helper)
        try:
            return await self._wait_answer(hold)
        except asyncio.CancelledError:
            # a stopping daemon leaves the row to its next start, which can look at the terminal
            if not (self._closed or getattr(self.daemon, "_stopping", False)):
                self.release_hold(hold, self._unanswered(hold))
            raise
        finally:
            if not hold.answering:  # else answer_hold still waits for proof that Claude took it
                self._holds.pop(hold.approval_id, None)

    def _held_dispatch(self, agent: Any) -> sqlite3.Row | None:
        if not agent.terminal_id or getattr(agent, "ended_at", None):
            return None
        d = self.worker_dispatch_of(f"terminal:{agent.terminal_id}", active_only=True)
        if d is None or not d["supervised"] or d["worker_state"] in ENDING_WORKER:
            return None
        return d

    def _admit(self, agent: Any, d: sqlite3.Row, event: dict[str, Any], helper: str | None) -> Hold:
        tool = approval_text.bounded(event.get("tool_name"), 80, one_line=True)
        kind = approval_text.bounded(event.get("agent_type"), 40, one_line=True)
        title = f"Allow {tool or 'this tool call'}?"
        if helper is not None:
            title += f" · from the worker's {f'{kind} ' if kind else ''}helper"
        approval = self._open_approval(
            d,
            tool=tool,
            title=title,
            detail=approval_text.tool_detail(event.get("tool_input")),
            terminal_id=agent.terminal_id,
            from_helper=helper is not None,
        )
        transcript = event.get("transcript_path")
        hold = Hold(
            approval_id=approval.id,
            dispatch_id=d["id"],
            session_id=agent.id,
            terminal_id=agent.terminal_id,
            tool=event.get("tool_name"),
            input=fingerprint(event.get("tool_input")),
            helper=helper,
            tool_use_id=self._call_of(agent.id, event, helper),
            # a helper's calls are in a transcript of its own, which the event does not name
            transcript=transcript if isinstance(transcript, str) and helper is None else None,
            answer=asyncio.get_running_loop().create_future(),
            gone=self._hangup_check(),
            shows_dialog=shows_own_dialog(str(getattr(agent, "agent", ""))),
        )
        self._holds[approval.id] = hold
        return hold

    def _hangup_check(self) -> Callable[[], bool]:
        """Whether the hook behind the running rpc call still listens. The server reads nothing
        while a call runs (daemon/server.py serve), so a dead hook shows only as its EOF."""
        task = asyncio.current_task()
        for conn in list(getattr(self.daemon, "connections", {}).values()):
            if task in getattr(conn, "inflight", ()):
                return lambda: bool(conn.closed or conn.reader.at_eof())
        return lambda: False

    async def _wait_answer(self, h: Hold) -> dict[str, Any] | None:
        while not h.answer.done():
            self._look(h)
            await asyncio.wait({h.answer}, timeout=self.hold_poll_s)
            if h.answer.done() or h.answering:
                continue  # the answer ends it, or its failure closes the row
            if self._approval_row(h.approval_id) is None:
                return None  # reset deleted it
            if h.gone():
                # an agent that died takes its hook with it: let its exit be told first
                await asyncio.sleep(min(self.hold_poll_s, 0.3))
                if not h.answer.done() and not h.answering:
                    self.release_hold(h, await self._settled(h))
            elif time.monotonic() - h.started >= self.hold_s:
                self.release_hold(h, await self._settled(h))
            elif h.dialog_seen and not self._look(h):
                await asyncio.sleep(min(self.hold_poll_s, EVIDENCE_STEP_S))
                if self._look(h):
                    continue  # only caught between two repaints
                how = claude_dialog.close_how(await self._record(h))
                if not h.answer.done() and not h.answering:
                    self.release_hold(h, how or UNKNOWN)
        return h.answer.result()

    def _look(self, h: Hold) -> bool:
        """Whether the lead's dialog is on the screen now; notes the first time, and its warning."""
        if h.helper is not None:
            return False
        lines = self._screen(h.terminal_id)
        if lines is None or not claude_dialog.shows_dialog(lines):
            return False
        h.dialog_seen = True
        warning = claude_dialog.dialog_warning(lines)
        if warning:
            self._note_warning(h.approval_id, warning)
        return True

    def _screen(self, terminal_id: str | None) -> list[str] | None:
        pty = self._svc("pty")
        if pty is None or not terminal_id:
            return None
        try:
            return list(pty.snapshot(terminal_id).lines)
        except Exception:  # the terminal is gone
            return None

    async def _record(self, h: Hold) -> claude_dialog.ToolRecord:
        if not h.transcript or not h.tool_use_id:
            return claude_dialog.ToolRecord()
        return await asyncio.to_thread(claude_dialog.read_tool_record, h.transcript, h.tool_use_id)

    async def _settled(self, h: Hold) -> claude_dialog.Close:
        """terminal-worker-approval-holds.ts settle(): how a prompt pepo can no longer answer
        stands."""
        return claude_dialog.close_how(await self._record(h)) or self._unanswered(h)

    def _unanswered(self, h: Hold) -> claude_dialog.Close:
        d = self._dispatch_row(h.dispatch_id)
        if d is None or d["status"] not in ACTIVE_DISPATCH or d["worker_state"] in ENDING_WORKER:
            return ENDED
        a = self.conn.execute(
            "SELECT ended_at FROM agent_sessions WHERE id=?", (h.session_id,)
        ).fetchone()
        if a is None or a["ended_at"] is not None:
            return ENDED
        if h.helper is not None:
            return TERMINAL_ONLY  # its dialog shows now that the hook lets go
        lines = self._screen(h.terminal_id)
        if not h.dialog_seen or lines is None or claude_dialog.shows_dialog(lines):
            return TERMINAL_ONLY
        return UNKNOWN

    # ------------------------------------------------------------------ it ends

    def release_hold(self, h: Hold, how: claude_dialog.Close) -> None:
        """Close the prompt pepo did not answer and let its hook go. While an answer is on its way
        this only notes what the user decided, if anything: the answer, or its failure, closes it.
        Whatever else the agent does then is what it does after the answer."""
        if h.answering:
            if how[1] is not None:
                h.how = h.how or how
            return
        if h.answer.done():
            return
        h.answer.set_result(None)
        self._close_approval(h.approval_id, how)

    def agent_moved_on(self, agent: Any, event: dict[str, Any]) -> None:
        """Every other hook event of that agent: a waiting prompt was answered in the terminal.
        (S1: Claude never kills the waiting hook, so pepo must let it go.)"""
        name = event.get("hook_event_name")
        holds = [h for h in self._holds.values() if h.session_id == agent.id]
        helper = event.get("agent_id") if isinstance(event.get("agent_id"), str) else None
        if name in ("PostToolUse", "PostToolUseFailure"):
            for h in holds:
                if self._is_call(h, event, helper):
                    h.ran = True
                    # it ran, failed or not: it was allowed
                    self.release_hold(h, ("worker-terminal", "allow"))
        elif name == "Interrupt":
            for h in holds:
                # "No", or Esc, which answers an open prompt "No"; a helper ends with the turn
                self.release_hold(h, ("worker-terminal", "deny") if h.helper is None else UNKNOWN)
        elif name in ("Stop", "StopFailure", "UserPromptSubmit", "SessionStart", "SessionEnd"):
            for h in holds:
                if h.helper == helper or name in ("SessionStart", "SessionEnd"):
                    self.release_hold(h, UNKNOWN)
        # Notification ("needs your permission") and PostCompact say nothing about the prompt, and
        # PreToolUse may be a parallel call's: _wait_answer sees the dialog leave
        self._track_call(agent.id, str(name), event, helper)

    # -- PermissionRequest carries no tool_use_id: it asks about the one open call with the same
    #    owner, tool and input (claude-tool-request-identity.ts:38-50)

    def _track_call(self, sid: str, name: str, event: dict[str, Any], helper: str | None) -> None:
        tuid = event.get("tool_use_id")
        calls = self._open_calls.get(sid, [])
        if name == "PreToolUse" and isinstance(tuid, str):
            calls = [
                *calls,
                OpenCall(
                    tuid, event.get("tool_name"), fingerprint(event.get("tool_input")), helper
                ),
            ][-OPEN_CALLS_MAX:]
        elif name in ("PostToolUse", "PostToolUseFailure"):
            calls = [c for c in calls if c.tool_use_id != tuid]
        elif name in ("SessionStart", "SessionEnd"):
            calls = []
        elif name in ("UserPromptSubmit", "Stop", "StopFailure", "Interrupt"):
            calls = [c for c in calls if c.helper != helper]
        if calls:
            self._open_calls[sid] = calls
        else:
            self._open_calls.pop(sid, None)

    def _call_of(self, sid: str, event: dict[str, Any], helper: str | None) -> str | None:
        if isinstance(event.get("tool_use_id"), str):
            return event["tool_use_id"]
        asked = fingerprint(event.get("tool_input"))
        same = [
            c
            for c in self._open_calls.get(sid, [])
            if c.helper == helper and c.tool == event.get("tool_name") and c.input == asked
        ]
        return same[0].tool_use_id if len(same) == 1 else None

    @staticmethod
    def _is_call(h: Hold, event: dict[str, Any], helper: str | None) -> bool:
        tuid = event.get("tool_use_id")
        if h.tool_use_id and isinstance(tuid, str):
            return h.tool_use_id == tuid
        return (
            h.helper == helper
            and h.tool == event.get("tool_name")
            and h.input == fingerprint(event.get("tool_input"))
        )

    # ------------------------------------------------------------------ pepo answers

    async def answer_hold(
        self, approval_id: str, decision: str, message: str
    ) -> tuple[bool, claude_dialog.Close]:
        """Give the waiting hook its answer, and wait until Claude took it. (False, how) when the
        prompt closed another way first. The row is claimed already: nobody else answers now."""
        h = self._holds.get(approval_id)
        if h is None or h.answer.done():
            return False, UNKNOWN
        h.answering = True
        try:
            # a dialog may not be painted yet when the mail about it is read
            # (terminal-worker-approval-holds.ts:232-243)
            # (an agent that asks its hooks before it shows a prompt has no dialog to wait for)
            if (
                h.helper is None
                and h.shows_dialog
                and not await self._within(lambda: h.how or self._look(h))
            ):
                h.answer.set_result(None)
                return False, claude_dialog.close_how(await self._record(h)) or UNKNOWN
            if h.how or h.gone() or h.answer.done():
                how = h.how or self._unanswered(h)
                if not h.answer.done():
                    h.answer.set_result(None)
                return False, how
            h.answer.set_result(permission_response(decision, message))
            return await self._taken(h, decision, message)
        finally:
            if not h.answer.done():
                h.answer.set_result(None)
            self._holds.pop(approval_id, None)

    async def _taken(
        self, h: Hold, decision: str, message: str
    ) -> tuple[bool, claude_dialog.Close]:
        """Whether Claude took the answer just written (terminal-worker-approval-hold.ts
        claudeTookAnswer). It takes a hook's answer at once, so its dialog leaves."""
        ok = (True, UNKNOWN)
        if h.helper is not None or not h.shows_dialog:
            # nothing of a helper's is on screen; and an agent that asks its hooks first (Codex)
            # shows no dialog at all once a hook has answered
            return ok
        left = await self._within(lambda: h.how or h.ran or not self._look(h))
        if not left:
            return False, TERMINAL_ONLY  # it dropped pepo's answer and still asks
        record = await self._record(h)
        # a deny is written at once, so with a transcript only its record proves it
        proof_due = decision == "deny" and record.seen
        end = time.monotonic() + (self.hold_evidence_s if proof_due else self.hold_contrary_s)
        while (
            claude_dialog.took_answer(record, decision, message) is None
            and h.how is None
            and time.monotonic() < end
        ):
            await asyncio.sleep(EVIDENCE_STEP_S)
            record = await self._record(h)
        took = claude_dialog.took_answer(record, decision, message)
        if took:
            return ok
        if took is False or proof_due:
            return False, claude_dialog.close_how(record) or h.how or UNKNOWN
        # No transcript: hook events. A deny by pepo posts none (S1), so any is the user's.
        if h.how is not None and h.how[1] != decision:
            return False, h.how
        return ok

    async def _within(self, read: Callable[[], Any]) -> bool:
        """True as soon as `read` says something, False when it stays silent for the evidence time
        (first-within.ts)."""
        end = time.monotonic() + self.hold_evidence_s
        while not read():
            if time.monotonic() >= end:
                return False
            await asyncio.sleep(EVIDENCE_STEP_S)
        return True

    def prompt_still_up(self, terminal_id: str | None) -> bool:
        """After a restart: the agent waits on a prompt whose hook is gone."""
        a = self.caller_agent(f"terminal:{terminal_id}") if terminal_id else None
        if a is None or a["ended_at"] is not None or a["state"] != AgentState.WAITING:
            return False
        lines = self._screen(terminal_id)
        return lines is None or claude_dialog.shows_dialog(lines)

    async def shutdown(self) -> None:
        self._closed = True
        for h in list(self._holds.values()):
            if not h.answer.done():
                h.answer.set_result(None)  # the row stays open for the next start to settle
        await super().shutdown()
