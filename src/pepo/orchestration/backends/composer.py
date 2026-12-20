"""What a Claude terminal's screen says about its prompt: the user's unsent text, a dialog that
would take a key as its answer, or neither can be told.

Ported from orca (stablyai/orca @ 19f0a42, MIT), for the one composer pepo types into:
- the composer and its typed text: tmp/orca/src/shared/terminal/input/terminal-composer-draft.ts
  :227-347 (a prompt row under a ruled line, closed by another; dim text is a placeholder or a
  suggestion, never the user's; the painted caret over a suggestion's first glyph :163-176)
- dialogs: pepo.orchestration.claude_dialog (claude-open-dialog-hold.ts:52-55)
Differences: orca starts at the cursor and accepts an unclosed box when the cursor is visible;
pepo reads the lowest complete box, and says "unknown" for anything else, so its callers can hold
their typing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

from pepo.agents.blocked import blocked_reason
from pepo.orchestration.claude_dialog import shows_dialog
from pepo.pty.vt import Cell, VtState

_PROMPT_ROW = re.compile(r"^\s*❯")
_PROMPT_PREFIX = re.compile(r"^\s*❯\s?")
_TOP_RULE = re.compile(r"^\s*[─━]{8,}")  # the top rule may carry a label
_RULE = re.compile(r"^\s*[─━]{8,}\s*$")
MAX_FOOTER_LINES = 12  # orca: agent-composer-draft-reader.ts:22 MAX_COMPOSER_FOOTER_LINES

# the footers of Claude's other overlays (trust, /config), next to the ones shows_dialog knows
_OVERLAY_FOOTER = re.compile(
    r"\b(?:enter|return) to (?:confirm|submit)|\besc to (?:exit|close|go back)", re.IGNORECASE
)
OVERLAY_LINES = 4
# Claude 2.1.346 shows it in the prompt while a typed line waits (docs/07 S3); never the user's text
QUEUED_HINT = "Press up to edit queued messages"


@dataclass(frozen=True)
class PromptScreen:
    """composer: the prompt is open and `draft` is what the user typed in it ("" for nothing)."""

    kind: Literal["composer", "dialog", "unknown", "blank"]
    draft: str = ""


def _overlay(lines: list[str]) -> bool:
    bottom = [ln for ln in lines if ln.strip()][-OVERLAY_LINES:]
    return shows_dialog(lines) or any(_OVERLAY_FOOTER.search(ln) for ln in bottom)


def read_prompt_screen(snap: Any) -> PromptScreen:
    """`snap`: rpc.TerminalSnapshot (its `ansi` carries dim and reverse; without it every
    character counts as typed, which only holds more)."""
    lines = list(snap.lines)
    if not any(ln.strip() for ln in lines):
        return PromptScreen("blank")
    box = _composer_rows(lines)
    if box is None:
        dialog = _overlay(lines) or blocked_reason(lines) is not None
        return PromptScreen("dialog" if dialog else "unknown")
    top, bottom = box
    if _overlay(lines[bottom + 1 :]):
        return PromptScreen("dialog")  # the box above it is only quoted text
    draft = _typed_text(_cells(snap)[top:bottom])
    return PromptScreen("composer", "" if same_text(draft, QUEUED_HINT) else draft)


def _composer_rows(lines: list[str]) -> tuple[int, int] | None:
    """(the prompt row, the rule that closes the box) of the lowest complete composer."""
    for i in range(len(lines) - 1, 0, -1):
        if not _PROMPT_ROW.match(lines[i]) or not _TOP_RULE.match(lines[i - 1]):
            continue
        for j in range(i + 1, len(lines)):
            if _RULE.match(lines[j]):
                footer = sum(1 for ln in lines[j + 1 :] if ln.strip())
                return (i, j) if footer <= MAX_FOOTER_LINES else None
        return None
    return None


def _cells(snap: Any) -> list[list[Any]]:
    ansi = getattr(snap, "ansi", None)
    if not ansi:
        return [[Cell(ch) for ch in ln] for ln in snap.lines]
    vt = VtState(snap.cols, snap.rows, lambda _reply: None, history_lines=0)
    vt.feed(ansi.encode())
    screen = vt.screen
    return [[screen.buffer[y][x] for x in range(screen.columns)] for y in range(screen.lines)]


def _typed_text(rows: list[list[Any]]) -> str:
    out: list[str] = []
    for n, row in enumerate(rows):
        if n == 0:
            prefix = _PROMPT_PREFIX.match("".join(c.data or "" for c in row))
            # one character per cell up to the prompt: the glyph and the spaces are 1 wide
            row = row[prefix.end() if prefix else 0 :]
        shown = [c for c in row if c.data.strip()]
        typed = [c for c in shown if not c.dim]
        if len(rows) == 1 and len(typed) == 1 and typed[0].reverse and shown[0] is typed[0]:
            if len(shown) > 1:
                return ""  # the caret painted over the first glyph of a dim suggestion
        out.append("".join(c.data if not c.dim else " " for c in row).strip())
    return "\n".join(ln for ln in out if ln)


def same_text(draft: str, line: str) -> bool:
    """The composer wraps and pads a long line: compare without spaces."""
    return "".join(draft.split()) == "".join(line.split())
