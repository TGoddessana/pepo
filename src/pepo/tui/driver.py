"""Terminal driver for the pepo app: Textual's LinuxDriver plus what a tmux pane needs.

Facts (measured on tmux 3.7c, see tests/tmuxkeys and the lane K report):
- tmux ignores the kitty keyboard protocol that Textual pushes (`CSI > 25 u`): the pane stays in
  `pane_key_mode` VT10x and Shift+Enter arrives as a bare CR, same as Enter.
- tmux only sends extended keys to a pane that asked with modifyOtherKeys (`CSI > 4 ; N m`) and
  only when `extended-keys` is `on` or `always` (`off`: the request is dropped).
- With mode 1, Shift+Enter, Ctrl+Enter, Ctrl+Tab, Ctrl+Backspace and Shift+Space become
  `CSI 13;2u` (format csi-u) or `CSI 27;2;13~` (format xterm, tmux's default). Every other key
  keeps its legacy bytes, so mode 1 is the smallest change that gives Shift+Enter.
- `CSI > 4 m` puts the pane back to VT10x (or to mode 1 under `extended-keys always`).
- Measured later in a real Ghostty window (2026-12-11): while the attached client lacks the
  `extkeys` terminal feature, tmux keeps the pane in VT10x despite the request, so Shift+Enter
  never reaches pepo. pepo's documented newline key is Ctrl+J (LF), as in Claude Code and Codex;
  the request below still helps users whose tmux has extkeys for their terminal.

So inside tmux the driver asks for mode 1 on start and on resume from `App.suspend()`, resets it on
stop and suspend, and turns SIGTERM into a clean exit so the reset is written. The parser decodes
both extended formats; Textual 8.2.8 alone reads `CSI 27;2;13~` as "shift+\\r", drops Alt and
Shift from `CSI 27;3;97~`, and gives "shift+space" with no character for `CSI 32;2u`.

Before the first frame the driver also measures glyph widths (tui/termwidth.py).

Outside tmux nothing changes except the parser fixes (they only touch sequences that a kitty
terminal does not send in the forms we rewrite).
"""

from __future__ import annotations

import asyncio
import os
import re
import selectors
import signal
from codecs import getincrementaldecoder
from collections.abc import Iterable, Mapping

from textual import constants, events
from textual._loop import loop_last
from textual._parser import ParseError
from textual._time import get_time
from textual._xterm_parser import XTermParser
from textual.drivers.linux_driver import LinuxDriver

# modifyOtherKeys mode 1: only keys without a legacy encoding change (xterm ctlseqs, tmux input.c)
MOK_REQUEST = "\x1b[>4;1m"
MOK_RESET = "\x1b[>4m"
# Inside tmux a key reaches us in one write (tmux parsed it already and waited escape-time for a
# lone ESC), so Textual's 100 ms wait after ESC only adds lag. Measured: lone ESC through tmux
# takes escape-time + ~50 ms before the pane sees it.
TMUX_ESCAPE_DELAY_S = 0.03

_XTERM_MOK = re.compile(r"\x1b\[27;(\d+);(\d+)~")
_CSI_U = re.compile(r"\x1b\[(\d+);(\d+)u")


