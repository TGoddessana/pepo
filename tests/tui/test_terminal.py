"""The inline terminal widget, fed by a local PTY (no daemon), and the S3 key table."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import struct
import subprocess
import sys
import termios

import pytest
from textual.app import App, ComposeResult

from pepo.tui.widgets.keys import encode_key, encode_paste
from pepo.tui.widgets.terminal import TerminalView, TerminalWidget


class LocalPtyAttach:
    """Same surface as pepo.client.AttachConnection, backed by a local PTY child."""

    def __init__(self, argv: list[str], cols: int, rows: int):
        master, slave = os.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        env.update(TERM="xterm-256color", LANG="en_US.UTF-8")
        self.proc = subprocess.Popen(
            argv,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
        os.close(slave)
        os.set_blocking(master, False)
        self.master = master
        self.q: asyncio.Queue[tuple[bytes, bytes] | None] = asyncio.Queue()
        self.sizes: list[tuple[int, int]] = [(cols, rows)]
        loop = asyncio.get_running_loop()
        loop.add_reader(master, self._readable)
        self.loop = loop

    def _readable(self) -> None:
        try:
            data = os.read(self.master, 16384)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if data:
            self.q.put_nowait((b"d", data))
            return
        self.loop.remove_reader(self.master)
        code = self.proc.wait()
        self.q.put_nowait((b"x", json.dumps({"exit_code": code}).encode()))

    async def read_frame(self):
        return await self.q.get()

    async def send_input(self, data: bytes) -> None:
        os.write(self.master, data)

    async def resize(self, cols: int, rows: int) -> None:
        self.sizes.append((cols, rows))
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    async def detach(self) -> None:
        try:
            self.loop.remove_reader(self.master)
        except Exception:
            pass
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        os.close(self.master)
        self.q.put_nowait(None)


SCRIPT = r"""
import sys, tty, os
sys.stdout.write("hello \x1b[31mred\x1b[0m 한글 ok\r\n")
sys.stdout.flush()
tty.setraw(0)
while True:
    b = os.read(0, 64)
    if not b or b == b"q":
        break
    os.write(1, ("got " + b.hex() + "\r\n").encode())
