"""Is this terminal light or dark? (docs/08 section 1, "테마": theme "System").

A terminal app cannot read the OS setting, so pepo asks the terminal for its background color with
OSC 11 (`ESC ] 11 ; ? ESC \\`; the answer is `ESC ] 11 ; rgb:RRRR/GGGG/BBBB ST`) and takes the
brighter half as light. The question is followed by a cursor position request (DSR), which every
terminal answers: when only that comes back the terminal does not know OSC 11, and we stop at once
instead of waiting for the timeout. No answer in 200 ms, stdin or stdout not a tty, or a tty that
answers nothing (tmux that does not forward the question to the outer terminal) -> dark.

Asked once before the first frame (tui/driver.py, next to the glyph width probe) and again when
the page switches to "System" (the app suspends for the moment, shell.py). Tests replace
`ask_background` or `open_tty_raw`.
"""

from __future__ import annotations

import contextlib
import os
import re
import select
import sys
import time
from collections.abc import Callable
from typing import Literal

TIMEOUT_S = 0.2
Rgb = tuple[float, float, float]  # each 0..1

_OSC11 = re.compile(rb"\x1b\]11;([^\x07\x1b]*)(?:\x07|\x1b\\)")
_CPR = re.compile(rb"\x1b\[(\d+);(\d+)R")
QUERY = "\x1b]11;?\x1b\\\x1b[6n"


def parse_color(spec: str) -> Rgb | None:
    """`rgb:RRRR/GGGG/BBBB` (1 to 4 hex digits a channel) or `#rrggbb`."""
    spec = spec.strip()
    if spec.startswith("rgb:"):
        parts = spec[4:].split("/")
        if len(parts) != 3:
            return None
        out = []
        for p in parts:
            if not p or len(p) > 4 or not re.fullmatch(r"[0-9a-fA-F]+", p):
                return None
            out.append(int(p, 16) / (16 ** len(p) - 1))
        return out[0], out[1], out[2]
    m = re.fullmatch(r"#([0-9a-fA-F]{2})([0-9a-fA-F]{2})([0-9a-fA-F]{2})", spec)
    if m:
        return tuple(int(x, 16) / 255 for x in m.groups())  # type: ignore[return-value]
    return None


def parse_reply(data: bytes) -> Rgb | None:
    """The color in an OSC 11 answer, or None (no answer, garbage)."""
    m = _OSC11.search(data)
    if m is None:
        return None
    return parse_color(m.group(1).decode("ascii", "replace"))


def luminance(rgb: Rgb) -> float:
    """WCAG relative luminance, 0 (black) .. 1 (white)."""

    def lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (lin(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def is_light(rgb: Rgb) -> bool:
    # between the darkest light background (~0.3, a grey) and the lightest dark one (~0.1)
    return luminance(rgb) > 0.18


def ask_tty(
    timeout: float = TIMEOUT_S, fd_in: int | None = None, fd_out: int | None = None
) -> Rgb | None:
    """Ask the real terminal. None when there is no answer. Raw mode for at most `timeout`."""
    import termios
    import tty

    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None  # a test run never writes to the developer's terminal
    fd_in = sys.stdin.fileno() if fd_in is None else fd_in
    fd_out = sys.stdout.fileno() if fd_out is None else fd_out
    if not (os.isatty(fd_in) and os.isatty(fd_out)):
        return None
    saved = termios.tcgetattr(fd_in)
    buf = b""
    try:
        tty.setraw(fd_in)
        os.write(fd_out, QUERY.encode())
        end = time.monotonic() + timeout
        while not _CPR.search(buf):  # the cursor answer always comes last
            left = end - time.monotonic()
            if left <= 0:
                break
            ready, _, _ = select.select([fd_in], [], [], left)
            if not ready:
                break
            chunk = os.read(fd_in, 256)
            if not chunk:
                break
            buf += chunk
        # a late answer must not reach the app's own input
        with contextlib.suppress(OSError, ValueError):
            while select.select([fd_in], [], [], 0.02)[0]:
                if not os.read(fd_in, 256):
                    break
    finally:
        with contextlib.suppress(Exception):
            termios.tcflush(fd_in, termios.TCIFLUSH)
        with contextlib.suppress(Exception):
            termios.tcsetattr(fd_in, termios.TCSANOW, saved)
    return parse_reply(buf)


# What the app asks. A test sets it to a function returning a color (or None).
ask_background: Callable[[], Rgb | None] = ask_tty

_start: dict[str, Rgb | None] = {}  # "rgb": the answer got at start (key absent: never asked)


def probe_at_start() -> Rgb | None:
    """Ask once, before the first frame, and keep the answer (driver.py)."""
    if "rgb" not in _start:
        try:
            _start["rgb"] = ask_background()
        except Exception:  # never keep the app from starting
            _start["rgb"] = None
    return _start["rgb"]


def started() -> bool:
    return "rgb" in _start


def last_answer() -> Rgb | None:
    return _start.get("rgb")


def remember(rgb: Rgb | None) -> None:
    _start["rgb"] = rgb


def reset_for_tests() -> None:
    _start.clear()


def choose(rgb: Rgb | None) -> Literal["dark", "light"]:
    """The theme for what the terminal answered; dark for no answer."""
    return "light" if rgb is not None and is_light(rgb) else "dark"
