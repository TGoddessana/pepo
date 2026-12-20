from __future__ import annotations

import asyncio
import fcntl
import json
import struct
import termios
import textwrap

from pepo.client import AttachConnection
from pepo.contracts.frames import FRAME_DATA, FRAME_EXIT, encode, encode_resize, read_frame
from pepo.contracts.ids import now_ms
from pepo.pty.vt import VtState

from .conftest import PY, wait_for


def script(src: str) -> list[str]:
    return [PY, "-c", textwrap.dedent(src)]


async def create(daemon, argv, cols=80, rows=24, **kw):
    return await daemon.invoke(
        "terminal.create",
        {"argv": argv, "cwd": str(daemon.paths.home), "cols": cols, "rows": rows, **kw},
    )


class Collector:
    """Reads frames from an AttachConnection in the background."""

    def __init__(self, conn: AttachConnection):
        self.conn = conn
        self.frames: list[tuple[bytes, bytes]] = []
        self.task = asyncio.create_task(self._run())

    async def _run(self):
        while (f := await self.conn.read_frame()) is not None:
            self.frames.append(f)
            if f[0] == FRAME_EXIT:
                return

    @property
    def data(self) -> bytes:
        return b"".join(p for k, p in self.frames if k == FRAME_DATA)


def winsize(daemon, tid) -> tuple[int, int]:
    s = daemon.service("pty").sessions[tid]
    if s.fd is None:  # PEPO_PTY_HOST=1: the master lives in the pty host
        from pepo.pty import hostwire

        mgr = daemon.service("pty")
        res = hostwire.sync_call(mgr.host_socket, "list")
        info = next(x for x in res["sessions"] if x["tid"] == tid)
        return tuple(info["winsize"])
    rows, cols, _, _ = struct.unpack("HHHH", fcntl.ioctl(s.fd, termios.TIOCGWINSZ, b"\0" * 8))
    return cols, rows


async def test_echo_through_attach(daemon, server):
    t = await create(daemon, ["/bin/cat"])
    assert t.status == "running" and t.pid
    conn = await AttachConnection.open(t.id, cols=80, rows=24, socket_path=daemon.paths.socket)
    col = Collector(conn)
    await wait_for(lambda: col.frames)  # snapshot frame first
    assert col.frames[0][0] == FRAME_DATA and col.frames[0][1].startswith(b"\x1b[?2026h")
    await wait_for(lambda: daemon.service("pty").get(t.id).attached_clients == 1)
    await conn.send_input("hello 한글\r".encode())
    await wait_for(lambda: "hello 한글".encode() in col.data)
    snap = await daemon.invoke("terminal.snapshot", {"terminal_id": t.id})
    assert any("hello 한글" in line for line in snap.lines)
    await conn.detach()
    await wait_for(lambda: daemon.service("pty").get(t.id).attached_clients == 0)
    changed = daemon.events_of("terminal.changed")
    assert [e["terminal"]["attached_clients"] for e in changed][-2:] == [1, 0]
    await daemon.invoke("terminal.close", {"terminal_id": t.id})
    row = daemon.service("pty").get(t.id)
    assert row.status == "exited" and row.exit_code is not None


async def test_snapshot_restores_modes(daemon):
    t = await create(
        daemon,
        script(
            r"""
            import sys, time
            w = sys.stdout.write
            w("main screen line\r\n")
            w("\x1b[>1u\x1b[>5u\x1b[>4;2m\x1b[?2004h\x1b[?1004h\x1b[?1h")
            w("\x1b[?1049h\x1b[2;3H\x1b[2;31mALT dim red\x1b[0m")
            w("\x1b]2;my title\x07")
            sys.stdout.flush()
            time.sleep(30)
            """
        ),
    )
    mgr = daemon.service("pty")
    await wait_for(lambda: "ALT dim red" in "".join(mgr.snapshot(t.id).lines))
    snap = mgr.snapshot(t.id)
    assert snap.alt_screen is True
    assert snap.kitty_flags == 5 and snap.modify_other_keys == 2
    assert {1, 1004, 2004, 1049} <= set(snap.modes)
    assert snap.title == "my title"
    ansi = snap.ansi
    assert "\x1b[>4;2m" in ansi and "\x1b[>1u\x1b[>5u" in ansi and "\x1b[?2004h" in ansi
    assert ansi.index("main screen line") < ansi.index("\x1b[?1049h") < ansi.index("ALT dim red")
    # pyte must not read "CSI > 4;2 m" as underline (S1 bug 1); dim survives (bug 4)
    cell = mgr.sessions[t.id].vt.screen.buffer[1][2]
    assert cell.data == "A" and not cell.underscore and cell.dim and cell.fg == 1
    # a fresh client fed only `ansi` ends in the same state
    fresh = VtState(80, 24, lambda b: None)
    fresh.feed(ansi.encode())
    assert fresh.lines() == snap.lines
    assert fresh.screen.alt_screen and fresh.filter.kitty_stack == [1, 5]
    assert fresh.filter.modify_other_keys == 2
    assert fresh.screen.buffer[1][2].dim
    fresh.feed(b"\x1b[?1049l")
    assert fresh.lines()[0] == "main screen line"


