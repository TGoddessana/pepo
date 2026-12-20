"""The characters pepo's screens may draw, and the ASCII stand-ins (v2.6 Bots UI, shared skeleton).

Rule (canvas note "glyphs", approved 2026-12-12):
1. Faces use ASCII only: "^ ^", "o o", "- -", "(o_o)".
2. Boxes are never drawn with characters in strings: Textual widget borders draw them.
3. No new symbols. Only the ones pepo already used: ● ○ ✓ ✗ ▸ › and the middle dot ·.
4. No emoji (but the one section icon below, rule 6) and none of • ‿ ↗ ◦ … ← → ↑ ↓ (often missing from fonts, or drawn two cells wide).
5. ● ○ · and the box lines are "ambiguous width" in Unicode (East Asian Width A). A terminal set
   to draw those two cells wide (iTerm2 "ambiguous characters are double-width", some CJK
   setups) shifts every line Textual draws. pepo measures at start (tui/driver.py) and switches
   to ASCII mode: every symbol below maps to one ASCII character and borders become +--+.
6. The sidebar's section titles start with an icon (the user's choice, 2026-12-13): the face
   "+_+" for BOTS, a folder emoji for PROJECTS. The emoji is one code point and always two cells
   wide (East Asian Width W), and two ASCII characters in ASCII mode. Draw icons with `icon()`.
   No other emoji.

How to draw a symbol: `g(DOT)` (or `sym(text)` for a whole string), never the literal in a
widget. i18n strings may hold the allowed symbols; `sym()` maps them too. Borders: CSS as usual;
ASCII mode swaps Textual's border table for its "ascii" set (apply_ascii_borders), so widgets
need no second stylesheet. Anything a site still draws as a literal symbol (and Textual's own
arrows and bars) is swapped at the end by AsciiFilter (install_ascii_filter, SCREEN_MAP), one
character for one character, so ASCII mode never leaves a stray wide-able symbol on screen.

tests/tui/test_glyphs_allowlist.py checks the Bots screens' i18n strings and what their widgets
draw against ALLOWED.
"""

from __future__ import annotations

from typing import Literal

GlyphMode = Literal["unicode", "ascii"]

DOT = "●"  # status: on, working, needs you
RING = "○"  # status: off, resting
CHECK = "✓"  # done step
CROSS = "✗"  # failed / denied step
POINT = "▸"  # current step, expand
NEXT = "›"  # breadcrumb, step bar
SEP = "·"  # separator between short facts

ALLOWED_SYMBOLS = frozenset(DOT + RING + CHECK + CROSS + POINT + NEXT + SEP)

# Never drawn on the Bots screens (canvas rule 4), even where the font has them.
BANNED = frozenset("•‿↗◦…←→↑↓")

ASCII_MAP: dict[str, str] = {
    DOT: "*",
    RING: "o",
    CHECK: "v",
    CROSS: "x",
    POINT: ">",
    NEXT: ">",
    SEP: "-",
}

# Unicode East Asian Width "A": these change width with the terminal's ambiguous-width setting.
AMBIGUOUS = frozenset(DOT + RING + SEP + "─│╭╮╰╯")

# Section icons (rule 6). ICONS: the emoji, and the two cells ASCII mode draws instead.
ICON_BOTS = "+_+"
ICON_PROJECTS = "📁"
ICONS: dict[str, str] = {ICON_PROJECTS: "[]"}

_mode: GlyphMode = "unicode"
_reason: str = "default"
_TRANS = str.maketrans(ASCII_MAP)


def mode() -> GlyphMode:
    return _mode


def reason() -> str:
    """Why the mode is what it is: "default", "setting", "env", "measured: ● is 2 cells" ..."""
    return _reason


def set_mode(m: GlyphMode, reason: str = "setting") -> None:
    """Set once at start, before the first frame (tui/driver.py, lane S). Tests reset it."""
    global _mode, _reason
    if m not in ("unicode", "ascii"):
        raise ValueError(f"unknown glyph mode {m!r}")
    _mode = m
    _reason = reason


def is_ascii() -> bool:
    return _mode == "ascii"


def g(symbol: str) -> str:
    """One symbol in the current mode."""
    return ASCII_MAP.get(symbol, symbol) if _mode == "ascii" else symbol


def icon(name: str) -> str:
    """A section icon in the current mode."""
    return ICONS.get(name, name) if _mode == "ascii" else name


def sym(text: str) -> str:
    """A whole string in the current mode (maps every allowed symbol)."""
    return text.translate(_TRANS) if _mode == "ascii" else text


# Typography in data pepo ships (orca's template texts use curly quotes): folded to ASCII before
# drawing. ’ “ ” are ambiguous width too.
_PLAIN = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2013": "-",
        "\u2014": "-",
        "\u2026": "...",
        "\u2022": "*",
        "\u00a0": " ",
    }
)


def plain(text: str) -> str:
    """Fold typographic quotes, dashes, the ellipsis and bullets to ASCII (for pepo's own data
    such as the template catalog). Not for what people or agents wrote: that is shown as is."""
    return text.translate(_PLAIN)


def clip(text: str, width: int) -> str:
    """Cut `text` to `width` cells with "..." (ASCII). Rich's overflow="ellipsis" and Textual's
    text-overflow draw "…", which the Bots screens do not use (rule 4): call this instead, or use
    overflow="crop". Measures with Rich's cell widths, so wide (CJK) text is cut right."""
    from rich.cells import cell_len, set_cell_size

    if width <= 0:
        return ""
    if cell_len(text) <= width:
        return text
    if width <= 3:
        return "." * width
    return set_cell_size(text, width - 3).rstrip() + "..."


