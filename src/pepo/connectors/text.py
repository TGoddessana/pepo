"""Text helpers every connector kind uses."""

from __future__ import annotations


def split_text(text: str, limit: int) -> list[str]:
    """Pieces of at most `limit` characters, cut at a paragraph break, else a line break, else a
    space, else hard. Posts longer than contracts.connectors.POST_MAX_CHARS[kind] go out as
    several messages in order. Empty text gives one empty piece (the caller decides)."""
    if limit <= 0:
        raise ValueError("limit must be positive")
    rest = text
    out: list[str] = []
    while len(rest) > limit:
        window = rest[:limit]
        cut = -1
        for sep in ("\n\n", "\n", " "):
            i = window.rfind(sep)
            if i > limit // 4:  # do not make a tiny piece just to cut at a separator
                cut = i
                break
        if cut <= 0:
            out.append(window)
            rest = rest[limit:]
        else:
            out.append(rest[:cut].rstrip())
            rest = rest[cut:].lstrip("\n ")
    out.append(rest)
    return [p for p in out if p] or [""]
