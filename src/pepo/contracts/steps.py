"""v2.6: one plain line for a tool call, shared by the chat screen (folded steps) and
bot.overview (a card's steps). Same input, same words, in both places.

The agent's own words come first: Claude's Bash and Task/Agent tools carry a short `description`
of what the call is for ("Fetch the README from GitHub"), the line a person would say. Without
one, a short line is made from the tool and its main argument. Never the raw command: that stays
in the expanded view.

Plain ASCII punctuation only ("..." not an ellipsis): these lines reach every terminal.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

STEP_LABEL_MAX = 60

_SPACES = re.compile(r"\s+")


def _clip(text: str, n: int = STEP_LABEL_MAX) -> str:
    s = _SPACES.sub(" ", text).strip()
    if len(s) <= n:
        return s
    return s[: max(n - 3, 1)].rstrip() + "..."


def _base(path: Any) -> str:
    s = str(path or "").rstrip("/")
    return s.rsplit("/", 1)[-1] or s


def _first_words(command: str, n: int = 3) -> str:
    words = command.strip().split()
    return " ".join(words[:n])


def step_label(
    tool_name: str, tool_input: dict[str, Any] | None, summary: str | None = None
) -> str:
    """The one-line label of a tool call (at most STEP_LABEL_MAX chars)."""
    inp = tool_input or {}
    desc = inp.get("description")
    if isinstance(desc, str) and desc.strip():
        return _clip(desc)
    name = tool_name or "tool"
    if name == "Bash":
        cmd = str(inp.get("command") or "")
        return _clip(f"Ran {_first_words(cmd)}" if cmd.strip() else "Ran a command")
    if name == "Read":
        return _clip(f"Read {_base(inp.get('file_path'))}")
    if name in ("Edit", "MultiEdit", "NotebookEdit"):
        return _clip(f"Edited {_base(inp.get('file_path') or inp.get('notebook_path'))}")
    if name == "Write":
        return _clip(f"Wrote {_base(inp.get('file_path'))}")
    if name == "Grep":
        return _clip(f"Searched for {inp.get('pattern') or ''}".rstrip())
    if name == "Glob":
        return _clip(f"Looked for {inp.get('pattern') or 'files'}")
    if name == "WebFetch":
        host = urlparse(str(inp.get("url") or "")).netloc
        return _clip(f"Fetched {host}" if host else "Fetched a page")
    if name == "WebSearch":
        return _clip(f"Searched the web for {inp.get('query') or ''}".rstrip())
    if name == "TodoWrite":
        return "Updated the plan"
    if name in ("Task", "Agent"):
        return _clip(f"Asked a helper: {inp.get('prompt') or ''}".rstrip(": "))
    if name.startswith("mcp__"):
        parts = name.split("__")
        server = parts[1] if len(parts) > 1 else "tool"
        tool = parts[2] if len(parts) > 2 else ""
        return _clip(f"Used {server} {tool}".strip())
    if summary and summary.strip():
        return _clip(summary)
    return _clip(name)
