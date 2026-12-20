"""Claude Code hook injection (P0 S4 decisions: inline `--settings`, 12 events, absolute command).

The hook command runs `pepo hook claude` through the interpreter that runs the daemon:
`<python> -m pepo.cli.hook claude`. It is absolute, so it works when the agent's PATH differs, and
it skips the `pepo` entry point, which imports every CLI group and pydantic (~110 ms); the hook
module is stdlib only (~25 ms wall, see tests/agents/test_hook_cli.py).
"""

from __future__ import annotations

import shlex
import sys

# spikes/s4/REPORT.md section 4. Interrupt is new in Claude Code 2.1.341 (Esc, permission "No").
HOOK_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PermissionRequest",
    "PostToolUse",
    "PostToolUseFailure",
    "Notification",
    "Stop",
    "StopFailure",
    "Interrupt",
    "SessionEnd",
    "PostCompact",
)
TOOL_EVENTS = frozenset({"PreToolUse", "PermissionRequest", "PostToolUse", "PostToolUseFailure"})
HOOK_TIMEOUT_S = 5
# A supervised worker's PermissionRequest hook waits for an answer from pepo; every other agent's
# returns at once. 130 s as orca (tmp/orca/src/main/agent-hooks/server/
# claude-permission-hook-hold.ts:8), past the 126 s of cli/hook.py and the daemon's 122 s.
PERMISSION_HOOK_TIMEOUT_S = 130


def hook_command(python: str | None = None) -> str:
    return f"{shlex.quote(python or sys.executable)} -m pepo.cli.hook claude"


def claude_settings(command: str | None = None) -> dict:
    cmd = command or hook_command()
    hooks: dict[str, list[dict]] = {}
    for ev in HOOK_EVENTS:
        timeout = PERMISSION_HOOK_TIMEOUT_S if ev == "PermissionRequest" else HOOK_TIMEOUT_S
        group: dict = {"hooks": [{"type": "command", "command": cmd, "timeout": timeout}]}
        if ev in TOOL_EVENTS:
            group = {"matcher": "*", **group}
        hooks[ev] = [group]
    return {"hooks": hooks}
