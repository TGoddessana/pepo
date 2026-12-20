"""Answering an Antigravity terminal worker's permission prompt (contracts v2.14, docs/10-p5.html
section 9). Ported from orca
(tmp/orca/src/main/runtime/orchestration/workers/approvals/antigravity-terminal-approval-holds.ts).

agy has no hook that takes an answer. Its prompt is read from the screen (agy_prompt.py), offered
to the coordinator and the person as a worker approval, answered by typing the digit of the
single-use allow or refuse option, and closed when the prompt leaves the screen.

The rules, as in orca:
- a hold belongs to one supervised worker's terminal and one prompt (its fingerprint); a new
  prompt in the same terminal closes the old hold (takeOpenApproval, :86-140);
- before a key is typed the screen is read again: the same prompt must still be there and the
  option must still have the same digit, and that is checked once more right at the write
  (answer, :142-214);
- the answer counts when the prompt then leaves the screen; when it does not, the approval is
  open again and the caller is told to try again (reopenOrClose, :216-230);
- an option the prompt does not offer (allowing a request pepo cannot show whole, elevation) is
  never typed: that prompt stays with a person at the terminal;
- a prompt that left without pepo's key was answered in the terminal: allowed when the agent
  works again, refused when agy's decline notice is on screen (closeFromScreen, :262-271).

A hold sits in the orchestrator's table of holds, so `approve` and `deny` find it, with
`answering` set for as long as it lives: hook events of the agent only leave a note on it, and
the screen decides how it closed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from ..approval_holds import ENDED, EVIDENCE_STEP_S, TERMINAL_ONLY, UNKNOWN, Hold
from . import agy_prompt
from .base import AnswerResult

AGENT = "antigravity"
log = logging.getLogger("pepo.orchestration")


class AgyHold(Hold):
    prompt: agy_prompt.Prompt
    watcher: asyncio.Task[None] | None = None
    typing: bool = False


def _holds(orch: Any) -> dict[str, AgyHold]:
    """terminal id -> its open hold."""
    table = getattr(orch, "_agy_open", None)
    if table is None:
        table = orch._agy_open = {}
    return table


def _bound(orch: Any, h: AgyHold) -> bool:
    """The terminal still runs the worker the hold was opened for (stillBound, :296-303)."""
    agent = orch.caller_agent(f"terminal:{h.terminal_id}")
    if agent is None or agent["id"] != h.session_id or agent["ended_at"] is not None:
        return False
    d = orch.worker_dispatch_of(f"terminal:{h.terminal_id}", active_only=True)
    return d is not None and d["id"] == h.dispatch_id


def _same(orch: Any, h: AgyHold) -> agy_prompt.Prompt | None:
    lines = orch._screen(h.terminal_id)
    current = agy_prompt.parse(lines) if lines is not None else None
    return current if current and current.fingerprint == h.prompt.fingerprint else None


async def _first(orch: Any, read: Any) -> Any:
    """The first thing `read` says within the evidence time, else None (first-within.ts)."""
    end = time.monotonic() + orch.hold_evidence_s
    while True:
        got = read()
        if got is not None or time.monotonic() >= end:
            return got
        await asyncio.sleep(EVIDENCE_STEP_S)


def _release(orch: Any, h: AgyHold) -> None:
    if h.watcher is not None and h.watcher is not asyncio.current_task():
        h.watcher.cancel()
    h.watcher = None
    if _holds(orch).get(h.terminal_id) is h:
        del _holds(orch)[h.terminal_id]
    orch._holds.pop(h.approval_id, None)
    if not h.answer.done():
        h.answer.set_result(None)


def _close(orch: Any, h: AgyHold, how: Any) -> None:
    _release(orch, h)
    orch._close_approval(h.approval_id, how or UNKNOWN)


def _close_from_screen(orch: Any, h: AgyHold, lines: list[str] | None) -> None:
    if not _bound(orch, h):
        return _close(orch, h, ENDED)
    agent = orch.caller_agent(f"terminal:{h.terminal_id}")
    if agent is not None and agent["state"] == "working":
        return _close(orch, h, ("worker-terminal", "allow"))
    if lines is not None and agy_prompt.shows_declined(lines):
        return _close(orch, h, ("worker-terminal", "deny"))
    return _close(orch, h, h.how)


def _left(orch: Any, h: AgyHold) -> bool:
    """Close the hold when its prompt is no longer the one on screen (closeIfPromptLeft)."""
    if not _bound(orch, h):
        _close(orch, h, ENDED)
        return True
    lines = orch._screen(h.terminal_id)
    if lines is not None and _same(orch, h) is None:
        _close_from_screen(orch, h, lines)
        return True
    return False


async def _watch(orch: Any, h: AgyHold) -> None:
    while orch._holds.get(h.approval_id) is h:
        await asyncio.sleep(orch.hold_poll_s)
        if h.typing or orch._holds.get(h.approval_id) is not h:
            continue
        row = orch._approval_row(h.approval_id)
        if row is None or row["state"] != "open":
            return _release(orch, h)  # closed another way (the worker ended, a person answered)
        if _left(orch, h):
            return


async def take(orch: Any, agent: Any) -> Any | None:
    """agy asks for permission in a supervised worker's terminal: open an approval for the
    prompt on its screen. Returns the approval, or None when there is nothing pepo can offer."""
    if getattr(agent, "agent", None) != AGENT or not getattr(agent, "terminal_id", None):
        return None
    d = orch._held_dispatch(agent)
    if d is None:
        return None
    tid = agent.terminal_id

    def read() -> agy_prompt.Prompt | None:
        lines = orch._screen(tid)
        return agy_prompt.parse(lines) if lines is not None else None

    prompt = await _first(orch, read)
    if prompt is None:
        return None
    d = orch._held_dispatch(agent)  # the worker may have ended while the screen was read
    if d is None:
        return None
    existing = _holds(orch).get(tid)
    if existing is not None:
        if (
            existing.dispatch_id == d["id"]
            and existing.prompt.fingerprint == prompt.fingerprint
            and _bound(orch, existing)
        ):
            return orch._get_approval(existing.approval_id)
        _close(orch, existing, None)
    approval = orch._open_approval(
        d,
        tool=prompt.tool,
        title=prompt.title,
        detail=prompt.detail,
        reason=prompt.reason,
        terminal_id=tid,
    )
    if prompt.allow is None:
        # no single-use allow to type: approving stays with a person at the terminal
        with orch.daemon.store.tx() as c:
            c.execute("UPDATE worker_approvals SET person_only=1 WHERE id=?", (approval.id,))
        orch._publish_approval(approval.id)
    h = AgyHold(
        approval_id=approval.id,
        dispatch_id=d["id"],
        session_id=agent.id,
        terminal_id=tid,
        tool=prompt.tool,
        input=prompt.fingerprint,
        helper=None,
        tool_use_id=None,
        transcript=None,
        answer=asyncio.get_running_loop().create_future(),
        gone=lambda: False,
        answering=True,  # hook events only leave a note; the screen closes it
        shows_dialog=True,
    )
    h.prompt = prompt
    orch._holds[approval.id] = h
    _holds(orch)[tid] = h
    h.watcher = asyncio.get_running_loop().create_task(_watch(orch, h))
    return approval


def seen(orch: Any, agent: Any) -> None:
    """From the hook path: never makes agy's hook wait."""
    if getattr(agent, "agent", None) != AGENT:
        return
    tasks: set[asyncio.Task[Any]] = orch.__dict__.setdefault("_agy_tasks", set())
    task = asyncio.get_running_loop().create_task(_take_quietly(orch, agent))
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def _take_quietly(orch: Any, agent: Any) -> None:
    try:
        await take(orch, agent)
    except Exception:  # the prompt stays in the terminal, as before v2.14
        log.exception("antigravity prompt of %s could not be offered", getattr(agent, "id", "?"))


