"""Mouse reports to the child, wheel in the alt screen, and pepo's own scrollback in the widget."""

from __future__ import annotations

import asyncio
import json
import sys

import pytest
from textual import events
from textual.app import App, ComposeResult

from pepo.contracts.frames import FRAME_HISTORY
from pepo.pty.vt import VtState
from pepo.tui.widgets.keys import encode_mouse, mouse_encoding, mouse_tracking
from pepo.tui.widgets.terminal import TerminalView, TerminalWidget

from .test_terminal import LocalPtyAttach, wait_until


class HistoryAttach(LocalPtyAttach):
    """LocalPtyAttach plus what the daemon does for scrollback: a screen copy fed with the
    output as it is queued, and answers queued behind that output."""

    def __init__(self, argv, cols, rows):
        super().__init__(argv, cols, rows)
        self.vt = VtState(cols, rows, lambda b: None)
        self.asked: list[tuple[int | None, int]] = []

    def _readable(self) -> None:
        before = self.q.qsize()
        super()._readable()
        if self.q.qsize() > before:
            item = self.q._queue[-1]  # type: ignore[attr-defined]
            if item and item[0] == b"d":
                self.vt.feed(item[1])

    async def resize(self, cols: int, rows: int) -> None:
        await super().resize(cols, rows)
        self.vt.resize(cols, rows)

    def inject(self, data: bytes) -> None:
        """Output as if the child wrote it."""
        self.q.put_nowait((b"d", data))
        self.vt.feed(data)

    async def request_history(self, before, limit) -> None:
        self.asked.append((before, limit))
        h = self.vt.history
        start, lines = h.page(before, limit)
        d = {
            "start": start,
            "lines": lines,
            "first": h.first,
            "total": h.total,
            "limit": h.limit,
            "clears": h.clears,
        }
        self.q.put_nowait((FRAME_HISTORY, json.dumps(d).encode()))


ECHO = r"""
import sys, tty, os
sys.stdout.write(PRELUDE)
sys.stdout.flush()
tty.setraw(0)
while True:
    b = os.read(0, 64)
    if not b or b == b"q":
        break
    os.write(1, ("got " + b.hex() + "\r\n").encode())
"""


def echo_child(prelude: str) -> list[str]:
    return [sys.executable, "-c", ECHO.replace("PRELUDE", repr(prelude))]


class ScrollApp(App):
    def __init__(self, argv):
        super().__init__()
        self.argv = argv
        self.conns: list[HistoryAttach] = []

    def compose(self) -> ComposeResult:
        async def attach(tid, cols, rows):
            c = HistoryAttach(self.argv, cols, rows)
            self.conns.append(c)
            return c

        yield TerminalView("local", attach=attach, id="tv")


def view(term: TerminalWidget) -> list[str]:
    return [term.render_line(y).text.rstrip() for y in range(term.size.height)]


async def wheel(pilot, term, up: bool, offset=(5, 3), **kw) -> None:
    cls = events.MouseScrollUp if up else events.MouseScrollDown
    await pilot._post_mouse_events([cls], widget=term, offset=offset, **kw)


def got(term: TerminalWidget) -> str:
    return "\n".join(term.snapshot_lines())


# ---------------------------------------------------------------------------- encodings


