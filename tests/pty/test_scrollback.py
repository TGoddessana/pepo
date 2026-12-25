"""Scrollback kept by the daemon's screen copy (pepo.pty.vt.History), saved with the screen,
rebuilt from the raw log, and served on the attach stream (b"h" frames)."""

from __future__ import annotations

import asyncio
import json

import pyte

from pepo.client import AttachConnection
from pepo.contracts.frames import FRAME_DATA, FRAME_HISTORY, HISTORY_PAGE_MAX
from pepo.pty.vt import History, VtScreen, VtState, line_ansi, screen_lines
from tests.waiting import patience

from .conftest import PY, wait_for
from .test_pty import _session, create


def _numbered(n: int, start: int = 0) -> bytes:
    return b"".join(f"line {i}\r\n".encode() for i in range(start, start + n))


def _plain(text: str) -> str:
    scr = VtScreen(200, 1)
    pyte.ByteStream(scr).feed(b"\x1b[?7l" + text.encode())
    return screen_lines(scr)[0]


# ---------------------------------------------------------------------------- the ring


def test_history_ring_is_bounded_and_numbered():
    h = History(300)
    for i in range(1000):
        h.push(f"l{i}")
    assert h.total == 1000
    assert len(h) == 300 and h.first == 700
    assert h.get(0, 1000) == [f"l{i}" for i in range(700, 1000)]
    assert h.get(698, 702) == ["l700", "l701"]
    start, lines = h.page(None, 5)
    assert (start, lines) == (995, ["l995", "l996", "l997", "l998", "l999"])
    start, lines = h.page(800, 3)
    assert (start, lines) == (797, ["l797", "l798", "l799"])
    start, lines = h.page(702, 50)  # clipped at the oldest kept
    assert start == 700 and lines == ["l700", "l701"]
    # memory: never more than limit + one block of lines held
    assert h._held() < 300 + History.BLOCK
    h.clear()
    assert len(h) == 0 and h.first == 1000 and h.clears == 1
    h.push("after")
    assert h.page(None, 10) == (1000, ["after"])


def test_history_load_keeps_numbers():
    h = History(100)
    h.load([f"x{i}" for i in range(250)], 900)
    assert h.total == 900 and h.first == 800
    assert h.get(898, 900) == ["x248", "x249"]
    h.push("next")
    assert h.page(None, 2) == (899, ["x249", "next"])


def test_widget_side_counts_without_keeping():
    scr = VtScreen(20, 3, history_lines=0)
    pyte.ByteStream(scr).feed(_numbered(10))
    assert scr.history.total == 8 and len(scr.history) == 0


# ---------------------------------------------------------------------------- what scrolls off


def test_lines_leaving_the_main_screen_are_kept_with_their_colors():
    st = VtState(30, 4, lambda b: None)
    st.feed(b"\x1b[31mred\x1b[0m plain \x1b[1;38;2;1;2;3mrgb\x1b[0m\r\n")
    st.feed("한글 wide\r\n".encode())
    st.feed(_numbered(4))
    h = st.history
    assert h.total == 3
    first, second, third = h.get(0, 3)
    assert _plain(first) == "red plain rgb" and "\x1b[0;31m" in first
    assert "38;2;1;2;3" in first
    assert _plain(second) == "한글 wide"
    assert third == "line 0"


def test_alt_screen_and_scroll_regions_keep_nothing():
    st = VtState(20, 4, lambda b: None)
    st.feed(b"\x1b[?1049h" + _numbered(20) + b"\x1b[?1049l")
    assert st.history.total == 0
    # a region below a fixed header (top margin > 0) scrolls nothing away
    st.feed(b"\x1b[2;4r\x1b[4;1H" + _numbered(10) + b"\x1b[r")
    assert st.history.total == 0
    # a region that starts at the top does (xterm)
    st.feed(b"\x1b[1;3r\x1b[3;1H" + _numbered(5) + b"\x1b[r")
    assert st.history.total == 5


def test_ed3_erases_saved_lines_only():
    st = VtState(20, 3, lambda b: None)
    st.feed(_numbered(10) + b"tail")
    assert st.history.total == 8
    st.feed(b"\x1b[3J")
    assert len(st.history) == 0 and st.history.clears == 1
    assert st.lines()[-1] == "tail"  # the screen is untouched
    st.feed(b"\x1b[H\x1b[2J\x1b[3J")  # what `clear` sends
    assert st.lines() == ["", "", ""]


def test_fewer_rows_push_the_dropped_top_rows():
    st = VtState(20, 6, lambda b: None)
    st.feed(_numbered(5) + b"prompt")  # cursor on row 5
    st.resize(20, 3)
    assert st.history.get(0, 10) == ["line 0", "line 1", "line 2"]
    assert st.lines() == ["line 3", "line 4", "prompt"]


def test_line_ansi_draws_back_the_same_cells():
    scr = VtScreen(40, 2)
    stream = pyte.ByteStream(scr)
    stream.feed(b"\x1b[1;4;31mA\x1b[0m \x1b[7mrev\x1b[0m \x1b[2mdim\x1b[0m end   ")
    text = line_ansi(scr.buffer[0], 40, scr.default_char)
    copy = VtScreen(40, 1)
    pyte.ByteStream(copy).feed(text.encode())
    for x in range(40):
        assert copy.buffer[0][x] == scr.buffer[0][x], x
    assert line_ansi(scr.buffer[1], 40, scr.default_char) == ""


# ---------------------------------------------------------------------------- restart and crash