"""


class TermApp(App):
    def __init__(self, argv):
        super().__init__()
        self.argv = argv
        self.conns: list[LocalPtyAttach] = []

    def compose(self) -> ComposeResult:
        async def attach(tid, cols, rows):
            c = LocalPtyAttach(self.argv, cols, rows)
            self.conns.append(c)
            return c

        yield TerminalView("local", attach=attach, id="tv")


async def wait_until(pilot, fn, timeout=5.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        await pilot.pause(0.05)
        if fn():
            return True
    return False


async def test_pty_output_renders_and_keys_reach_child():
    app = TermApp([sys.executable, "-c", SCRIPT])
    async with app.run_test(size=(60, 12)) as pilot:
        view = app.query_one(TerminalView)
        term = view.term
        assert await wait_until(pilot, lambda: "hello" in "".join(term.snapshot_lines()))
        line = term.snapshot_lines()[0]
        assert line.startswith("hello red 한글 ok")
        # the red cell keeps its color as palette index 1
        assert term.screen_vt.buffer[0][6].fg in (1, "red")
        # sized to the widget, the PTY too
        assert term.size_cells == (60, 12)
        assert app.conns[0].sizes[-1] == (60, 12)
        term.focus()
        await pilot.press("a", "ctrl+c", "tab", "shift+tab", "up")
        assert await wait_until(pilot, lambda: "got 1b5b41" in "\n".join(term.snapshot_lines()))
        out = "\n".join(term.snapshot_lines())
        for hexed in ("61", "03", "09", "1b5b5a", "1b5b41"):
            assert f"got {hexed}" in out
        # the app did not see them: focus stayed in the terminal
        assert app.focused is term


async def test_child_exit_is_shown():
    app = TermApp([sys.executable, "-c", "print('bye')"])
    async with app.run_test(size=(40, 6)) as pilot:
        view = app.query_one(TerminalView)
        assert await wait_until(pilot, lambda: view.exit_code is not None)
        assert view.exit_code == 0
        assert await wait_until(
            pilot, lambda: "[process exited 0]" in "\n".join(view.term.snapshot_lines())
        )


async def test_feed_and_flush_only_dirty_rows():
    class One(App):
        def compose(self):
            yield TerminalWidget(20, 4, id="t")

    async with One().run_test(size=(20, 4)) as pilot:
        t = pilot.app.query_one(TerminalWidget)
        t.feed(b"abc\r\ndef")
        t.flush_now()
        await pilot.pause()
        assert t.snapshot_lines()[:2] == ["abc".ljust(20), "def".ljust(20)]
        t.feed(b"\x1b[?2026h" + b"\x1b[1;1Hzzz")  # inside a synchronized update
        t._flush()
        assert t._flush_handle is not None  # held, not painted
        t.feed(b"\x1b[?2026l")
        t.flush_now()
        assert t.snapshot_lines()[0].startswith("zzz")


async def test_focus_events_when_child_asked():
    sent: list[bytes] = []

    class One(App):
        def compose(self):
            yield TerminalWidget(20, 4, on_input=sent.append, id="t")

    async with One().run_test(size=(20, 4)) as pilot:
        t = pilot.app.query_one(TerminalWidget)
        t.feed(b"\x1b[?1004h")
        t.blur()
        await pilot.pause()
        t.focus()
        await pilot.pause()
        assert sent[-2:] == [b"\x1b[O", b"\x1b[I"]


# S3 key table: Textual key -> bytes
@pytest.mark.parametrize(
    "key,char,kw,expect",
    [
        ("a", "a", {}, b"a"),
        ("한", "한", {}, "한".encode()),
        ("enter", "\r", {}, b"\r"),
        ("backspace", None, {}, b"\x7f"),
        ("tab", "\t", {}, b"\t"),
        ("shift+tab", None, {}, b"\x1b[Z"),
        ("up", None, {}, b"\x1b[A"),
        ("up", None, {"app_cursor": True}, b"\x1bOA"),
        ("ctrl+up", None, {}, b"\x1b[1;5A"),
        ("home", None, {}, b"\x1b[H"),
        ("pageup", None, {}, b"\x1b[5~"),
        ("delete", None, {}, b"\x1b[3~"),
        ("f1", None, {}, b"\x1bOP"),
        ("f5", None, {}, b"\x1b[15~"),
        ("ctrl+a", None, {}, b"\x01"),
        ("ctrl+c", None, {}, b"\x03"),
        ("ctrl+q", None, {}, b"\x11"),
        ("ctrl+p", None, {}, b"\x10"),
        ("escape", None, {}, b"\x1b"),
        ("shift+enter", None, {}, b"\x1b\r"),
        ("shift+enter", None, {"kitty_flags": 1}, b"\x1b[13;2u"),
        ("shift+enter", None, {"modify_other_keys": 2}, b"\x1b[27;2;13~"),
        ("alt+b", None, {}, b"\x1bb"),
        ("ctrl+right_square_bracket", None, {}, b"\x1d"),
    ],
)
def test_key_table(key, char, kw, expect):
    assert encode_key(key, char, **kw) == expect


def test_paste_bracketed_only_when_asked():
    assert encode_paste("a\nb", False) == b"a\rb"
    assert encode_paste("a\x1b[201~b", True) == b"\x1b[200~ab\x1b[201~"


def test_fewer_rows_keep_the_top_unless_the_cursor_needs_room():
    """A tab attached while hidden draws at the 120x36 placeholder, then gets its real height.
    pyte.Screen.resize would drop 9 top rows here (the narrow snapshot's flake); xterm keeps them
    because the cursor still fits."""
    t = TerminalWidget(120, 36)
    t.feed("\r\n".join(f"line {i}" for i in range(13)).encode())
    t.resize_cells(68, 27)
    lines = t.snapshot_lines()
    assert len(lines) == 27 and lines[0].startswith("line 0") and lines[12].startswith("line 12")
    assert (t.screen_vt.cursor.x, t.screen_vt.cursor.y) == (7, 12)
    # a full screen still scrolls up just enough for the cursor, and the cursor moves with it
    t.feed(b"\r\n" + "\r\n".join(f"more {i}" for i in range(20)).encode())  # cursor on row 26
    t.resize_cells(68, 10)
    lines = t.snapshot_lines()
    assert lines[-1].startswith("more 19") and lines[0].startswith("more 10")
    assert t.screen_vt.cursor.y == 9
    t.feed(b"\r\nnext")
    assert t.snapshot_lines()[-1].startswith("next")


# ------------------------------------------------------------------ attach again, saved cursor


class ScriptedAttach:
    """An attach connection the test feeds by hand: frames in, typed bytes out."""

    def __init__(self) -> None:
        self.q: asyncio.Queue[tuple[bytes, bytes] | None] = asyncio.Queue()
        self.sent: list[bytes] = []
        self.detached = False

    async def read_frame(self):
        return await self.q.get()

    async def send_input(self, data: bytes) -> None:
        if self.detached:
            raise ConnectionResetError
        self.sent.append(data)

    async def resize(self, cols: int, rows: int) -> None: ...

    async def detach(self) -> None:
        self.detached = True


class ScriptedApp(App):
    def __init__(self, outcomes: list):
        super().__init__()
        self.outcomes = outcomes  # per attach: a ScriptedAttach, or an exception to raise
        self.attached: list[ScriptedAttach] = []

    def compose(self) -> ComposeResult:
        async def attach(tid, cols, rows):
            nxt = self.outcomes.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            self.attached.append(nxt)
            return nxt

        view = TerminalView("scripted", attach=attach, id="tv")
        view.REATTACH_EVERY_S = 0.02
        yield view


def daemon_screen(data: bytes, cols: int = 50, rows: int = 10) -> bytes:
    """What a client gets on attach: the daemon's snapshot of a terminal that printed `data`."""
    from pepo.pty.vt import VtState

    v = VtState(cols, rows, lambda b: None)
    v.feed(data)
    return v.render().encode()


async def test_attach_after_a_saved_cursor_keeps_the_lines_above_it():
    """The audit's case: the agent saved the cursor and asked before the app attached. When
    the answer comes it restores and clears from there; the lines above must stay."""
    conn = ScriptedAttach()
    app = ScriptedApp([conn])
    async with app.run_test(size=(50, 10)) as pilot:
        term = app.query_one(TerminalView).term
        asked = b"fake agent\r\n> echo fake test run\r\n\x1b7Allow Bash(echo fake test run)?\r\n 1. Yes\r\n"
        conn.q.put_nowait((b"d", daemon_screen(asked)))
        assert await wait_until(pilot, lambda: "Allow Bash" in "\n".join(term.snapshot_lines()))
        conn.q.put_nowait((b"d", b"\x1b8\x1b[JBash(echo fake test run)\r\nTurn finished.\r\n"))
        assert await wait_until(pilot, lambda: "Turn finished." in "\n".join(term.snapshot_lines()))
        assert [line.rstrip() for line in term.snapshot_lines()[:4]] == [
            "fake agent",
            "> echo fake test run",
            "Bash(echo fake test run)",
            "Turn finished.",
        ]


async def test_a_lost_daemon_connection_attaches_again_instead_of_saying_exited():
    """`pepo daemon stop` then `start`: terminals keep running in the pty host, so the tab
    waits for the daemon and attaches again. Nothing says "process exited"."""
    from pepo.client import DaemonNotRunning

    first, second = ScriptedAttach(), ScriptedAttach()
    app = ScriptedApp([first, DaemonNotRunning("down"), DaemonNotRunning("down"), second])
    async with app.run_test(size=(50, 10)) as pilot:
        view = app.query_one(TerminalView)
        term = view.term
        term.focus()
        # an agent TUI on the alt screen with bracketed paste on, as the old daemon showed it
        first.q.put_nowait(
            (b"d", daemon_screen(b"shell\r\n\x1b[?1049h\x1b[?2004hold agent screen"))
        )
        assert await wait_until(pilot, lambda: "old agent" in "\n".join(term.snapshot_lines()))
        first.q.put_nowait(None)  # the daemon stopped: no exit frame
        assert await wait_until(pilot, lambda: view.conn is second)
        assert first.detached and view.exit_code is None and not view.reconnecting
        second.q.put_nowait((b"d", daemon_screen(b"shell\r\nstill running\r\n$ ")))
        assert await wait_until(pilot, lambda: "still running" in "\n".join(term.snapshot_lines()))
        shown = "\n".join(term.snapshot_lines())
        assert "process exited" not in shown and "old agent" not in shown
        assert not term.screen_vt.alt_screen and term.snapshot_lines()[0].rstrip() == "shell"
        await pilot.press("l", "s")
        assert await wait_until(pilot, lambda: b"".join(second.sent) == b"ls")
        assert first.sent == []
        # and a real exit is still an exit
        second.q.put_nowait((b"x", json.dumps({"exit_code": 3}).encode()))
        assert await wait_until(
            pilot, lambda: "[process exited 3]" in "\n".join(term.snapshot_lines())
        )


async def test_a_terminal_the_new_daemon_does_not_have_is_over():
    from pepo.contracts.rpc import ErrorCode, RpcError

    first = ScriptedAttach()
    app = ScriptedApp([first, RpcError(ErrorCode.NOT_FOUND, "No such terminal")])
    async with app.run_test(size=(50, 10)) as pilot:
        view = app.query_one(TerminalView)
        first.q.put_nowait((b"d", b"working\r\n"))
        first.q.put_nowait(None)
        assert await wait_until(
            pilot, lambda: "[process exited None]" in "\n".join(view.term.snapshot_lines())
        )
        assert view.conn is None