async def answer(orch: Any, approval: Any, decision: str) -> AnswerResult:
    """Type the digit of the single-use option. "unsupported" leaves the prompt with a person at
    the terminal; "not_open" says it is no longer the prompt on screen."""
    h = orch._holds.get(approval.id)
    if not isinstance(h, AgyHold) or h.typing:
        return AnswerResult("not_open")
    if not _bound(orch, h):
        _release(orch, h)
        orch._not_taken[approval.id] = ENDED
        return AnswerResult("not_open")
    option = h.prompt.option(decision)
    if option is None:
        # orca approval_option_missing: "A person must answer it in the worker's terminal."
        _release(orch, h)
        orch._not_taken[approval.id] = TERMINAL_ONLY
        return AnswerResult("unsupported")
    h.typing = True
    try:
        before = await _first(orch, lambda: orch._screen(h.terminal_id))
        if before is None and _bound(orch, h):
            # antigravity-terminal-approval-holds.ts:195-199: no answer was sent; it stays open
            return AnswerResult(
                "retry",
                message=f"pepo could not read the worker's screen to check {approval.id}, so it"
                " sent no answer. Try again.",
            )
        live = _same(orch, h) if before is not None else None
        live_option = live.option(decision) if live else None
        if before is None or live_option is None or live_option.key != option.key:
            how = UNKNOWN
            if before is not None and _bound(orch, h):
                agent = orch.caller_agent(f"terminal:{h.terminal_id}")
                if agent is not None and agent["state"] == "working":
                    how = ("worker-terminal", "allow")
                elif agy_prompt.shows_declined(before):
                    how = ("worker-terminal", "deny")
            _release(orch, h)
            orch._not_taken[approval.id] = how
            return AnswerResult("not_open")
        pty = orch._svc("pty")
        # asked again at the write itself: nothing is awaited between this look and the key
        still = _same(orch, h)
        if pty is None or still is None or (still.option(decision) or option).key != option.key:
            _release(orch, h)
            orch._not_taken[approval.id] = UNKNOWN
            return AnswerResult("not_open")
        try:
            await pty.send(h.terminal_id, option.key.encode())
        except Exception:
            if _bound(orch, h) and _same(orch, h) is not None:
                # nothing was typed and it still asks: open again (reopenOrClose, :218-225)
                return AnswerResult(
                    "retry",
                    message=f"pepo could not send the answer to {approval.id} in the worker's"
                    " terminal. Try again.",
                )
            _release(orch, h)
            orch._not_taken[approval.id] = TERMINAL_ONLY
            return AnswerResult("not_open")
        left = await _first(
            orch,
            lambda: (
                True if orch._screen(h.terminal_id) is not None and not _same(orch, h) else None
            ),
        )
        if not left:
            if _bound(orch, h) and _same(orch, h) is not None:
                # the terminal did not take the key and the same prompt is still up: the
                # approval opens again, as orca does (reopenOrClose, :218-225, :236-249)
                return AnswerResult(
                    "retry",
                    message=f"The worker's terminal did not take the answer to {approval.id}, so"
                    " the prompt is still open. Try again.",
                )
            _release(orch, h)
            orch._not_taken[approval.id] = TERMINAL_ONLY
            return AnswerResult("not_open")
        _release(orch, h)
        return AnswerResult("answered", reason_delivered=False)
    finally:
        h.typing = False