async def test_two_clients_size_rule(daemon, server):
    t = await create(daemon, ["/bin/cat"], cols=80, rows=24)
    sp = daemon.paths.socket
    a = await AttachConnection.open(t.id, cols=100, rows=30, socket_path=sp)
    ca = Collector(a)
    await wait_for(lambda: winsize(daemon, t.id) == (100, 30))
    b = await AttachConnection.open(t.id, cols=90, rows=25, socket_path=sp)
    cb = Collector(b)
    await wait_for(lambda: winsize(daemon, t.id) == (90, 25))
    await a.resize(110, 31)
    await wait_for(lambda: winsize(daemon, t.id) == (110, 31))
    # a readonly watcher never drives the size
    r = await AttachConnection.open(t.id, cols=40, rows=10, readonly=True, socket_path=sp)
    cr = Collector(r)
    await asyncio.sleep(0.1)
    assert winsize(daemon, t.id) == (110, 31)
    await r.send_input(b"ignored\r")
    await a.send_input(b"typed\r")
    await wait_for(lambda: b"typed" in cr.data)
    assert b"ignored" not in cr.data
    # the sizing client leaves: the most recent remaining one applies
    await a.detach()
    await wait_for(lambda: winsize(daemon, t.id) == (90, 25))
    assert daemon.service("pty").get(t.id).cols == 90
    await b.detach()
    await r.detach()
    for c in (ca, cb, cr):
        c.task.cancel()


async def test_nudge_when_size_unchanged(daemon, server):
    t = await create(
        daemon,
        script(
            r"""
            import signal, sys, time
            n = 0
            def on(*_):
                global n
                n += 1
                sys.stdout.write(f"WINCH{n}\r\n"); sys.stdout.flush()
            signal.signal(signal.SIGWINCH, on)
            sys.stdout.write("ready\r\n"); sys.stdout.flush()
            while True: time.sleep(1)
            """
        ),
    )
    mgr = daemon.service("pty")
    await wait_for(lambda: "ready" in mgr.snapshot(t.id).lines[0])
    conn = await AttachConnection.open(t.id, cols=80, rows=24, socket_path=daemon.paths.socket)
    col = Collector(conn)
    await wait_for(lambda: b"WINCH" in col.data)
    await wait_for(lambda: winsize(daemon, t.id) == (80, 24))
    # the screen copy was not shrunk by the nudge (S1 bug 5)
    assert mgr.snapshot(t.id).lines[0] == "ready"
    await conn.detach()


async def test_daemon_answers_queries_and_strips_them(daemon, server):
    t = await create(
        daemon,
        script(
            r"""
            import os, sys, termios, tty, select, time
            tty.setraw(0)
            sys.stdout.write("go\r\n"); sys.stdout.flush()
            time.sleep(0.5)
            os.write(1, b"\x1b[c\x1b[>q\x1b[?u\x1b[6n\x1b[?2004$p\x1b]11;?\x1b\\")
            got = b""
            end = time.time() + 2
            while time.time() < end:
                r, _, _ = select.select([0], [], [], 0.2)
                if r:
                    got += os.read(0, 1024)
            os.write(1, b"GOT " + repr(got).encode() + b"\r\n")
            time.sleep(30)
            """
        ),
    )
    conn = await AttachConnection.open(t.id, cols=80, rows=24, socket_path=daemon.paths.socket)
    col = Collector(conn)
    await wait_for(lambda: b"GOT " in col.data, timeout=8)
    data = col.data
    for q in (b"\x1b[c", b"\x1b[>q", b"\x1b[?u", b"\x1b[6n", b"$p", b"\x1b]11;?"):
        assert q not in data, q
    got = data.split(b"GOT ", 1)[1].split(b"\r\n", 1)[0].decode()
    assert got.count("62;22c") == 1  # exactly one DA1 reply
    assert "pepo-term" in got and "\\x1b[?0u" in got and "R" in got and "2004;" in got
    assert "rgb:" in got
    await conn.detach()


