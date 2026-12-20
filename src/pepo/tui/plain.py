"""Text an agent wrote, as the TUI may draw it. Textual passes ESC and direction marks through to the
terminal, so a command could otherwise draw over the card that asks about it, or write the clipboard."""

from __future__ import annotations

import unicodedata
from typing import Any

_DROPPED = {"Cc", "Cs", "Co", "Zl", "Zp"}
_BIDI = frozenset("‎‏؜‪‫‬‭‮⁦⁧⁨⁩")


def plain_line(text: str | None) -> str:
    """Text from a worker's agent as one plain line: no control characters, no direction marks
    that could show it in another order than it reads, spaces collapsed."""
    out = "".join(
        " " if ch in "\n\r\t" else "" if ch in _BIDI or unicodedata.category(ch) in _DROPPED else ch
        for ch in text or ""
    )
    return " ".join(out.split())


def plain_text(value: Any) -> Any:
    """Agent text as it may be drawn: the same words and line breaks, without the characters that
    move the cursor, clear the screen, write the clipboard (ESC sequences need their ESC) or change
    the reading order. Goes through dicts and lists, so a whole event can be cleaned at once."""
    if isinstance(value, str):
        return "".join(
            ch
            for ch in value
            if ch in "\n\t" or (ch not in _BIDI and unicodedata.category(ch) not in _DROPPED)
        )
    if isinstance(value, dict):
        return {k: plain_text(v) for k, v in value.items()}
    if isinstance(value, list):
        return [plain_text(v) for v in value]
    return value


def plain_lines(text: str | None, limit: int) -> tuple[list[str], int]:
    """The first `limit` lines that hold something, each plain, and how many more there are."""
    lines = [s for s in (plain_line(x) for x in (text or "").splitlines()) if s]
    return lines[:limit], max(0, len(lines) - limit)
