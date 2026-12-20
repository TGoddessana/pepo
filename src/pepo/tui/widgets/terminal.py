"""The inline terminal: a pyte screen drawn with Textual's Line API, fed by an attach connection.
Ported from the P0 S3 spike (spikes/s3/term_widget.py), following its decisions:

1. Line API; one cached Strip per row; rebuild only dirty rows + old/new cursor rows.
2. feed() only parses; a timer paints at most 60 Hz; hold up to 100 ms inside mode 2026.
3. feed(bytes) / on_input(bytes) / on_resize(cols, rows) map 1:1 to attach frames d / r.
4. VtScreen / ByteFilter come from pepo.pty.vt (shared with the daemon).
6. app.cursor_position follows the child cursor when focused (IME preedit in place).
9. Focus in/out reports when the child enabled 1004.
Ctrl+C / Tab / Shift+Tab are taken here (stop + prevent_default); Ctrl+] bubbles to the app.

Mouse (lane D): when the child turned on mouse tracking (9/1000/1002/1003), clicks, drags, motion
and the wheel go to it in the encoding it chose (keys.encode_mouse), at cells relative to this
widget; Claude Code (alt screen, 1000-1003 + 1006, spikes/s1/REPORT.md) scrolls its own
transcript on wheel reports. Without tracking, in the alt screen the wheel sends Up/Down like
xterm.js does for a buffer without scrollback (one arrow per wheel event, DECCKM aware; xterm.js
6.0 src/browser/CoreBrowserTerminal.ts:814, which orca 19f0a42 ships, tmp/orca/package.json:317);
in the main screen it scrolls pepo's scrollback.

Scrollback (lane D): the daemon keeps the lines that leave the top of the main screen
(pepo.pty.vt.History); this widget only counts them (its VtScreen keeps no lines) and asks the
daemon for pages with a b"h" frame on the attach stream when the user scrolls back (rpc.py,
terminal.attach). The answer comes after the output sent before it, so `total - local count`
maps local counts to the daemon's line numbers exactly. Wheel (3 lines) and Shift+PgUp/PgDn
(rows - 1, as xterm.js: CoreBrowserTerminal.ts:1047) scroll; a top-right badge shows how far.
Esc returns; any key sent to the child returns first, as orca sets xterm.js `scrollOnUserInput:
true` (tmp/orca/src/renderer/src/lib/pane-manager/pane-terminal-options.ts:66). New output does
not move the view (xterm.js keeps a scrolled-back viewport where it is). Entering the alt screen
returns to the bottom (the alt screen has no scrollback).

`TerminalView` owns one widget and one attach connection (pepo.client.AttachConnection, or any
object with read_frame / send_input / resize / detach, e.g. a local PTY in tests).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

import pyte
from rich.cells import cell_len
from rich.color import Color
from rich.segment import Segment
from rich.style import Style
from textual import events
from textual.app import ComposeResult
from textual.geometry import Offset, Region
from textual.message import Message
from textual.strip import Strip
from textual.widget import Widget
from textual.widgets import Static

from pepo.contracts.frames import FRAME_DATA, FRAME_EXIT, FRAME_HISTORY, HISTORY_PAGE_MAX
from pepo.pty.vt import APP_CURSOR, BRACKETED_PASTE, FOCUS_EVENTS, SYNC_MODE, ByteFilter, VtScreen
from pepo.pty.vt import shrink_rows as _shrink_rows
from pepo.tui.i18n import t

from .keys import (
    MOUSE_MOVE,
    MOUSE_PRESS,
    MOUSE_RELEASE,
    encode_key,
    encode_mouse,
    encode_paste,
    mouse_encoding,
    mouse_tracking,
)
from .worker_strip import WorkerStrip

# OSC 52 set-clipboard from the child: ESC ] 52 ; <targets> ; <base64> (BEL | ST)
_OSC52 = re.compile(rb"\x1b\]52;[a-z0-9]*;([A-Za-z0-9+/=\r\n]+)(?:\x07|\x1b\\)")

PREFIX_KEY = "ctrl+right_square_bracket"
WHEEL_LINES = 3  # main screen scrollback lines per wheel event
HISTORY_TIMEOUT = 3.0  # a page request without an answer is given up after this (s)

_RICH_WIDTH: dict[str, int] = {}


def _cw(text: str) -> int:
    w = _RICH_WIDTH.get(text)
    if w is None:
        w = cell_len(text)
        _RICH_WIDTH[text] = w
    return w


class TerminalWidget(Widget, can_focus=True):
    DEFAULT_CSS = """
    TerminalWidget {
        background: $background;
        color: $foreground;
        width: 1fr;
        height: 1fr;
    }
    """
    # Textual's own drag selection has no text to give here (render_line widget) and would only
    # fight the child's mouse reports.
    ALLOW_SELECT = False

    # keys the widget never takes (the app's prefix); everything else goes to the child
    RESERVED_KEYS = {PREFIX_KEY}
    # Settings > Terminal > "Scroll to bottom on input" (orca scrollOnUserInput, default on)
    scroll_on_input = True

    class TitleChanged(Message):
        def __init__(self, widget: TerminalWidget, title: str) -> None:
            self.widget = widget
            self.title = title
            super().__init__()

    def __init__(
        self,
        cols: int = 80,
        rows: int = 24,
        *,
        on_input: Callable[[bytes], None] | None = None,
        on_resize: Callable[[int, int], None] | None = None,
        fps: int = 60,
        auto_resize: bool = True,
        name: str | None = None,
        id: str | None = None,
        classes: str | None = None,
    ):
        super().__init__(name=name, id=id, classes=classes)
        self.on_input = on_input or (lambda data: None)
        self.on_resize_cb = on_resize or (lambda cols, rows: None)
        self.auto_resize = auto_resize
        self.fps = fps
        self.screen_vt = VtScreen(cols, rows, reply=lambda s: self.on_input(s.encode()))
        self.stream = pyte.ByteStream(self.screen_vt)
        self.filter = ByteFilter(
            reply=lambda b: self.on_input(b), screen_modes=lambda: self.screen_vt.mode
        )
        self._cache: dict[int, Strip] = {}
        self._style_cache: dict[tuple, Style] = {}
        self._flush_handle: Any = None
        self._last_flush = 0.0
        self._sync_since: float | None = None
        self._cursor_drawn: tuple[int, int, bool] | None = None
        self._title = ""
        self._base: Style | None = None
        # scrollback view (see the module docstring)
        self.on_history_request: Callable[[int | None, int], None] | None = None
        self.scroll_back = 0  # rows the view is moved up from the live screen
        self._hist: dict[int, str] = {}  # daemon seq -> line text (line_ansi)
        self._hist_strips: dict[int, Strip] = {}
        self._hist_map: int | None = None  # daemon seq = local count + this (None: no answer yet)
        self._hist_first = 0
        self._hist_limit = 0
        self._hist_remote_clears: int | None = None
        self._hist_asked_at: float | None = None
        self._want_back = 0  # rows asked for before the first answer
        self._local_seen = 0
        self._local_clears = 0
        self._scratch: VtScreen | None = None
        self._scratch_stream: Any = None
        self._mouse_button: int | None = None  # button held, for drag reports

    # ------------------------------------------------------------------ byte source API

    def feed(self, data: bytes) -> None:
        if b"\x1b]52;" in data:
            self._copy_requests(data)
        data = self.filter.feed(data)
        if data:
            self.stream.feed(data)
            self._follow_output()
        self._schedule_flush()

    def reset_screen(self) -> None:
        """Forget the screen, the saved cursors and the input modes. For an attach that starts
        over (the daemon came back): its snapshot says what all of them are now."""
        self.screen_vt.reset()
        self.screen_vt.savepoints.clear()
        self.filter.kitty_stack.clear()
        self.filter.modify_other_keys = 0
        self._cache.clear()
        self.screen_vt.dirty.update(range(self.screen_vt.lines))
        self._schedule_flush()

    def _follow_output(self) -> None:
        h = self.screen_vt.history
        moved = h.total - self._local_seen
        self._local_seen = h.total
        if h.clears != self._local_clears:  # ED 3: the daemon dropped its lines too
            self._local_clears = h.clears
            self._hist.clear()
            self._hist_strips.clear()
            if self._hist_map is not None:
                self._hist_first = h.total + self._hist_map
            if self.scroll_back:
                self.scroll_to_bottom()
            return
        if self.scroll_back:
            if self.screen_vt.alt_screen:
                self.scroll_to_bottom()
            elif moved:
                # keep showing the same lines while new ones arrive below (xterm.js does)
                self.scroll_back = min(self.scroll_back + moved, self.max_scroll_back)
                self._ensure_history()
                self.refresh()

    def _copy_requests(self, data: bytes) -> None:
        """OSC 52 from the program in the tab (Claude Code's copy): pepo copies it itself
        (tui/clipboard.py via App.copy_to_clipboard), so no tmux set-clipboard is needed. Queries
        (`?`) are ignored. A sequence split across two reads is missed (rare: programs write it
        in one go)."""
        for m in _OSC52.finditer(data):
            try:
                text = base64.b64decode(m.group(1), validate=False).decode("utf-8", "replace")
            except (ValueError, binascii.Error):
                continue
            try:
                self.app.copy_to_clipboard(text)
            except Exception:  # no app (unit tests) or no driver
                pass

    def resize_cells(self, cols: int, rows: int) -> None:
        cols, rows = max(2, cols), max(1, rows)
        scr = self.screen_vt
        if (cols, rows) == (scr.columns, scr.lines):
            return
        if rows < scr.lines:
            _shrink_rows(scr, rows)
        scr.resize(rows, cols)
        scr.set_margins()
        self._cache.clear()
        self._hist_strips.clear()
        self._scratch = None
        if self.scroll_back:
            self.scroll_to_bottom()
        self._local_seen = scr.history.total
        self.on_resize_cb(cols, rows)
        self.refresh()

    @property
    def size_cells(self) -> tuple[int, int]:
        return self.screen_vt.columns, self.screen_vt.lines

    # ------------------------------------------------------------------ flush / refresh

    def _schedule_flush(self) -> None:
        if self._flush_handle is not None or not self.is_mounted:
            return
        delay = max(0.002, self._last_flush + 1 / self.fps - time.perf_counter())
        self._flush_handle = self.set_timer(delay, self._flush, name="term-flush")

    def flush_now(self) -> None:
        """Paint pending changes now (tests, and before a screenshot)."""
        if self._flush_handle is not None:
            self._flush_handle.stop()
            self._flush_handle = None
        self._sync_since = -1e9
        self._flush()

    def _flush(self) -> None:
        self._flush_handle = None
        scr = self.screen_vt
        now = time.perf_counter()
        if SYNC_MODE in scr.mode:
            if self._sync_since is None:
                self._sync_since = now
            if now - self._sync_since < 0.1:
                self._flush_handle = self.set_timer(1 / self.fps, self._flush, name="term-sync")
                return
        else:
            self._sync_since = None
        self._last_flush = now
        dirty = set(scr.dirty)
        scr.dirty.clear()
        cur = (scr.cursor.x, scr.cursor.y, scr.cursor.hidden)
        if cur != self._cursor_drawn:
            if self._cursor_drawn is not None:
                dirty.add(self._cursor_drawn[1])
            dirty.add(cur[1])
        if scr.title != self._title:
            self._title = scr.title
            self.post_message(self.TitleChanged(self, scr.title))
        # before the early return: a focus repaint may already have drawn the cursor row (so
        # nothing is dirty) while app.cursor_position still points elsewhere (seen in tmux)
        self._update_ime_cursor()
        if not dirty:
            return
        for y in dirty:
            self._cache.pop(y, None)
        width = self.size.width
        k = self.scroll_back
        for y0, n in _runs(sorted(y for y in dirty if 0 <= y < scr.lines)):
            if y0 + k < scr.lines:
                self.refresh(Region(0, y0 + k, width, n))

    def _update_ime_cursor(self) -> None:
        # The real cursor sits where the child's cursor is, so a host IME draws preedit there.
        if self.has_focus:
            scr = self.screen_vt
            r = self.content_region
            cy = min(scr.cursor.y + self.scroll_back, max(0, scr.lines - 1))
            pos = Offset(r.x + scr.cursor.x, r.y + cy)
            if self.app.cursor_position != pos:
                self.app.cursor_position = pos
                # any update ends with Textual moving the real cursor: repaint one cell
                self.refresh(Region(scr.cursor.x, cy, 1, 1))

    # ------------------------------------------------------------------ render

    def on_mount(self) -> None:
        self._schedule_flush()

    def on_resize(self, event: events.Resize) -> None:
        self._base = None
        self._style_cache.clear()
        self._cache.clear()
        if self.auto_resize:
            self.resize_cells(event.size.width, event.size.height)

    def notify_style_update(self) -> None:
        # Textual calls this after the stylesheet changed (a theme switch included): the default
        # colors come from the widget's CSS style, so drop what was built from the old one.
        self._base = None
        self._style_cache.clear()
        self._cache.clear()
        self._hist_strips.clear()
        super().notify_style_update()
        self.refresh()

    def _base_style(self) -> Style:
        if self._base is None:
            self._base = self.rich_style
        return self._base

    def _style(self, fg, bg, bold, italics, underscore, strike, reverse, dim, cursor) -> Style:
        key = (fg, bg, bold, italics, underscore, strike, reverse, dim, cursor)
        st = self._style_cache.get(key)
        if st is None:
            base = self._base_style()
            fgc = base.color if fg == "default" else _color(fg)
            bgc = base.bgcolor if bg == "default" else _color(bg)
            if reverse ^ cursor:
                fgc, bgc = (bgc or base.bgcolor), (fgc or base.color)
            st = Style(
                color=fgc,
                bgcolor=bgc,
                bold=bold or None,
                italic=italics or None,
                underline=underscore or None,
                strike=strike or None,
                dim=dim or None,
            )
            self._style_cache[key] = st
        return st

    def render_line(self, y: int) -> Strip:
        width = self.size.width
        scr = self.screen_vt
        if y >= scr.lines:
            return Strip.blank(width, self._base_style())
        k = self.scroll_back
        if k and y < k:
            strip = self._history_strip(self._view_seq(y))
        else:
            row = y - k
            strip = self._cache.get(row)
            if strip is None:
                strip = self._build_line(row)
                self._cache[row] = strip
        if strip.cell_length < width:
            strip = strip.extend_cell_length(width, self._base_style())
        elif strip.cell_length > width:
            strip = strip.crop(0, width)
        if k and y == 0:
            strip = self._with_badge(strip, width)
        return strip

    def _build_line(self, y: int) -> Strip:
        scr = self.screen_vt
        cur = scr.cursor
        show_cursor = cur.y == y and not cur.hidden and self.has_focus
        cx = cur.x if show_cursor else -1
        if cur.y == y:
            self._cursor_drawn = (cur.x, cur.y, cur.hidden)
        return self._row_strip(scr.buffer[y], scr.columns, cx)

    def _row_strip(self, line, cols: int, cx: int = -1) -> Strip:
        segs: list[Segment] = []
        run: list[str] = []
        run_key = None
        style_of = self._style
        x = 0
        while x < cols:
            c = line[x]
            data = c.data
            step = 1
            if not data:
                text = " "
            elif data < "\x7f" and len(data) == 1:
                text = data
            else:
                w = _cw(data)
                if w == 2:
                    if x + 1 < cols and line[x + 1].data == "":
                        text, step = data, 2
                    else:
                        text = " "  # half of a wide char got overwritten
                elif w == 1:
                    text = data
                else:
                    text = " "
            key = (
                c.fg,
                c.bg,
                c.bold,
                c.italics,
                c.underscore,
                c.strikethrough,
                c.reverse,
                getattr(c, "dim", False),
                x == cx,
            )
            if key != run_key:
                if run:
                    segs.append(Segment("".join(run), style_of(*run_key)))
                run = [text]
                run_key = key
            else:
                run.append(text)
            x += step
        if run:
            segs.append(Segment("".join(run), style_of(*run_key)))
        if cx >= cols:  # cursor parked past the last column
            segs.append(
                Segment(
                    " ",
                    style_of("default", "default", False, False, False, False, False, False, True),
                )
            )
        return Strip(segs)

    # ------------------------------------------------------------------ scrollback

    @property
    def history_total(self) -> int | None:
        """Daemon seq of the next line to leave the screen (None before the first answer)."""
        if self._hist_map is None:
            return None
        return self.screen_vt.history.total + self._hist_map

    @property
    def history_first(self) -> int:
        total = self.history_total or 0
        first = self._hist_first
        if self._hist_limit:
            first = max(first, total - self._hist_limit)
        return min(first, total)

    @property
    def max_scroll_back(self) -> int:
        total = self.history_total
        return 0 if total is None else total - self.history_first

    def _view_seq(self, y: int) -> int:
        return (self.history_total or 0) - self.scroll_back + y

    def scroll_history(self, rows: int) -> None:
        """Move the view `rows` up (older, > 0) or down (< 0). The first move asks the daemon."""
        if self.screen_vt.alt_screen:
            return
        if self._hist_map is None:
            if rows > 0:
                self._want_back += rows
                self._ask_history(None, HISTORY_PAGE_MAX)
            return
        k = max(0, min(self.scroll_back + rows, self.max_scroll_back))
        if k == self.scroll_back:
            return
        if k == 0:
            self.scroll_to_bottom()
            return
        self.scroll_back = k
        self._ensure_history()
        self.refresh()

    def scroll_to_bottom(self) -> None:
        """Back to the live screen. Fetched lines are dropped (asked again next time)."""
        self._want_back = 0
        if not self.scroll_back:
            return
        self.scroll_back = 0
        self._hist.clear()
        self._hist_strips.clear()
        self._cache.clear()
        self.refresh()

    def reset_history(self) -> None:
        """A new attach: line numbers from an earlier connection may not hold any more."""
        self.scroll_to_bottom()
        self._hist_map = None
        self._hist_asked_at = None
        self._hist_remote_clears = None

    def _ask_history(self, before: int | None, limit: int) -> None:
        now = time.monotonic()
        if self._hist_asked_at is not None and now - self._hist_asked_at < HISTORY_TIMEOUT:
            return  # one page in flight at a time
        if self.on_history_request is None:
            return
        self._hist_asked_at = now
        self.on_history_request(before, max(1, min(limit, HISTORY_PAGE_MAX)))

    def _ensure_history(self) -> None:
        """Ask for the visible history lines not fetched yet (plus a screen above them)."""
        k = self.scroll_back
        total = self.history_total
        if not k or total is None:
            return
        rows = self.screen_vt.lines
        top = self._view_seq(0)
        lo = max(self.history_first, top - rows)
        hi = min(total, top + min(k, rows))
        missing = [seq for seq in range(lo, hi) if seq not in self._hist]
        if missing:
            before = missing[-1] + 1
            self._ask_history(before, max(before - missing[0], 4 * rows, 200))

    def on_history(self, payload: bytes) -> None:
        """The daemon's answer (b"h" frame) to a page request."""
        self._hist_asked_at = None
        try:
            d = json.loads(payload)
            start, lines = int(d["start"]), list(d["lines"])
            total, first = int(d["total"]), int(d["first"])
            limit, clears = int(d.get("limit") or 0), int(d.get("clears") or 0)
        except (ValueError, KeyError, TypeError):
            return
        if self._hist_remote_clears is not None and clears != self._hist_remote_clears:
            self._hist.clear()
            self._hist_strips.clear()
        self._hist_remote_clears = clears
        # The answer follows every output frame sent before it, all fed already: exact mapping.
        self._hist_map = total - self.screen_vt.history.total
        self._hist_first, self._hist_limit = first, limit
        for i, line in enumerate(lines):
            self._hist[start + i] = str(line)
            self._hist_strips.pop(start + i, None)
        want, self._want_back = self._want_back, 0
        if want:
            self.scroll_history(want)
        elif self.scroll_back:
            self.scroll_back = min(self.scroll_back, self.max_scroll_back)
            if not self.scroll_back:
                self.scroll_to_bottom()
                return
            self.refresh()
            self._ensure_history()

    def _history_strip(self, seq: int) -> Strip:
        strip = self._hist_strips.get(seq)
        if strip is not None:
            return strip
        text = self._hist.get(seq)
        if text is None:
            self._ensure_history()
            return Strip.blank(self.size.width, self._base_style())
        cols = self.screen_vt.columns
        scr = self._scratch
        if scr is None:
            scr = self._scratch = VtScreen(cols, 1)
            self._scratch_stream = pyte.ByteStream(scr)
        scr.reset()
        # no autowrap: a line kept from a wider screen is cut, not wrapped (and scrolled away)
        self._scratch_stream.feed(b"\x1b[?7l" + text.encode())
        strip = self._row_strip(scr.buffer[0], cols)
        self._hist_strips[seq] = strip
        return strip

    def _with_badge(self, strip: Strip, width: int) -> Strip:
        text = " " + t("terminal.scrolled_back", n=self.scroll_back) + " "
        tw = cell_len(text)
        if tw >= width:
            return strip
        base = self._base_style()
        style = Style(color=base.bgcolor, bgcolor=base.color, bold=True)
        return Strip.join([strip.crop(0, width - tw), Strip([Segment(text, style)], tw)])

    # ------------------------------------------------------------------ mouse

    def _mouse_cell(self, event: events.MouseEvent) -> tuple[int, int]:
        off = event.get_content_offset_capture(self)
        scr = self.screen_vt
        return (
            max(0, min(int(off.x), scr.columns - 1)),
            max(0, min(int(off.y), scr.lines - 1)),
        )

    def _send_mouse(self, event: events.MouseEvent, action: str, button) -> bool:
        """Report to the child when it tracks the mouse. True when the child took it."""
        modes = self.screen_vt.mode
        tracking = mouse_tracking(modes)
        if not tracking:
            return False
        if self.scroll_back:
            self.scroll_to_bottom()
        x, y = self._mouse_cell(event)
        data = encode_mouse(
            action,
            button,
            x,
            y,
            tracking=tracking,
            encoding=mouse_encoding(modes),
            shift=event.shift,
            alt=event.meta,
            ctrl=event.ctrl,
        )
        if data is not None:
            self.on_input(data)
        return True

    def _wheel(self, event: events.MouseEvent, up: bool) -> None:
        event.stop()
        event.prevent_default()
        if self._send_mouse(event, MOUSE_PRESS, "wheel_up" if up else "wheel_down"):
            return
        scr = self.screen_vt
        if scr.alt_screen:
            # xterm.js: wheel without mouse tracking and without scrollback = one Up/Down
            self.on_input(
                ("\x1bO" if APP_CURSOR in scr.mode else "\x1b[").encode() + (b"A" if up else b"B")
            )
            return
        self.scroll_history(WHEEL_LINES if up else -WHEEL_LINES)

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        self._wheel(event, True)

    def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        self._wheel(event, False)

    def on_mouse_down(self, event: events.MouseDown) -> None:
        button = max(0, event.button - 1)
        if self._send_mouse(event, MOUSE_PRESS, button):
            self._mouse_button = button
            self.capture_mouse()  # the release and drags outside the widget come here too
            event.stop()

    def on_mouse_up(self, event: events.MouseUp) -> None:
        held = self._mouse_button
        self._mouse_button = None
        if self.app.mouse_captured is self:
            self.release_mouse()
        button = max(0, event.button - 1) if event.button else held
        if self._send_mouse(event, MOUSE_RELEASE, button if button is not None else 0):
            event.stop()

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if not mouse_tracking(self.screen_vt.mode):
            return
        button = max(0, event.button - 1) if event.button else self._mouse_button
        self._send_mouse(event, MOUSE_MOVE, button)

    # ------------------------------------------------------------------ input

    def encode(self, event: events.Key) -> bytes | None:
        scr = self.screen_vt
        return encode_key(
            event.key,
            event.character,
            app_cursor=APP_CURSOR in scr.mode,
            kitty_flags=self.filter.kitty_flags,
            modify_other_keys=self.filter.modify_other_keys,
        )

    def send_key(self, key: str, character: str | None = None) -> None:
        """Send one key to the child, encoded for the modes the child turned on."""
        data = self.encode(events.Key(key, character))
        if data is not None:
            self.on_input(data)

    async def on_key(self, event: events.Key) -> None:
        if event.key in self.RESERVED_KEYS:
            return  # bubble to the app (prefix)
        hook = getattr(self.app, "terminal_key_hook", None)
        if hook is not None and hook(event):  # the key after Ctrl+] belongs to the app
            event.stop()
            event.prevent_default()
            return
        # always stop: Ctrl+C, Tab, Shift+Tab and keys the child ignores must not reach the app
        event.stop()
        event.prevent_default()
        if self._scroll_key(event.key):
            return
        data = self.encode(event)
        if data is not None:
            if self.scroll_on_input:
                self.scroll_to_bottom()  # typing returns to the live screen (scrollOnUserInput)
            self.on_input(data)

    def _scroll_key(self, key: str) -> bool:
        """Shift+PgUp/PgDn scroll pepo's scrollback in the main screen (xterm.js always takes
        them; in the alt screen pepo has nothing to scroll, so there they go to the app). Esc
        while scrolled back returns. True when the key was used here."""
        alt = self.screen_vt.alt_screen
        page = max(1, self.screen_vt.lines - 1)
        if key == "shift+pageup" and not alt:
            self.scroll_history(page)
            return True
        if key == "shift+pagedown" and not alt:
            self.scroll_history(-page)
            return True
        if key == "escape" and self.scroll_back:
            self.scroll_to_bottom()
            return True
        return False

    def on_paste(self, event: events.Paste) -> None:
        event.stop()
        event.prevent_default()
        if self.scroll_on_input:
            self.scroll_to_bottom()
        self.on_input(encode_paste(event.text, BRACKETED_PASTE in self.screen_vt.mode))

    def on_focus(self, event: events.Focus) -> None:
        if FOCUS_EVENTS in self.screen_vt.mode:
            self.on_input(b"\x1b[I")
        self._cursor_drawn = None
        self._schedule_flush()

    def on_blur(self, event: events.Blur) -> None:
        if FOCUS_EVENTS in self.screen_vt.mode:
            self.on_input(b"\x1b[O")
        self._cursor_drawn = None
        self._schedule_flush()

    def snapshot_lines(self) -> list[str]:
        return [self._build_line(y).text for y in range(self.screen_vt.lines)]


def _runs(ys: list[int]):
    start = prev = None
    for y in ys:
        if start is None:
            start = prev = y
        elif y == prev + 1:
            prev = y
        else:
            yield start, prev - start + 1
            start = prev = y
    if start is not None:
        yield start, prev - start + 1


def _color(v) -> Color | None:
    if isinstance(v, int):
        return Color.from_ansi(v & 255)
    if isinstance(v, tuple):
        return Color.from_rgb(*v)
    if isinstance(v, str) and len(v) == 6:
        try:
            return Color.parse("#" + v)
        except Exception:
            return None
    return None


# ---------------------------------------------------------------------------------------------
# attach pump
# ---------------------------------------------------------------------------------------------


class AttachLike(Protocol):
    async def read_frame(self) -> tuple[bytes, bytes] | None: ...

    async def send_input(self, data: bytes) -> None: ...

    async def resize(self, cols: int, rows: int) -> None: ...

    async def detach(self) -> None: ...

    # optional: async def request_history(self, before: int | None, limit: int) -> None


AttachFactory = Callable[[str, int, int], Awaitable[AttachLike]]


async def default_attach(terminal_id: str, cols: int, rows: int) -> AttachLike:
    from pepo.client import AttachConnection

    return await AttachConnection.open(terminal_id, cols=cols, rows=rows, client="tui")


class TerminalView(Widget):
    """One terminal tab: the widget plus its attach connection. Attaches once mounted and sized."""

    DEFAULT_CSS = """
    TerminalView { width: 1fr; height: 1fr; }
    TerminalView > .term-error { color: $error; padding: 1 2; height: auto; }
    """

    REATTACH_EVERY_S = 1.0

    class Exited(Message):
        def __init__(self, view: TerminalView, code: int | None) -> None:
            self.view = view
            self.code = code
            super().__init__()

    def __init__(self, terminal_id: str, attach: AttachFactory | None = None, **kw: Any):
        super().__init__(**kw)
        self.terminal_id = terminal_id
        self.attach_factory = attach or default_attach
        self.conn: AttachLike | None = None
        self.term = TerminalWidget(120, 36)
        self._pump: asyncio.Task[None] | None = None
        self._out: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self._writer: asyncio.Task[None] | None = None
        self.exit_code: int | None = None
        self.reconnecting = False  # the daemon went away; attaching again when it is back
        self._off_settings: Callable[[], None] | None = None

    def compose(self) -> ComposeResult:
        if hasattr(self.app, "add_listener"):  # an ext.Host: it knows which terminals have workers
            yield WorkerStrip(terminal_id=self.terminal_id)  # when this worker closes
        yield self.term

    def on_mount(self) -> None:
        self.term.on_input = lambda data: self._out.put_nowait(("d", data))
        self.term.on_resize_cb = lambda c, r: self._out.put_nowait(("r", (c, r)))
        self.term.on_history_request = lambda b, n: self._out.put_nowait(("h", (b, n)))
        self._follow_settings()
        self.call_after_refresh(self._start)

    def _follow_settings(self) -> None:
        """Settings > Terminal: "Scroll to bottom on input" for this terminal, now and when it
        changes (settings.changed). A host without a client (a test view) keeps the default."""
        client = getattr(self.app, "client", None)
        listen = getattr(self.app, "add_listener", None)
        if client is None or listen is None:
            return

        def take(raw: Any) -> None:
            if isinstance(raw, dict) and "terminal_scroll_on_input" in raw:
                self.term.scroll_on_input = raw["terminal_scroll_on_input"] is not False

        async def first() -> None:
            try:
                take(await client.call("settings.get", {}))
            except Exception:  # an older daemon or none: the default stays
                pass

        self._off_settings = listen(["settings.changed"], lambda _t, d: take(d.get("settings")))
        self.run_worker(first(), group="term-settings")

    async def _start(self) -> None:
        if self._pump is not None:
            return
        cols, rows = self.term.size_cells
        try:
            self.conn = await self.attach_factory(self.terminal_id, cols, rows)
        except Exception as e:  # daemon gone, terminal closed ...
            await self.mount(
                Static(
                    t("tabs.attach_failed", error=str(e) or type(e).__name__), classes="term-error"
                ),
                before=0,
            )
            return
        self.term.reset_history()
        self._pump = asyncio.create_task(self._read_loop())
        self._writer = asyncio.create_task(self._write_loop())

    async def _read_loop(self) -> None:
        while True:
            if await self._read_frames():
                break  # the process ended: the daemon said so
            # The connection dropped with no exit frame: the daemon stopped (`pepo daemon stop`,
            # an upgrade, a crash). Terminals outlive it in the pty host, so this tab is not
            # over. Wait for the daemon and attach again; its snapshot redraws the screen.
            if not await self._reattach():
                break
        self.term.feed(("\r\n" + t("tabs.exited", code=self.exit_code) + "\r\n").encode())
        self.post_message(self.Exited(self, self.exit_code))

    async def _read_frames(self) -> bool:
        """Feed frames until the process exits (True) or the connection is lost (False)."""
        assert self.conn is not None
        while True:
            try:
                f = await self.conn.read_frame()
            except (ConnectionError, asyncio.IncompleteReadError, OSError, ValueError):
                f = None
            if f is None:
                return False
            kind, payload = f
            if kind == FRAME_DATA:
                self.term.feed(payload)
            elif kind == FRAME_HISTORY:
                self.term.on_history(payload)
            elif kind == FRAME_EXIT:
                try:
                    self.exit_code = json.loads(payload or b"{}").get("exit_code")
                except ValueError:
                    self.exit_code = None
                return True

    async def _reattach(self) -> bool:
        """True once attached again. False when the daemon is back and no longer has this
        terminal (it ended while nobody was connected): that is an exit."""
        from pepo.contracts.rpc import RpcError

        lost, self.conn = self.conn, None  # typed keys are dropped meanwhile, not queued blind
        if lost is not None:
            with contextlib.suppress(Exception):
                await lost.detach()
        self.reconnecting = True
        try:
            while True:
                await asyncio.sleep(self.REATTACH_EVERY_S)
                cols, rows = self.term.size_cells
                try:
                    self.conn = await self.attach_factory(self.terminal_id, cols, rows)
                except RpcError:
                    return False
                except Exception:  # noqa: BLE001  # no daemon yet: keep waiting
                    continue
                self.term.reset_screen()
                self.term.reset_history()
                return True
        finally:
            self.reconnecting = False

    async def _write_loop(self) -> None:
        while True:
            kind, val = await self._out.get()
            if self.conn is None:
                continue
            try:
                if kind == "d":
                    await self.conn.send_input(val)
                elif kind == "h":
                    ask = getattr(self.conn, "request_history", None)
                    if ask is not None:  # an attach without scrollback (tests) just never answers
                        await ask(*val)
                else:
                    await self.conn.resize(*val)
            except (ConnectionError, OSError, RuntimeError):
                continue  # the read loop sees the same loss and attaches again

    async def resync_size(self) -> None:
        if self.conn is not None:
            await self.conn.resize(*self.term.size_cells)

    async def close(self) -> None:
        for task in (self._pump, self._writer):
            if task is not None:
                task.cancel()
        if self.conn is not None:
            await self.conn.detach()
            self.conn = None

    async def on_unmount(self) -> None:
        if self._off_settings is not None:
            self._off_settings()
            self._off_settings = None
        await self.close()
