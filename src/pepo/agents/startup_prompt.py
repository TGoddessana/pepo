"""A first prompt for an agent that takes none on its command line (catalog prompt_mode
"stdin-after-start": aider, goose, amp, kilo, kiro ...): pepo types it in once the agent is up.

orca does the same (followupPrompt of buildAgentStartupPlan,
tmp/orca/src/shared/agent-launch/startup/tui-agent-startup.ts:199-207, pasted by the renderer):
- wait until the agent has turned bracketed paste on and its screen has stopped changing
  (the default ready signal "render-quiet-after-bracketed-paste", tui-agent-config-types.ts:10-11),
  at most 8 s (20 s is orca's longest per-agent deadline; pepo uses one for all);
- send the text as one bracketed paste, so a multi-line prompt is one message
  (agent-prompt-injection.ts:11-12);
- press Enter in a write of its own, after a settle of 500 ms: "bytes arriving does not prove the
  child attached the paste" (agent-prompt-injection.ts:13-15,34-35).

An agent that never turns bracketed paste on gets the text as typed lines when the deadline
passes. A terminal that is gone by then gets nothing.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from pepo.contracts.rpc import RpcError

log = logging.getLogger("pepo.agents")

PASTE_START, PASTE_END, SUBMIT = b"\x1b[200~", b"\x1b[201~", b"\r"
BRACKETED_PASTE_MODE = 2004
READY_TIMEOUT_S = 8.0
QUIET_S = 0.6
POLL_S = 0.1
SUBMIT_SETTLE_S = 0.5
# C0 controls (but tab and newline) and DEL would act as keys in the agent's input
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def sanitize(text: str) -> str:
    return _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n")).strip()


async def wait_ready(
    pty: Any, terminal_id: str, *, timeout: float | None = None, quiet: float | None = None
) -> bool | None:
    """True: bracketed paste is on and the screen is quiet. False: the deadline passed first.
    None: the terminal is gone."""
    timeout = READY_TIMEOUT_S if timeout is None else timeout
    quiet = QUIET_S if quiet is None else quiet
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last: list[str] | None = None
    quiet_since = loop.time()
    while True:
        try:
            snap = pty.snapshot(terminal_id)
        except (KeyError, RpcError):
            return None
        now = loop.time()
        if snap.lines != last:
            last, quiet_since = snap.lines, now
        elif BRACKETED_PASTE_MODE in snap.modes and now - quiet_since >= quiet:
            return True
        if now >= deadline:
            return False
        await asyncio.sleep(POLL_S)


async def type_prompt(
    pty: Any,
    terminal_id: str,
    prompt: str,
    *,
    timeout: float | None = None,
    quiet: float | None = None,
    settle: float | None = None,
) -> bool:
    """Paste `prompt` into the agent and submit it. False when the terminal went away."""
    text = sanitize(prompt)
    if not text:
        return False
    ready = await wait_ready(pty, terminal_id, timeout=timeout, quiet=quiet)
    if ready is None:
        return False
    try:
        if ready:
            await pty.send(terminal_id, PASTE_START + text.encode() + PASTE_END)
        else:
            # no bracketed paste: a newline would submit half the prompt, so it goes as one line
            await pty.send(terminal_id, " ".join(text.split("\n")).encode())
        await asyncio.sleep(SUBMIT_SETTLE_S if settle is None else settle)
        await pty.send(terminal_id, SUBMIT)
    except (KeyError, RpcError) as e:
        log.info("first prompt for terminal %s not typed: %s", terminal_id, e)
        return False
    return True