async def test_slow_client_gets_fresh_snapshot(daemon, server):
    mgr = daemon.service("pty")
    mgr.client_queue_bytes = 8 * 1024
    t = await create(
        daemon,
        script(
            r"""
            import sys, time
            sys.stdout.write("start\r\n"); sys.stdout.flush()
            time.sleep(0.3)
            for i in range(20000):
                sys.stdout.write(f"line {i:05d} " + "x" * 60 + "\r\n")
            sys.stdout.write("END\r\n"); sys.stdout.flush()
            time.sleep(30)
            """
        ),
    )
    reader, writer = await asyncio.open_unix_connection(str(daemon.paths.socket))
    req = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "terminal.attach",
        "params": {"terminal_id": t.id, "cols": 80, "rows": 24},
    }
    writer.write(json.dumps(req).encode() + b"\n")
    await writer.drain()
    assert b'"ok": true' in await reader.readline()
    s = mgr.sessions[t.id]
    client = await wait_for(lambda: s.clients and s.clients[0])
    # do not read: the daemon must not block, and must refresh this client
    await wait_for(lambda: "END" in "".join(mgr.snapshot(t.id).lines), timeout=15)
    assert client.refreshes >= 1
    assert client.queued <= mgr.client_queue_bytes + 200_000
    vt = VtState(80, 24, lambda b: None)
    loop = asyncio.get_running_loop()
    end = loop.time() + 10
    while loop.time() < end:
        try:
            f = await asyncio.wait_for(read_frame(reader), 0.5)
        except TimeoutError:
            if vt.lines() == mgr.snapshot(t.id).lines:
                break
            continue
        assert f is not None
        if f[0] == FRAME_DATA:
            vt.feed(f[1])
    assert vt.lines() == mgr.snapshot(t.id).lines
    writer.write(encode(b"x"))
    writer.close()


async def test_exit_frame_and_row(daemon, server):
    t = await create(daemon, script("import sys,time; time.sleep(0.4); print('bye'); sys.exit(3)"))
    conn = await AttachConnection.open(t.id, cols=80, rows=24, socket_path=daemon.paths.socket)
    col = Collector(conn)
    await asyncio.wait_for(col.task, 5)
    kind, payload = col.frames[-1]
    assert kind == FRAME_EXIT and json.loads(payload) == {"exit_code": 3}
    assert b"bye" in col.data
    row = daemon.service("pty").get(t.id)
    assert row.status == "exited" and row.exit_code == 3 and row.attached_clients == 0
    # attaching to an exited terminal: final screen + exit frame
    conn2 = await AttachConnection.open(t.id, cols=80, rows=24, socket_path=daemon.paths.socket)
    col2 = Collector(conn2)
    await asyncio.wait_for(col2.task, 5)
    assert b"bye" in col2.data and col2.frames[-1][0] == FRAME_EXIT


async def test_resize_frame_and_rpc(daemon, server):
    t = await create(daemon, ["/bin/cat"])
    conn = await AttachConnection.open(t.id, cols=80, rows=24, socket_path=daemon.paths.socket)
    Collector(conn)
    conn.writer.write(encode_resize(70, 20))
    await wait_for(lambda: winsize(daemon, t.id) == (70, 20))
    await daemon.invoke("terminal.resize", {"terminal_id": t.id, "cols": 60, "rows": 15})
    assert winsize(daemon, t.id) == (60, 15)
    await conn.detach()


async def test_env_and_list(daemon):
    t = await create(
        daemon,
        ["/bin/sh", "-c", "echo T=$PEPO_TERMINAL_ID X=$TMUX S=$PEPO_SOCKET; sleep 30"],
        cols=200,
        env={"FOO": "1"},
    )
    mgr = daemon.service("pty")
    await wait_for(lambda: "T=" in mgr.snapshot(t.id).lines[0])
    line = mgr.snapshot(t.id).lines[0]
    assert f"T={t.id}" in line and "X= " in line and str(daemon.paths.socket) in line
    res = await daemon.invoke("terminal.list", {})
    assert [x.id for x in res.terminals] == [t.id]
    await daemon.invoke("terminal.send", {"terminal_id": t.id, "text": ""})


async def test_recover_marks_leftover_rows_exited(tmp_path):
    from pepo.contracts.testing import FakeDaemon

    d = FakeDaemon.open(tmp_path)
    with d.store.tx() as c:
        c.execute(
            "INSERT INTO terminals(id, title, cwd, argv, status, created_at) "
            "VALUES ('term_old', 'x', '/', '[]', 'running', ?)",
            (now_ms(),),
        )
    await d.setup_modules("pty")
    row = d.store.conn.execute("SELECT status FROM terminals WHERE id='term_old'").fetchone()
    assert row["status"] == "exited"
    res = await d.invoke("terminal.list", {"include_exited": True})
    assert res.terminals[0].status == "exited"


# ------------------------------------------------------------------ screen across a daemon restart

