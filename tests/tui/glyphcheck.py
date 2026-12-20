"""Check what a Textual app really draws against the glyph rules (tui/glyphs.py). Reusable by the
Bots UI lanes and the main agent:

    from tests.tui.glyphcheck import drawn_lines, stray_chars, assert_glyph_safe, glyph_mode

    async with app.run_test(size=(160, 45)) as pilot:
        ...
        assert_glyph_safe(app, widget=app.query_one(Sidebar))  # unicode mode: symbols and borders
    with glyph_mode("ascii"):                         # ASCII mode: restored afterwards
        async with app.run_test() as pilot:
            assert_glyph_safe(app, ascii_mode=True)   # nothing non-ASCII but data text

What is allowed on screen:
- ASCII;
- glyphs.ALLOWED_SYMBOLS and the section icons glyphs.ICONS (unicode mode only; ASCII mode maps
  them to ASCII);
- the box-drawing characters Textual's border table produces (unicode mode only) and the block
  characters of its scrollbars and bars;
- text that comes from data: CJK and other wide characters (East Asian Width W/F, but not emoji,
  which are symbols), and any character listed in `data=` (the strings a test fed in, e.g. a
  name with an accent or an emoji in a message).
Everything else (emoji, bullets, arrows, ellipsis ...) is a stray character.
"""

from __future__ import annotations

import contextlib
import unicodedata
from collections.abc import Iterable, Iterator
from typing import Any

from pepo.tui import glyphs


def drawn_lines(app: Any, widget: Any = None) -> list[str]:
    """The text of the current screen, one string per row (what the compositor draws). With
    `widget`, only the rectangle that widget occupies (so a test can leave out an embedded
    terminal, whose content is data)."""
    strips = app.screen._compositor.render_strips()
    if widget is None:
        return [strip.text for strip in strips]
    reg = widget.region
    # crop by cells, not by string index: a wide (CJK) character left of the widget is one
    # character but two cells
    return [strip.crop(reg.x, reg.right).text for strip in strips[reg.y : reg.bottom]]


def border_chars() -> frozenset[str]:
    """Every character Textual's border types can draw right now (the table apply_ascii_borders
    rewrites), plus the scrollbar and bar blocks."""
    from textual import _border
    from textual.scrollbar import ScrollBarRender

    out: set[str] = set()
    for chars in _border.BORDER_CHARS.values():
        for row in chars:
            out.update(row)
    out.update("".join(ScrollBarRender.VERTICAL_BARS) + "".join(ScrollBarRender.HORIZONTAL_BARS))
    if not glyphs.is_ascii():
        out.update("▁▂▃▄▅▆▇█▉▊▋▌▍▎▏▐░▒▓▔▕")  # blocks of Textual's own bars and scrollbars
    return frozenset(out) - {" "}


def _is_data(ch: str, data: frozenset[str]) -> bool:
    """Named data, or wide text (CJK letters and punctuation). Emoji are East Asian Width W too,
    but they are symbols (category So): a widget must not draw them, so only `data=` allows one."""
    if ch in data:
        return True
    return unicodedata.east_asian_width(ch) in ("W", "F") and unicodedata.category(ch) != "So"


def stray_chars(
    lines: Iterable[str],
    *,
    ascii_mode: bool = False,
    data: Iterable[str] = (),
    allow: str = "",
) -> list[tuple[str, int, int]]:
    """(character, row, column) for every drawn character the rules do not allow."""
    data_chars = frozenset("".join(data)) | frozenset(allow)
    borders = frozenset() if ascii_mode else border_chars()
    symbols = frozenset() if ascii_mode else glyphs.ALLOWED_SYMBOLS | set(glyphs.ICONS)
    out: list[tuple[str, int, int]] = []
    for r, line in enumerate(lines):
        for c, ch in enumerate(line):
            if ord(ch) < 128 or ch in symbols or ch in borders or _is_data(ch, data_chars):
                if ch in glyphs.BANNED and ch not in data_chars:
                    out.append((ch, r, c))
                continue
            out.append((ch, r, c))
    return out


def assert_glyph_safe(
    app: Any,
    *,
    widget: Any = None,
    ascii_mode: bool = False,
    data: Iterable[str] = (),
    allow: str = "",
) -> None:
    lines = drawn_lines(app, widget)
    bad = stray_chars(lines, ascii_mode=ascii_mode, data=data, allow=allow)
    if bad:
        shown = ", ".join(f"{ch!r} U+{ord(ch):04X} at {r}:{c}" for ch, r, c in bad[:12])
        rows = sorted({r for _, r, _ in bad})[:3]
        ctx = "\n".join(f"  {r:>3}| {lines[r]}" for r in rows)
        raise AssertionError(f"{len(bad)} stray characters: {shown}\n{ctx}")


@contextlib.contextmanager
def glyph_mode(mode: str) -> Iterator[None]:
    """Set the glyph mode (and, for ASCII, Textual's border table) and put both back."""
    from textual import _border
    from textual.scrollbar import ScrollBarRender

    saved = (
        glyphs.mode(),
        glyphs.reason(),
        dict(_border.BORDER_CHARS),
        list(ScrollBarRender.VERTICAL_BARS),
        list(ScrollBarRender.HORIZONTAL_BARS),
    )
    try:
        glyphs.set_mode(mode, reason="test")  # type: ignore[arg-type]
        if mode == "ascii":
            glyphs.apply_ascii_borders()
        # get_box is an lru_cache over BORDER_CHARS: boxes drawn in the other mode must not be
        # reused (the app does this once before the first frame, so only tests need it)
        _border.get_box.cache_clear()
        yield
    finally:
        glyphs.set_mode(saved[0], reason=saved[1])
        _border.BORDER_CHARS.clear()
        _border.BORDER_CHARS.update(saved[2])
        ScrollBarRender.VERTICAL_BARS = saved[3]
        ScrollBarRender.HORIZONTAL_BARS = saved[4]
        _border.get_box.cache_clear()
