"""Give an open terminal agent a brief: paste it, then press Enter, and never into a dialog.

Enter answers whatever asks on the screen: a permission, the folder trust question, the full-access
warning (where it means "No, exit"). So the agent's state and its screen are read before the paste
and again right before the Enter, with no await after that second look.
orca: tmp/orca/src/main/runtime/terminal/wait/launched-agent-write-guard.ts and
orchestration/mailbox/terminal-pointer/mailbox-pointer-submit.ts:150-240 (TerminalIO._enter_is_safe
is the same rule for a mail pointer)."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from pepo.agents.catalog import CATALOG
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import AgentState
from pepo.orchestration import text

from .composer import PromptScreen, read_prompt_screen

POLL_S = 0.1
# Codex's dialogs end with "Press enter to confirm or esc to cancel" or "Press enter to continue"
_PRESS_ENTER = re.compile(r"\bpress (?:enter|return) to (?:confirm|continue|select|submit)", re.I)
PRESS_ENTER_LINES = 6


@dataclass(frozen=True)
class Blocked:
    """Why nothing may be submitted there now."""

    kind: Literal["gone", "not_ready", "prompt_open", "draft"]
    words: str  # "its agent ..."

    def refusal(self, name: str, what: str = "Nothing was typed.") -> RpcError:
        return RpcError(
            ErrorCode.UNAVAILABLE if self.kind == "gone" else ErrorCode.BAD_STATE,
            f"{name} cannot take a brief: {self.words}. {what}",
            {"code": "inject_rejected", "reason": self.kind},
        )


_GONE = Blocked("gone", "its agent has ended")
_PROMPT = Blocked("prompt_open", "its agent is waiting on a prompt only a person can answer")
_NOT_READY = Blocked("not_ready", "its agent has not reached its prompt yet")
_DRAFT = Blocked("draft", "its prompt has typed text that is not sent yet")


def _screen(orch: Any, terminal_id: str) -> PromptScreen:
    try:
        snap = orch._svc("pty").snapshot(terminal_id)
    except (AttributeError, RpcError):
        return PromptScreen("blank")
    seen = read_prompt_screen(snap)
    if seen.kind == "unknown":
        bottom = [ln for ln in snap.lines if ln.strip()][-PRESS_ENTER_LINES:]
        if any(_PRESS_ENTER.search(ln) for ln in bottom):
            return PromptScreen("dialog")
    return seen


def what_blocks(orch: Any, terminal_id: str) -> Blocked | None:
    """Read before anything is typed. Synchronous."""
    a = orch.conn.execute(
        "SELECT a.agent, a.state, a.list_status, a.ended_at, t.status FROM agent_sessions a"
        " JOIN terminals t ON t.id = a.terminal_id WHERE a.terminal_id=?"
        " ORDER BY a.created_at DESC, a.rowid DESC LIMIT 1",
        (terminal_id,),
    ).fetchone()
    if a is None or a["ended_at"] is not None or a["status"] != "running":
        return _GONE
    if a["state"] in (AgentState.WAITING, AgentState.BLOCKED) or a["list_status"] == "blocked":
        return _PROMPT
    screen = _screen(orch, terminal_id)
    if screen.kind == "dialog":
        return _PROMPT
    spec = CATALOG.get(a["agent"])
    if a["state"] is None and spec is not None and spec.hooks:
        # no hook yet: it may still stand at a startup screen pepo does not know
        return _NOT_READY
    if screen.kind == "composer" and screen.draft and not text.is_message_pointer(screen.draft):
        return _DRAFT
    return None


def paste(brief: str) -> bytes:
    """A bracketed paste, as a terminal sends one: line breaks as CR, which do not submit inside it.
    An ESC in the text could end the paste early and type the rest as keys."""
    body = brief.replace("\x1b", "").replace("\r\n", "\n").replace("\n", "\r")
    return f"\x1b[200~{body}\x1b[201~".encode()


async def submit_brief(
    orch: Any,
    terminal_id: str,
    brief: str,
    *,
    enter_delay_s: float,
    dialog_wait_s: float,
    still_wanted: Callable[[], None] | None = None,
) -> None:
    """Raises when a dialog is up before the paste, or stays up after it: no Enter was pressed, so
    the start fails and its coordinator reads why. still_wanted raises once the Dispatch is no longer
    to be started (an abandon lands without waiting)."""
    pty = orch._svc("pty")
    if pty is None:
        raise RpcError(ErrorCode.UNAVAILABLE, "pty service not running")
    handle = f"terminal:{terminal_id}"
    async with orch._lock(handle):  # never between a mail pointer and its Enter
        blocked = what_blocks(orch, terminal_id)
        if blocked is not None:
            raise blocked.refusal(handle)
        orch._awaiting[terminal_id] = time.monotonic()
        await pty.send(terminal_id, paste(brief))
        end = time.monotonic() + dialog_wait_s
        delay, interrupted = enter_delay_s, False
        while True:
            await asyncio.sleep(delay)  # the agent redraws its prompt before it takes Enter
            if still_wanted is not None:
                still_wanted()
            blocked = what_blocks(orch, terminal_id)
            if blocked in (_GONE, _PROMPT):
                if blocked is _GONE or time.monotonic() >= end:
                    raise blocked.refusal(
                        handle, "The brief was typed but not submitted; pepo pressed no key."
                    )
                delay, interrupted = POLL_S, True
                continue
            screen = _screen(orch, terminal_id)
            if interrupted and screen.kind == "composer" and not screen.draft:
                # the dialog swallowed the paste: the prompt is empty again
                interrupted, delay = False, enter_delay_s
                await pty.send(terminal_id, paste(brief))
                continue
            break
        # no await since the last look
        orch._awaiting[terminal_id] = time.monotonic()
        await pty.send(terminal_id, b"\r")
