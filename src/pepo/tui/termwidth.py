"""Width probe: does this terminal draw "ambiguous width" characters one cell or two?

pepo draws ● ○ · and box lines. Unicode calls them East Asian Width "A": a terminal set to draw
them double wide (iTerm2 "Ambiguous characters are double-width", some CJK setups) shifts every
line Textual lays out. So before the first frame pepo asks the terminal itself:

1. go to the alternate screen (nothing is left on the user's scrollback), home the cursor;
2. print "●", ask the cursor position (DSR, ESC[6n; the answer is ESC[row;colR);
3. the same with "─";
4. 2 cells for either one: switch to ASCII mode (tui/glyphs.py); otherwise keep unicode.

The tty is in raw mode for about 300 ms in total; the answer bytes are read here and the input
queue is flushed, so Textual never reads them. No answer (not a tty, a terminal without DSR, a
dumb pipe) keeps unicode: the probe must never make a working setup worse.

Setting: settings.json "glyphs": "auto" (default) | "unicode" | "ascii"; env PEPO_GLYPHS wins.
A forced value skips the probe.

Inside tmux the answer comes from tmux's own width table, not the outer terminal's. Measured on
tmux 3.7c (`tmux -L pepo-test-s`): the server option `codepoint-widths` exists (tmux 3.6+,
`set -s codepoint-widths "U+25CF=2"`) and tmux then answers the cursor query with the width it
holds, so the probe sees what tmux will lay out with, which is right for tmux's own redraw. But
tmux does not ask the outer terminal how wide the glyph really is: when the terminal draws ● two
cells and tmux counts one, the probe says 1 and the screen is still shifted. Default tmux
tables count these characters as one cell. In that case force it: PEPO_GLYPHS=ascii or
"glyphs": "ascii" in settings.json. `pepo doctor` says so.
"""

from __future__ import annotations

import contextlib
import os
import re
import select
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal, Protocol

from pepo.settings import load_settings
from pepo.tui import glyphs

Setting = Literal["auto", "unicode", "ascii"]
SETTINGS: tuple[str, ...] = ("auto", "unicode", "ascii")
ENV_VAR = "PEPO_GLYPHS"
TOTAL_TIMEOUT = 0.3  # seconds for both questions together

_DOT = glyphs.DOT
_LINE = "─"  # a Textual border character (not drawn by pepo strings, so a literal is fine here)

_CPR = re.compile(rb"\x1b\[(\d+);(\d+)R")


def parse_cpr(data: bytes) -> tuple[int, int] | None:
    """(row, col) from the last cursor position report in `data`, or None (garbage, partial)."""
    found = _CPR.findall(data)
    if not found:
        return None
    row, col = found[-1]
    r, c = int(row), int(col)
    return (r, c) if r >= 1 and c >= 1 else None


class Terminal(Protocol):
    """The tty seam. Tests give a fake that answers (or not) per question."""

    def ask(self, out: str, timeout: float) -> bytes:
        """Write `out` (it ends with the cursor query), return the bytes the terminal answered
        within `timeout` seconds (b"" for none)."""
        ...

    def finish(self) -> None:
        """Leave the alternate screen and flush input."""
        ...


@dataclass(frozen=True)
class Measured:
    """What the terminal said. widths are cells the glyph took (None: no usable answer)."""

    dot: int | None
    line: int | None

    @property
    def answered(self) -> bool:
        return self.dot is not None and self.line is not None

    @property
    def wide(self) -> bool:
        return any(w is not None and w >= 2 for w in (self.dot, self.line))


def measure(term: Terminal, timeout: float = TOTAL_TIMEOUT) -> Measured:
    """Ask twice. The cursor starts at column 1 (we home it), so the column after the glyph minus
    one is its width."""
    deadline = time.monotonic() + timeout
    widths: list[int | None] = []
    try:
        for ch in (_DOT, _LINE):
            left = max(deadline - time.monotonic(), 0.0)
            ans = term.ask(f"\x1b[H{ch}\x1b[6n", left)
            pos = parse_cpr(ans)
            widths.append(None if pos is None else pos[1] - 1)
    finally:
        term.finish()
    return Measured(widths[0], widths[1] if len(widths) > 1 else None)


@dataclass(frozen=True)
class Decision:
    mode: glyphs.GlyphMode
    reason: str


def read_setting(paths=None, environ: Mapping[str, str] | None = None) -> Setting:
    """env PEPO_GLYPHS, else settings.json "glyphs", else "auto". Unknown values mean auto."""
    env = os.environ if environ is None else environ
    v = env.get(ENV_VAR, "").strip().lower()
    if v in SETTINGS:
        return v  # type: ignore[return-value]
    if paths is None:
        from pepo.contracts.paths import PepoPaths

        paths = PepoPaths.from_env()
    s = load_settings(paths).get("glyphs")
    if isinstance(s, str) and s.strip().lower() in SETTINGS:
        return s.strip().lower()  # type: ignore[return-value]
    return "auto"


def setting_source(paths=None, environ: Mapping[str, str] | None = None) -> str:
    """ "env" or "setting" for a forced value ("default" for auto)."""
    env = os.environ if environ is None else environ
    if env.get(ENV_VAR, "").strip().lower() in SETTINGS:
        return "env"
    return "setting" if read_setting(paths, environ) != "auto" else "default"