def inside_tmux(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return bool(env.get("TMUX"))


def normalize_extended(sequence: str) -> str | None:
    """Rewrite one modifyOtherKeys sequence into what Textual's parser reads right.

    Returns a plain character (shift-only or unmodified printable key), a `CSI cp;mod u`
    sequence, or None when the sequence is not a 2-field extended key.
    """
    m = _XTERM_MOK.fullmatch(sequence)
    if m is not None:
        mod, cp = int(m.group(1)), int(m.group(2))
    else:
        m = _CSI_U.fullmatch(sequence)
        if m is None:
            return None
        cp, mod = int(m.group(1)), int(m.group(2))
    bits = max(mod - 1, 0)
    if cp > 0x10FFFF:
        return None
    ch = chr(cp)
    if bits & ~1 == 0 and cp >= 32 and cp != 127 and ch.isprintable():
        # Shift+Space, Shift+letter: the character itself (tmux sends `CSI 32;2u`)
        return ch.upper() if bits & 1 and ch.islower() else ch
    if bits & 1 and ch.isalpha() and ch.isupper():
        cp = ord(ch.lower())  # xterm format may carry the shifted letter: C-S-a = 27;6;65~
    return f"\x1b[{cp};{mod}u"


class PepoXTermParser(XTermParser):
    """XTermParser that reads both modifyOtherKeys formats and legacy Alt+Enter."""

    def _sequence_to_key_events(self, sequence: str, alt: bool = False) -> Iterable[events.Key]:
        if sequence == "\x1b\r":
            # legacy Alt+Enter (and tmux mode 1 sends Alt+Enter this way); Textual says "enter"
            yield events.Key("alt+enter", None)
            return
        if sequence.startswith("\x1b["):
            fixed = normalize_extended(sequence)
            if fixed is not None:
                yield from super()._sequence_to_key_events(fixed, alt)
                return
        yield from super()._sequence_to_key_events(sequence, alt)


_glyphs_probed = False


def _probe_glyphs_once() -> None:
    """Width probe (tui/termwidth.py) before the first frame. It runs here, on the main thread,
    before Textual puts the tty in its own mode and starts its input thread; resume from
    App.suspend() calls start_application_mode again and must not probe again."""
    global _glyphs_probed
    if _glyphs_probed:
        return
    _glyphs_probed = True
    from pepo.tui import termwidth

    try:
        termwidth.configure()
    except Exception:  # the probe must never keep the app from starting
        pass
    _probe_background_once()


def _probe_background_once() -> None:
    """theme "System" (docs/08 section 1): ask the terminal for its background (OSC 11,
    tui/termtheme.py) before the first frame. A forced Dark or Light needs no question."""
    try:
        from pepo.contracts.paths import PepoPaths
        from pepo.settings import load_settings
        from pepo.tui import termtheme

        choice = load_settings(PepoPaths.from_env()).get("theme", "system")
        if choice == "system":
            termtheme.probe_at_start()
    except Exception:
        pass


class PepoDriver(LinuxDriver):
    """LinuxDriver + modifyOtherKeys inside tmux + PepoXTermParser + SIGTERM as a clean exit."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.in_tmux = inside_tmux()
        self._sigterm_installed = False
        if self.in_tmux and "ESCDELAY" not in os.environ:
            constants.ESCAPE_DELAY = TMUX_ESCAPE_DELAY_S  # type: ignore[misc]

    def start_application_mode(self) -> None:
        _probe_glyphs_once()
        super().start_application_mode()
        if self.in_tmux and self._writer_thread is not None:
            self.write(MOK_REQUEST)
            self.flush()
        self._install_sigterm()

    def stop_application_mode(self) -> None:
        if self.in_tmux and self._writer_thread is not None:
            self.write(MOK_RESET)  # super() flushes
        super().stop_application_mode()

    def run_input_thread(self) -> None:
        """LinuxDriver.run_input_thread (Textual 8.2.8, MIT, Copyright (c) 2021 Will McGugan)
        with two changes: the parser is PepoXTermParser, and while the parser waits for the byte
        after an ESC the select waits only until that wait ends. Textual always selects with
        0.1 s and resolves a lone ESC on the tick after it, so Esc cost ~100 ms on top of tmux's
        escape-time whatever ESCAPE_DELAY was."""
        selector = selectors.SelectSelector()
        selector.register(self.fileno, selectors.EVENT_READ)

        fileno = self.fileno
        EVENT_READ = selectors.EVENT_READ

        parser = PepoXTermParser(self._debug)
        feed = parser.feed
        tick = parser.tick

        utf8_decoder = getincrementaldecoder("utf-8")().decode
        decode = utf8_decoder
        read = os.read

        def process_selector_events(
            selector_events: list[tuple[selectors.SelectorKey, int]],
            final: bool = False,
        ) -> None:
            for last, (_selector_key, mask) in loop_last(selector_events):
                if mask & EVENT_READ:
                    unicode_data = decode(read(fileno, 1024 * 4), final=final and last)
                    if not unicode_data:
                        break
                    for event in feed(unicode_data):
                        self.process_message(event)
            for event in tick():
                self.process_message(event)

        try:
            while not self.exit_event.is_set():
                # Parser._timeout_time: when the pending ESC wait ends (None: no wait)
                due = parser._timeout_time
                timeout = 0.1 if due is None else min(0.1, max(0.0, due - get_time()) + 0.002)
                process_selector_events(selector.select(timeout))
            selector.unregister(self.fileno)
            process_selector_events(selector.select(0.1), final=True)

        finally:
            selector.close()
            try:
                for _event in feed(""):
                    pass
            except (EOFError, ParseError):
                pass

    def _install_sigterm(self) -> None:
        if self._sigterm_installed:
            return
        try:
            loop = asyncio.get_running_loop()
            loop.add_signal_handler(signal.SIGTERM, self._on_sigterm)
        except (RuntimeError, ValueError, NotImplementedError):
            return  # not the main thread, or no running loop
        self._sigterm_installed = True

    def _on_sigterm(self) -> None:
        # app.exit() runs stop_application_mode: alt screen off, kitty pop, modifyOtherKeys reset
        self._app.exit()