def test_history_survives_a_saved_screen(tmp_path):
    a = _session(tmp_path, 40, 5)
    a._output(_numbered(300))
    assert a.vt.history.total == 296
    a.save_screen()
    b = _session(tmp_path, 40, 5)
    assert b.restore_screen() == "screen"
    hb, ha = b.vt.history, a.vt.history
    assert (hb.total, hb.first) == (ha.total, ha.first)
    assert hb.get(0, 1000) == ha.get(0, 1000)
    assert b.vt.lines() == a.vt.lines()
    # new output continues the numbering
    b._output(b"more\r\n")
    assert hb.total == ha.total + 1
    for s in (a, b):
        s._log.close()


def test_history_rebuilt_from_the_raw_log_after_a_crash(tmp_path):
    a = _session(tmp_path, 40, 5)
    a._output(_numbered(300))
    a._log.close()  # no save_screen: the daemon died
    c = _session(tmp_path, 40, 5)
    assert c.restore_screen() == "log"
    lines = c.vt.history.get(0, 10_000)
    assert lines[-1] == "line 295"
    assert len(lines) == 296
    c._log.close()


def test_answer_frame(tmp_path):
    s = _session(tmp_path, 40, 5)
    s._output(_numbered(50))
    frame = s.history_answer({"before": None, "limit": 3})
    assert frame[:1] == FRAME_HISTORY
    d = json.loads(frame[5:])
    assert d == {
        "start": 43,
        "lines": ["line 43", "line 44", "line 45"],
        "first": 0,
        "total": 46,
        "limit": 5000,
        "clears": 0,
    }
    d = json.loads(s.history_answer({"before": 2, "limit": 10**9})[5:])
    assert d["start"] == 0 and d["lines"] == ["line 0", "line 1"]
    d = json.loads(s.history_answer({"before": "x"})[5:])  # bad request: newest page
    assert len(d["lines"]) == min(46, HISTORY_PAGE_MAX)
    s._log.close()


# ---------------------------------------------------------------------------- on the attach stream


async def test_history_over_attach_is_ordered_with_output(daemon, server):
    src = (
        "import sys, time\n"
        "for i in range(120): sys.stdout.write(f'line {i}\\r\\n')\n"
        "sys.stdout.flush()\n"
        "time.sleep(30)\n"
    )
    t = await create(daemon, [PY, "-c", src], cols=40, rows=10)
    mgr = daemon.service("pty")
    await wait_for(lambda: mgr.sessions[t.id].vt.history.total >= 111)
    conn = await AttachConnection.open(t.id, cols=40, rows=10, socket_path=daemon.paths.socket)
    kind, _ = await asyncio.wait_for(conn.read_frame(), 5)
    assert kind == FRAME_DATA
    await conn.request_history(None, 5)
    while True:
        kind, payload = await asyncio.wait_for(conn.read_frame(), 5)
        if kind == FRAME_HISTORY:
            break
    d = json.loads(payload)
    assert d["total"] == mgr.sessions[t.id].vt.history.total
    assert d["lines"] == [f"line {i}" for i in range(d["total"] - 5, d["total"])]
    await conn.request_history(d["start"], 2)
    while True:
        kind, payload = await asyncio.wait_for(conn.read_frame(), 5)
        if kind == FRAME_HISTORY:
            break
    d2 = json.loads(payload)
    assert d2["start"] == d["start"] - 2 and len(d2["lines"]) == 2
    await conn.detach()


async def test_widget_scrolls_back_through_the_daemon(daemon, server):
    """e2e: the TUI widget attached to the real pty service scrolls into lines only the daemon
    kept (printed before the attach), and keeps them in place while more output arrives."""
    from textual import events
    from textual.app import App

    from pepo.tui.widgets.terminal import TerminalView

    src = (
        "import sys, time\n"
        "for i in range(200): sys.stdout.write(f'early {i}\\r\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.readline()\n"
        "for i in range(5): sys.stdout.write(f'late {i}\\r\\n')\n"
        "sys.stdout.flush()\n"
        "time.sleep(30)\n"
    )
    t = await create(daemon, [PY, "-c", src], cols=40, rows=10)
    mgr = daemon.service("pty")
    await wait_for(lambda: mgr.sessions[t.id].vt.history.total >= 191)

    async def attach(tid, cols, rows):
        return await AttachConnection.open(
            tid, cols=cols, rows=rows, socket_path=daemon.paths.socket
        )

    class One(App):
        def compose(self):
            yield TerminalView(t.id, attach=attach)

    async with One().run_test(size=(40, 10)) as pilot:
        term = pilot.app.query_one(TerminalView).term

        async def until(pred):
            for _ in patience():
                await pilot.pause(0.02)
                if pred():
                    return True
            return False

        def rows():
            return [term.render_line(y).text.rstrip() for y in range(10)]

        assert await until(lambda: "early 199" in "\n".join(term.snapshot_lines()))
        await pilot._post_mouse_events([events.MouseScrollUp], widget=term, offset=(1, 1))
        assert await until(lambda: term.scroll_back == 3)
        top = rows()
        assert top[0].startswith("early 188") and "↑ 3 lines" in top[0]
        # more output while scrolled back: the same lines stay on screen
        await daemon.invoke("terminal.send", {"terminal_id": t.id, "text": "\r"})
        assert await until(lambda: term.scroll_back > 3)
        assert await until(lambda: rows()[1:] == top[1:])
        # far back, into lines the daemon kept from before the attach
        for _ in range(30):
            term.scroll_history(9)
        assert await until(lambda: rows()[1] == "early 1")
        term.scroll_to_bottom()
        assert "late 4" in "\n".join(rows())