def decide(setting: Setting, measured: Measured | None, source: str = "setting") -> Decision:
    """The mode and its reason. A forced setting ignores `measured`."""
    if setting in ("unicode", "ascii"):
        return Decision(setting, source)  # type: ignore[arg-type]
    if measured is None or (not measured.answered and not measured.wide):
        return Decision("unicode", "no answer")
    if measured.dot is not None and measured.dot >= 2:
        return Decision("ascii", f"measured: {_DOT} is {measured.dot} cells")
    if measured.line is not None and measured.line >= 2:
        return Decision("ascii", f"measured: {_LINE} is {measured.line} cells")
    return Decision("unicode", f"measured: {_DOT} and {_LINE} are 1 cell")


class TtyTerminal:
    """The real tty on stdin/stdout, in raw mode while asking."""

    def __init__(self, fd_in: int | None = None, fd_out: int | None = None) -> None:
        import termios
        import tty

        self.fd_in = sys.stdin.fileno() if fd_in is None else fd_in
        self.fd_out = sys.stdout.fileno() if fd_out is None else fd_out
        self._termios = termios
        self._saved = termios.tcgetattr(self.fd_in)
        tty.setraw(self.fd_in)
        try:
            os.write(self.fd_out, b"\x1b[?1049h")  # alternate screen: nothing stays behind
        except BaseException:
            # nobody will call finish(): put the line mode back before giving up
            with contextlib.suppress(Exception):
                termios.tcsetattr(self.fd_in, termios.TCSANOW, self._saved)
            raise

    def ask(self, out: str, timeout: float) -> bytes:
        os.write(self.fd_out, out.encode())
        buf = b""
        end = time.monotonic() + timeout
        while not _CPR.search(buf):
            left = end - time.monotonic()
            if left <= 0:
                break
            r, _, _ = select.select([self.fd_in], [], [], left)
            if not r:
                break
            chunk = os.read(self.fd_in, 64)
            if not chunk:
                break
            buf += chunk
        return buf

    def finish(self) -> None:
        t = self._termios
        with contextlib.suppress(OSError):
            os.write(self.fd_out, b"\x1b[2J\x1b[H\x1b[?1049l")
        # a late answer must not reach Textual: wait a beat, read what is there, flush
        with contextlib.suppress(OSError, ValueError):
            while select.select([self.fd_in], [], [], 0.02)[0]:
                if not os.read(self.fd_in, 64):
                    break
        with contextlib.suppress(Exception):
            t.tcflush(self.fd_in, t.TCIFLUSH)
        with contextlib.suppress(Exception):
            t.tcsetattr(self.fd_in, t.TCSANOW, self._saved)


def open_tty() -> Terminal | None:
    """The real terminal, or None when stdin/stdout are not both a tty."""
    try:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return None
        return TtyTerminal()
    except Exception:
        return None


_last: dict[str, Measured] = {}


def last_measured() -> Measured | None:
    """What the start-up probe measured (None when it did not run: a forced value, no tty)."""
    return _last.get("measured")


def probe(
    setting: Setting,
    open_terminal: Callable[[], Terminal | None] = open_tty,
    source: str = "setting",
) -> Decision:
    """Decide the glyph mode. Only "auto" touches the tty."""
    if setting != "auto":
        return decide(setting, None, source)
    term = open_terminal()
    if term is None:
        return Decision("unicode", "no answer")
    try:
        m = measure(term)
    except Exception:
        return Decision("unicode", "no answer")
    _last["measured"] = m  # v2.9: the Appearance page can go back to "auto" without the tty
    return decide("auto", m)


def configure(
    paths=None,
    environ: Mapping[str, str] | None = None,
    open_terminal: Callable[[], Terminal | None] = open_tty,
) -> Decision:
    """Call once at start, before the first frame and outside Textual's input thread: probe (or
    take the forced setting), set glyphs' mode and, for ASCII, swap Textual's border table."""
    d = probe(read_setting(paths, environ), open_terminal, setting_source(paths, environ))
    glyphs.set_mode(d.mode, reason=d.reason)
    if d.mode == "ascii":
        glyphs.apply_ascii_borders()
    return d


def describe(d: Decision) -> str:
    """The doctor line."""
    r = d.reason
    if r.startswith("measured: ") and d.mode == "unicode":
        return f"Glyphs: unicode ({_DOT} and {_LINE} measured 1 cell)"
    if r.startswith("measured: "):
        return f"Glyphs: ascii ({r[len('measured: ') :]})"
    if r == "no answer":
        return f"Glyphs: {d.mode} (no answer from the terminal)"
    if r == "env":
        return f"Glyphs: {d.mode} (env {ENV_VAR})"
    return f"Glyphs: {d.mode} (setting)"


HINT = (
    'Force it with PEPO_GLYPHS=ascii (or unicode), or "glyphs": "ascii" in settings.json. '
    "Inside tmux the answer comes from tmux's width table, not your terminal's: if lines look "
    "shifted there, force ascii."
)