def border(kind: str = "round") -> str:
    """The border type to use from Python (e.g. `widget.styles.border = (border(), color)`)."""
    return "ascii" if _mode == "ascii" else kind


def bad_chars(text: str) -> list[str]:
    """Characters in `text` the Bots screens must not draw: non-ASCII that is not an allowed
    symbol, and anything banned. Box-drawing from Textual borders is checked separately (the
    widget's border, not its strings)."""
    out: list[str] = []
    for ch in text:
        if ch in BANNED or (ord(ch) > 127 and ch not in ALLOWED_SYMBOLS):
            if ch not in out:
                out.append(ch)
    return out


_saved_borders: dict[str, object] = {}


def restore_borders() -> None:
    """Undo apply_ascii_borders (v2.9: Settings > Appearance > Glyphs changes the mode while the
    app runs). Does nothing when ASCII borders were never applied."""
    if not _saved_borders:
        return
    from textual import _border
    from textual.scrollbar import ScrollBarRender

    _border.BORDER_CHARS.update(_saved_borders["chars"])  # type: ignore[arg-type]
    ScrollBarRender.VERTICAL_BARS = list(_saved_borders["vbars"])  # type: ignore[arg-type]
    ScrollBarRender.HORIZONTAL_BARS = list(_saved_borders["hbars"])  # type: ignore[arg-type]
    _saved_borders.clear()
    _clear_border_caches()


def _clear_border_caches() -> None:
    from textual import _border

    for fn in vars(_border).values():
        clear = getattr(fn, "cache_clear", None)
        if clear is not None:
            clear()


def apply_ascii_borders() -> None:
    """ASCII mode: every Textual border type draws +--+ and scrollbars draw no partial blocks.
    Textual 8.2.8 internals (textual._border.BORDER_CHARS, ScrollBarRender bars); pinned version,
    checked by tests. Call at start; restore_borders() undoes it (a live mode change)."""
    from textual import _border
    from textual.scrollbar import ScrollBarRender

    if not _saved_borders:
        _saved_borders["chars"] = dict(_border.BORDER_CHARS)
        _saved_borders["vbars"] = list(ScrollBarRender.VERTICAL_BARS)
        _saved_borders["hbars"] = list(ScrollBarRender.HORIZONTAL_BARS)
    _clear_border_caches()
    ascii_chars = _border.BORDER_CHARS["ascii"]
    for name in list(_border.BORDER_CHARS):
        if name not in ("", "none", "hidden", "blank"):
            _border.BORDER_CHARS[name] = ascii_chars
    ScrollBarRender.VERTICAL_BARS = [" "] * len(ScrollBarRender.VERTICAL_BARS)
    ScrollBarRender.HORIZONTAL_BARS = [" "] * len(ScrollBarRender.HORIZONTAL_BARS)


# What ASCII mode draws in place of every 1-cell non-ASCII character pepo or Textual may put on
# screen. One character for one character, so no line changes width. Applied to the final lines
# of every widget by AsciiFilter, so a literal symbol in any widget, i18n string or Textual's own
# widgets (Select's arrow, Input's bars, Rich's ellipsis) is covered without touching each site.
SCREEN_MAP: dict[str, str] = {
    **ASCII_MAP,
    "‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", "…": ".", "•": "*",
    " ": " ", "⠀": " ",  # no-break space, blank braille (item_pane indent)
    "─": "-", "━": "-", "═": "-", "│": "|", "┃": "|", "║": "|",
    "╭": "+", "╮": "+", "╰": "+", "╯": "+", "┌": "+", "┐": "+", "└": "+", "┘": "+",
    "├": "+", "┤": "+", "┬": "+", "┴": "+", "┼": "+",
    "▌": "|", "▐": "|", "▍": "|", "▎": "|", "▏": "|", "▊": "|", "▋": "|", "▉": "|", "█": "#",
    "▔": "-", "▁": "_", "▀": "-", "▄": "_", "▂": "_", "▃": "_", "▅": "_", "▆": "_", "▇": "_",
    "░": " ", "▒": ":", "▓": "#",
    "▼": "v", "▾": "v", "▲": "^", "▴": "^", "▶": ">", "◀": "<", "▹": ">",
    "↑": "^", "↓": "v", "←": "<", "→": ">", "↳": ">", "↗": ">", "‹": "<",
    "◇": "*", "◆": "*", "◌": "o", "◦": "o", "∴": ":", "‿": "_", "✔": "v", "✘": "x",
}  # fmt: skip
_SCREEN = str.maketrans(SCREEN_MAP)


def to_ascii_cells(text: str) -> str:
    """`text` with every known symbol swapped for one ASCII character (same cell width)."""
    return text.translate(_SCREEN)


def install_ascii_filter(app: object) -> None:
    """Add AsciiFilter to a Textual app. It does nothing in unicode mode, and it reads the mode
    on every frame, so the start-up probe (tui/driver.py) may decide after the app is built."""
    from textual.filter import LineFilter

    class AsciiFilter(LineFilter):
        @property  # type: ignore[override]
        def enabled(self) -> bool:
            return is_ascii()

        @enabled.setter
        def enabled(self, value: bool) -> None:  # LineFilter.__init__ sets it; the mode decides
            pass

        def apply(self, segments, background):  # type: ignore[no-untyped-def]
            from rich.segment import Segment

            out = []
            for seg in segments:
                text = seg.text
                if text.isascii() or seg.control:
                    out.append(seg)
                else:
                    out.append(Segment(text.translate(_SCREEN), seg.style, seg.control))
            return out

    app._filters.append(AsciiFilter())  # type: ignore[attr-defined]  # Textual 8.2.8: App._filters