@pytest.mark.parametrize(
    "args, kw, expect",
    [
        # SGR (1006): press / release keep the button, 1-based cells
        (("press", 0, 5, 3), {"tracking": 1000}, b"\x1b[<0;6;4M"),
        (("release", 0, 5, 3), {"tracking": 1000}, b"\x1b[<0;6;4m"),
        (("press", 2, 0, 0), {"tracking": 1000, "ctrl": True}, b"\x1b[<18;1;1M"),
        (("press", "wheel_up", 9, 1), {"tracking": 1000}, b"\x1b[<64;10;2M"),
        (("press", "wheel_down", 9, 1), {"tracking": 1000, "shift": True}, b"\x1b[<69;10;2M"),
        (("release", "wheel_up", 9, 1), {"tracking": 1000}, None),
        # motion: 1000 none, 1002 only with a button held, 1003 always
        (("move", 0, 1, 1), {"tracking": 1000}, None),
        (("move", None, 1, 1), {"tracking": 1002}, None),
        (("move", 0, 1, 1), {"tracking": 1002}, b"\x1b[<32;2;2M"),
        (("move", None, 1, 1), {"tracking": 1003}, b"\x1b[<35;2;2M"),
        # X10 (9): presses only, no modifiers
        (("press", 0, 1, 1), {"tracking": 9, "encoding": "x10", "alt": True}, b'\x1b[M ""'),
        (("release", 0, 1, 1), {"tracking": 9, "encoding": "x10"}, None),
        # legacy bytes: release is button 3, cells + 32, nothing past 223
        (("press", 1, 0, 0), {"tracking": 1000, "encoding": "x10"}, b"\x1b[M!!!"),
        (("release", 1, 0, 0), {"tracking": 1000, "encoding": "x10"}, b"\x1b[M#!!"),
        (("press", 0, 300, 0), {"tracking": 1000, "encoding": "x10"}, None),
        # urxvt (1015) and UTF-8 (1005)
        (("press", 0, 4, 2), {"tracking": 1000, "encoding": "urxvt"}, b"\x1b[32;5;3M"),
        (
            ("press", 0, 300, 2),
            {"tracking": 1000, "encoding": "utf8"},
            b"\x1b[M " + chr(333).encode() + b"#",
        ),
        # no tracking: nothing
        (("press", 0, 1, 1), {"tracking": 0}, None),
    ],
)
def test_mouse_encodings(args, kw, expect):
    assert encode_mouse(*args, **kw) == expect


def test_mode_choice():
    on = {m << 5 for m in (1000, 1002, 1003, 1006)}  # what Claude Code turns on
    assert mouse_tracking(on) == 1003 and mouse_encoding(on) == "sgr"
    assert mouse_tracking({9 << 5}) == 9 and mouse_encoding({9 << 5}) == "x10"
    assert mouse_encoding({1015 << 5, 1005 << 5}) == "urxvt"
    assert mouse_tracking(set()) == 0


# ---------------------------------------------------------------------------- mouse to the child


async def test_wheel_and_clicks_go_to_a_mouse_mode_child_as_sgr():
    app = ScrollApp(echo_child("\x1b[?1049h\x1b[?1000h\x1b[?1002h\x1b[?1006hready\r\n"))
    async with app.run_test(size=(40, 10)) as pilot:
        term = app.query_one(TerminalView).term
        assert await wait_until(pilot, lambda: "ready" in got(term))
        await wheel(pilot, term, up=True, offset=(5, 3))
        assert await wait_until(pilot, lambda: "got " + b"\x1b[<64;6;4M".hex() in got(term))
        await wheel(pilot, term, up=False, offset=(0, 0))
        assert await wait_until(pilot, lambda: "got " + b"\x1b[<65;1;1M".hex() in got(term))
        await pilot.click(term, offset=(2, 1))
        assert await wait_until(pilot, lambda: "got " + b"\x1b[<0;3;2m".hex() in got(term))
        assert "got " + b"\x1b[<0;3;2M".hex() in got(term)
        # 1002: a drag reports motion with the held button, plain hovering does not
        await pilot.mouse_down(term, offset=(1, 1))
        await pilot.hover(term, offset=(4, 2))
        await pilot.mouse_up(term, offset=(4, 2))
        assert await wait_until(pilot, lambda: "got " + b"\x1b[<0;5;3m".hex() in got(term))
        assert "got " + b"\x1b[<32;5;3M".hex() in got(term)
        await pilot.hover(term, offset=(7, 2))
        await pilot.pause(0.1)
        assert b"\x1b[<35;8;3M".hex() not in got(term)
        assert term.scroll_back == 0 and not app.conns[0].asked


async def test_wheel_in_the_alt_screen_without_mouse_sends_arrows():
    app = ScrollApp(echo_child("\x1b[?1049hready\r\n"))
    async with app.run_test(size=(40, 10)) as pilot:
        term = app.query_one(TerminalView).term
        assert await wait_until(pilot, lambda: "ready" in got(term))
        await wheel(pilot, term, up=True)
        assert await wait_until(pilot, lambda: "got 1b5b41" in got(term))
        await wheel(pilot, term, up=False)
        assert await wait_until(pilot, lambda: "got 1b5b42" in got(term))
        term.feed(b"\x1b[?1h")  # DECCKM as the child would set it
        await wheel(pilot, term, up=True)
        assert await wait_until(pilot, lambda: "got 1b4f41" in got(term))
        assert not app.conns[0].asked  # no scrollback in the alt screen


