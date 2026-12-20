"""Board status icons in a terminal (contracts v2.14, docs/09-p4.html "보드").

orca gives each status one of 16 icons (tmp/orca/src/shared/workspace/status/
workspace-statuses.ts:38-55, drawn in renderer/.../workspace-status-icon-options.ts). pepo keeps
orca's icon id in the setting and draws it as a short mark made only of the symbols pepo allows on
screen (pepo.tui.glyphs: ● ○ ✓ ✗ ▸ › · and ASCII), so every mark has an ASCII form. Icons that
look alike in orca share a mark here; the name next to the mark says which status it is.
"""

from __future__ import annotations

from pepo.tui import glyphs
from pepo.tui.i18n import t

# icon id -> the mark, in pepo's own symbols (glyphs.sym turns them to ASCII when needed)
MARKS: dict[str, str] = {
    "circle": glyphs.RING,
    "circle-dot": glyphs.DOT,
    "circle-progress": glyphs.POINT,
    "circle-dashed": glyphs.SEP,
    "circle-ellipsis": "..",
    "git-pull-request": glyphs.NEXT,
    "timer": "~",
    "flag": "!",
    "circle-alert": "!!",
    "circle-pause": "=",
    "circle-play": glyphs.POINT + glyphs.POINT,
    "circle-check": glyphs.CHECK,
    "ban": glyphs.CROSS,
    "conductor-done": glyphs.CHECK,
    "conductor-review": glyphs.NEXT,
    "conductor-progress": glyphs.DOT,
}
DEFAULT_ICON = "circle-dot"


def mark(icon: str | None) -> str:
    """The mark of an icon id, as this terminal can draw it."""
    return glyphs.sym(MARKS.get(icon or "", MARKS[DEFAULT_ICON]))


def name(icon: str) -> str:
    """orca's name for the icon in its picker ("Circle", "Dot", "Paused" ...)."""
    return t("p4.icon." + icon)


def choices(icons: list[str]) -> list[tuple[str, str]]:
    """(icon id, "mark  name") for the picker, in orca's order."""
    return [(i, f"{mark(i):<3} {name(i)}") for i in icons if i in MARKS]
