"""A bot's face (v2.6 Bots UI, shared skeleton): ASCII eyes in a box Textual draws.

Canvas (Main / Chat / Hire boards): working "^ ^", needs you "o o" with a "!", resting "- -"
with "zz", and the inline form "(^_^)" for sidebar rows and lists. The box is the widget's own
border (glyphs rule 2), so ASCII mode turns it into +---+ with nothing else to change.

Colors. Each bot gets a hue from its name (stable across runs and machines). The state changes
brightness as well as color, so the states read apart without color too (docs/05 principle 6):
  working    the bot's hue, bold
  needs you  status-needs yellow, bold, "!" mark
  resting    the bot's hue dimmed toward the background, "zz" mark
  paused     status-idle grey, dim, "||" mark
"""

from __future__ import annotations

import zlib
from typing import Any, Literal

from rich.style import Style
from rich.text import Text
from textual.widgets import Static

from pepo.tui import glyphs
from pepo.tui.theme import DARK_TO_LIGHT, TOKENS

FaceState = Literal["working", "needs_you", "resting", "paused", "intro"]

# Hues kept apart from the status colors (green working, yellow needs, red failed, grey idle).
BOT_HUES = ("#39c5bb", "#d2a8ff", "#ffa657", "#79c0ff", "#f778ba", "#b4c94b")
# Each hue darkened for the light theme (same hue and saturation, 4.55:1 or more on every light
# background a face is drawn on); the light filter swaps them (theme.DARK_TO_LIGHT).
LIGHT_HUES = ("#206e68", "#830fff", "#9e4a00", "#0062b9", "#c00b69", "#5c681f")
DARK_TO_LIGHT.update(zip(BOT_HUES, LIGHT_HUES, strict=True))

EYES: dict[str, str] = {
    "working": "^ ^",
    "needs_you": "o o",
    "resting": "- -",
    "paused": "- -",
    "intro": "o o",
}
INLINE: dict[str, str] = {
    "working": "(^_^)",
    "needs_you": "(o_o)",
    "resting": "(-_-)",
    "paused": "(-_-)",
    "intro": "(o_o)",
}
MARK: dict[str, str] = {
    "working": "",
    "needs_you": "!",
    "resting": "zz",
    "paused": "||",
    "intro": "?",
}


def norm_state(state: str | None) -> FaceState:
    s = (state or "resting").replace("-", "_")
    if s in ("needs", "needs_you"):
        return "needs_you"
    if s in EYES:
        return s  # type: ignore[return-value]
    return "resting"


def bot_hue(name: str) -> str:
    return BOT_HUES[zlib.crc32(name.strip().lower().encode()) % len(BOT_HUES)]


def _mix(a: str, b: str, t: float) -> str:
    """a blended toward b by t (0..1), as #rrggbb."""
    ar, ag, ab = (int(a[i : i + 2], 16) for i in (1, 3, 5))
    br, bg, bb = (int(b[i : i + 2], 16) for i in (1, 3, 5))
    r, g, b_ = (round(x + (y - x) * t) for x, y in ((ar, br), (ag, bg), (ab, bb)))
    return f"#{r:02x}{g:02x}{b_:02x}"


def face_color(name: str, state: str | None) -> str:
    s = norm_state(state)
    if s == "needs_you":
        return TOKENS["status-needs"]
    if s in ("paused", "intro"):
        return TOKENS["status-idle"]
    hue = bot_hue(name)
    if s == "resting":
        return _mix(hue, TOKENS["pane-main"], 0.45)
    return hue


def face_style(name: str, state: str | None) -> Style:
    s = norm_state(state)
    return Style(color=face_color(name, s), bold=s in ("working", "needs_you"), dim=s == "paused")


def name_style(name: str, state: str | None = "working") -> Style:
    """The bot's name in lists ("Just now", chat headers): its hue, dimmed when resting."""
    return Style(color=face_color(name, "working" if norm_state(state) == "needs_you" else state))


def face_text(name: str, state: str | None) -> Text:
    """Inline face for one-line rows: "(^_^)" in the bot's style."""
    return Text(INLINE[norm_state(state)], style=face_style(name, state))


class BotFace(Static):
    """The boxed face. size "m": 9x3 (cards, chat header), "l": 13x5 (New bot intro)."""

    DEFAULT_CSS = """
    BotFace { width: 9; height: 3; content-align: center middle; border: round $status-idle;
              border-title-align: right; padding: 0; }
    BotFace.-large { width: 13; height: 5; }
    """

    def __init__(self, name: str, state: str | None = "resting", *, size: str = "m", **kw: Any):
        super().__init__("", **kw)
        self.bot_name = name
        self.state = norm_state(state)
        if size == "l":
            self.add_class("-large")
        self._apply()

    def set_state(self, state: str | None) -> None:
        s = norm_state(state)
        if s != self.state:
            self.state = s
            self._apply()

    def set_name(self, name: str) -> None:
        if name != self.bot_name:
            self.bot_name = name
            self._apply()

    def _apply(self) -> None:
        color = face_color(self.bot_name, self.state)
        self.styles.border = (glyphs.border("round"), color)
        mark = MARK[self.state]
        self.border_title = Text(mark, style=Style(color=color, bold=True)) if mark else None
        self.update(Text(EYES[self.state], style=face_style(self.bot_name, self.state)))