# ---------------------------------------------------------------------------- scrollback


SHELL_LIKE = "".join(f"line {i}\r\n" for i in range(100))


async def test_wheel_scrolls_back_on_a_shell_like_child():
    app = ScrollApp(echo_child(SHELL_LIKE))
    async with app.run_test(size=(40, 10)) as pilot:
        term = app.query_one(TerminalView).term
        assert await wait_until(pilot, lambda: "line 99" in got(term))
        # screen: line 91 .. line 99 and the cursor row; daemon kept line 0 .. line 90
        await wheel(pilot, term, up=True)
        assert await wait_until(pilot, lambda: term.scroll_back == 3)
        v = view(term)
        assert v[0].startswith("line 88") and "↑ 3 lines · Esc to return" in v[0]
        assert v[1:4] == ["line 89", "line 90", "line 91"]
        assert app.conns[0].asked[0] == (None, 2000)
        # Shift+PgUp: a page (rows - 1)
        term.focus()
        await pilot.press("shift+pageup")
        assert term.scroll_back == 12
        assert view(term)[1] == "line 80"
        # new output does not move what is shown
        app.conns[0].inject(b"new 1\r\nnew 2\r\n")
        assert await wait_until(pilot, lambda: term.scroll_back == 14)
        assert view(term)[1] == "line 80"
        assert await wait_until(pilot, lambda: view(term)[0].startswith("line 79"))
        # wheel down and Shift+PgDn come back; the bottom ends the scrolled view
        await wheel(pilot, term, up=False)
        assert term.scroll_back == 11
        await pilot.press("shift+pagedown", "shift+pagedown")
        assert term.scroll_back == 0 and "lines" not in view(term)[0]
        # Esc returns without reaching the child
        await wheel(pilot, term, up=True)
        assert await wait_until(pilot, lambda: term.scroll_back == 3)
        await pilot.press("escape")
        assert term.scroll_back == 0
        # typing returns and the key still goes to the child
        await wheel(pilot, term, up=True)
        assert await wait_until(pilot, lambda: term.scroll_back == 3)
        await pilot.press("a")
        assert term.scroll_back == 0
        assert await wait_until(pilot, lambda: "got 61" in got(term))
        assert "got 1b" not in got(term)


async def test_scroll_stops_at_the_oldest_line():
    app = ScrollApp(echo_child(SHELL_LIKE))
    async with app.run_test(size=(40, 10)) as pilot:
        term = app.query_one(TerminalView).term
        assert await wait_until(pilot, lambda: "line 99" in got(term))
        term.focus()
        for _ in range(20):
            await pilot.press("shift+pageup")
            await pilot.pause(0.02)
        assert await wait_until(pilot, lambda: term.scroll_back == 91)
        assert await wait_until(pilot, lambda: view(term)[0].startswith("line 0 "))
        assert view(term)[1] == "line 1"


async def test_entering_the_alt_screen_returns_to_the_bottom():
    app = ScrollApp(echo_child(SHELL_LIKE))
    async with app.run_test(size=(40, 10)) as pilot:
        term = app.query_one(TerminalView).term
        assert await wait_until(pilot, lambda: "line 99" in got(term))
        await wheel(pilot, term, up=True)
        assert await wait_until(pilot, lambda: term.scroll_back == 3)
        term.feed(b"\x1b[?1049h")
        assert term.scroll_back == 0


async def test_no_history_source_keeps_the_live_screen():
    """An attach without scrollback support (no request_history) never answers."""
    from .test_terminal import TermApp

    app = TermApp(echo_child(SHELL_LIKE))
    async with app.run_test(size=(40, 10)) as pilot:
        term = app.query_one(TerminalView).term
        assert await wait_until(pilot, lambda: "line 99" in got(term))
        await wheel(pilot, term, up=True)
        await asyncio.sleep(0.1)
        assert term.scroll_back == 0
        assert view(term)[0] == "line 91"
