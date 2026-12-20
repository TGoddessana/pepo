"""Runs inside a tmux pane in tmuxkeys tests: the real PepoApp (FakeClient demo data, no daemon)
with its terminal tab "t-round" attached to a local PTY running child_logger.py.

Writes <out>/ready once the tab is open and focused, <out>/state.json on request (prefix keys
the tests check), <out>/exit when the app returns. `--copy TEXT` copies TEXT with OSC 52 once
ready (or when <out>/copy appears). pepo_argv points at fake_attach.py so Ctrl+] a (suspend + attach) can be tested.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import struct
import subprocess
import sys
import termios
from pathlib import Path

from pepo.tui.app import PepoApp
from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient, demo_data
from pepo.tui.widgets.sidebar import Sidebar

HERE = Path(__file__).resolve().parent


class LocalPtyAttach:
    """pepo.client.AttachConnection surface over a local PTY child."""

    def __init__(self, argv: list[str], cols: int, rows: int):
        master, slave = os.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        env["TERM"] = "xterm-256color"
        self.proc = subprocess.Popen(
            argv,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=env,
            start_new_session=True,
            # make the PTY the child's controlling tty, so resizes send it SIGWINCH
            preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),
        )
        os.close(slave)
        os.set_blocking(master, False)
        self.master = master
        self.q: asyncio.Queue = asyncio.Queue()
        self.loop = asyncio.get_running_loop()
        self.loop.add_reader(master, self._readable)

    def _readable(self) -> None:
        try:
            data = os.read(self.master, 16384)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if data:
            self.q.put_nowait((b"d", data))
        else:
            self.loop.remove_reader(self.master)
            self.q.put_nowait((b"x", json.dumps({"exit_code": self.proc.wait()}).encode()))

    async def read_frame(self):
        return await self.q.get()

    async def send_input(self, data: bytes) -> None:
        os.write(self.master, data)

    async def resize(self, cols: int, rows: int) -> None:
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    async def detach(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()


class LabApp(PepoApp):
    def __init__(self, out: Path, child_mode: str, copy: str | None, **kw):
        self.out = out
        self.child_mode = child_mode
        self.copy = copy
        self._demo = FakeAttachFactory()
        super().__init__(
            client=FakeClient(demo_data(), now_ms=DEMO_NOW),
            now=lambda: DEMO_NOW,
            attach=self._attach,
            start_daemon=False,
            pepo_argv=[sys.executable, str(HERE / "fake_attach.py"), str(out)],
        )

    async def _attach(self, terminal_id: str, cols: int, rows: int):
        if terminal_id != "t-round":  # other tabs: a static demo screen
            return await self._demo(terminal_id, cols, rows)
        argv = [
            sys.executable,
            str(HERE / "child_logger.py"),
            "--mode",
            self.child_mode,
            "--log",
            str(self.out / "child.log"),
            "--sizes",
            str(self.out / "sizes.log"),
        ]
        return LocalPtyAttach(argv, cols, rows)

    async def on_ready(self) -> None:
        await self.loaded.wait()
        await self.open_terminal("t-round")
        for _ in range(200):
            await asyncio.sleep(0.02)
            view = self._lab_view()
            if view is not None and "READY>" in "\n".join(view.term.snapshot_lines()):
                break
        if self.copy:
            self.copy_to_clipboard(self.copy)
        self._lab_state()
        self.set_interval(0.1, self._lab_state)
        (self.out / "ready").write_text("1")

    def _lab_view(self):
        from pepo.tui.widgets.tabs import TabArea
        from pepo.tui.widgets.terminal import TerminalView

        area = self.query(TabArea).first() if self.query(TabArea) else None
        view = area.active_view() if area is not None else None
        return view if isinstance(view, TerminalView) else None

    def _lab_state(self) -> None:
        req = self.out / "copy"
        if req.exists():  # a test asks for an OSC 52 copy (Textual's copy_to_clipboard)
            text = req.read_text()
            req.unlink()
            self.copy_to_clipboard(text)
        view = self._lab_view()
        sb = self.query(Sidebar).first() if self.query(Sidebar) else None
        state = {
            "sidebar_hidden": bool(sb is not None and sb.has_class("-hidden")),
            "focused": type(self.focused).__name__ if self.focused else None,
            "cursor": list(self.cursor_position),
            "term_origin": list(view.term.content_region.offset) if view else None,
            "term_cursor": [view.term.screen_vt.cursor.x, view.term.screen_vt.cursor.y]
            if view
            else None,
            "lines": view.term.snapshot_lines()[:3] if view else [],
        }
        tmp = self.out / "state.json.tmp"
        tmp.write_text(json.dumps(state))
        tmp.replace(self.out / "state.json")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--child-mode", default="legacy")
    ap.add_argument("--copy")
    a = ap.parse_args()
    out = Path(a.out)
    LabApp(out, a.child_mode, a.copy).run()
    (out / "exit").write_text("1")
    return 0


if __name__ == "__main__":
    sys.exit(main())
