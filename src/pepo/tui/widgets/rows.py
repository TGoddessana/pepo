"""Row helpers for docs/05 principle 5: title on the left, dim meta right-aligned."""

from __future__ import annotations

from rich.text import Text


def two_sided(left: Text | str, right: Text | str, width: int, right_style: str = "") -> Text:
    """One line: `left` truncated to leave room for `right`, `right` flush right."""
    left = Text(left) if isinstance(left, str) else left.copy()
    right = Text(right, style=right_style) if isinstance(right, str) else right
    if width <= 0:
        return left
    rw = right.cell_len
    if rw and rw + 2 > width // 2:
        right = Text("")  # too narrow for meta: drop it (docs/05 narrow sidebar)
        rw = 0
    room = max(1, width - rw - (1 if rw else 0))
    if left.cell_len > room:
        # "..." not Rich's "…": v2.6 glyph rule 4 (pepo.tui.glyphs)
        if room > 3:
            left.truncate(room - 3, overflow="crop")
            left.rstrip()
            left.append("...")
        left.truncate(room, overflow="crop")
    left.truncate(room, pad=True)
    if rw:
        left.append(" ")
        left.append_text(right)
    return left