AGENT_APP = r"""
import os, signal, sys, time
signal.signal(signal.SIGWINCH, signal.SIG_IGN)  # never repaints: only pepo's copy counts
cols, rows = os.get_terminal_size(0)
sys.stdout.write(
    "\x1b[?1049h\x1b[H\x1b[2J"
    "\x1b[38;5;209m ▐▛███▜▌\x1b[0m   \x1b[1mClaude Code\x1b[0m v9\r\n"
    "\x1b[38;5;209m▝▜█████▛▘\x1b[0m  Haiku · 한글 모델 👍🏽🇰🇷\r\n"
    "\x1b[38;5;209m  ▘▘ ▝▝  \x1b[0m  /private/tmp/x/fix-add\r\n"
    f"\x1b[{rows - 2};1H" + "─" * cols + f"\x1b[{rows - 1};1H❯ prompt"
    f"\x1b[{rows};1H  status {cols}x{rows}\x1b[{rows - 1};9H"
)
sys.stdout.flush()
while True:
    time.sleep(1)
"""


def _session(tmp_path, cols: int, rows: int):
    from pepo.pty.session import PtySession

    return PtySession(
        "term_x",
        cols=cols,
        rows=rows,
        log_dir=tmp_path,
        on_exit=lambda s: None,
        on_clients=lambda s: None,
    )


def _state(s) -> tuple:
    scr = s.vt.screen
    return (s.vt.lines(), (scr.cursor.x, scr.cursor.y), scr.alt_screen, scr.margins)


def test_saved_screen_comes_back_as_it_was(tmp_path):
    from .test_vt import agent_screen

    for alt in (True, False):
        a = _session(tmp_path, 160, 45)
        a._output(agent_screen(160, 45, alt=alt))
        before = _state(a)
        a.save_screen()
        b = _session(tmp_path, 160, 45)
        assert b.restore_screen() == "screen"
        assert _state(b) == before and b.vt.render() == a.vt.render()
        # after a crash (no saved screen) the raw log tail gives the same screen here
        c = _session(tmp_path, 160, 45)
        assert c.restore_screen() == "log"
        assert _state(c)[:3] == before[:3]
        for s in (a, b, c):
            s._log.close()
        for f in tmp_path.iterdir():
            f.unlink()


def test_saved_screen_at_another_size_keeps_its_top(tmp_path):
    """The host reports a size other than the saved one (a daemon stopped during a nudge): the
    copy gets the new size without losing its first rows."""
    from .test_vt import agent_screen

    a = _session(tmp_path, 160, 45)
    a._output(agent_screen(160, 45, alt=True) + b"\x1b[20;1H")
    a.save_screen()
    b = _session(tmp_path, 160, 44)
    assert b.restore_screen() == "screen"
    assert b.vt.lines()[0].startswith(" ▐▛███▜▌   Claude Code")
    assert (b.vt.screen.columns, b.vt.screen.lines) == (160, 44)
    for s in (a, b):
        s._log.close()


async def test_attach_snapshot_is_drawn_at_the_client_size(daemon, server):
    """The size rule applies before the snapshot: a client attaching at another size gets a
    screen that fits it, equal to the daemon's copy (it used to get the old size's rows piled
    on its last row)."""
    t = await create(daemon, [PY, "-c", AGENT_APP], cols=160, rows=45)
    mgr = daemon.service("pty")
    await wait_for(lambda: "status 160x45" in "\n".join(mgr.snapshot(t.id).lines))
    conn = await AttachConnection.open(t.id, cols=120, rows=36, socket_path=daemon.paths.socket)
    kind, payload = await asyncio.wait_for(conn.read_frame(), 5)
    assert kind == FRAME_DATA
    client = VtState(120, 36, lambda b: None)
    client.feed(payload)
    snap = mgr.snapshot(t.id)
    assert (snap.cols, snap.rows) == (120, 36)
    assert client.lines() == snap.lines
    assert list(snap.cursor) == [client.screen.cursor.x, client.screen.cursor.y]
    assert snap.lines[-1] == "❯ prompt"  # the cursor row and the rows above it stayed
    await wait_for(lambda: winsize(daemon, t.id) == (120, 36))
    await conn.detach()


def test_a_restored_screen_at_another_size_still_rings_the_bell(tmp_path):
    """Fix A4: restore_screen made a new VtState at the saved size and lost the bell hook."""
    a = _session(tmp_path, 100, 30)
    a._output(b"hello")
    a.save_screen()
    b = _session(tmp_path, 100, 29)
    rang: list[object] = []
    b.on_bell = rang.append
    assert b.restore_screen() == "screen"
    assert b.vt.screen.on_bell is not None
    b._output(b"\x07")
    assert rang == [b]
    for s in (a, b):
        s._log.close()
