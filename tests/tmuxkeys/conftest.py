"""Lane K: the real pepo app inside a throwaway tmux server, checking the bytes the program in
the pepo terminal widget receives.

Every test gets its own `tmux -L pepo-test-k-<random> -f <conf>` server (never the user's; TMUX
is stripped from every environment) and kills only that server. Skipped when tmux is missing.
Two input paths:
- `lab.keys(...)`: `tmux send-keys` (tmux -> app),
- `lab.client()`: a tmux client in a pexpect PTY that plays the outer terminal; tests write the
  raw bytes a terminal would send (outer terminal -> tmux -> app) and read what tmux writes back.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
TERMINAL = "TerminalWidget"  # the focused widget's class in pane_app.py's state.json

# PEPO_SLOW=1 runs the slow ones too (outer-terminal client, suspend, SIGTERM, resize)
slow = pytest.mark.skipif(not os.environ.get("PEPO_SLOW"), reason="slow tmux test: PEPO_SLOW=1")


def wait_for(pred, timeout: float = 10.0, step: float = 0.02, what: str = ""):
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        last = pred()
        if last:
            return last
        time.sleep(step)
    what = what() if callable(what) else what
    raise AssertionError(f"timed out waiting for {what or pred} (last={last!r})")


def tmux_version() -> tuple[int, int]:
    """(major, minor) of the tmux on PATH: `tmux 3.8a` is (3, 8); `tmux next-3.9` is (3, 9)."""
    out = subprocess.run(["tmux", "-V"], capture_output=True, text=True).stdout
    m = re.search(r"(\d+)\.(\d+)", out)
    return (int(m[1]), int(m[2])) if m else (0, 0)


class OuterClient:
    """`tmux attach` in a PTY we own: the outer terminal. A thread keeps reading its output."""

    def __init__(self, lab: Lab, term: str = "xterm-256color", rows: int = 40, cols: int = 160):
        import pexpect

        env = dict(lab.env)
        env["TERM"] = term
        self.proc = pexpect.spawn(
            "tmux", [*lab.base, "attach", "-t", "lab"], env=env, dimensions=(rows, cols)
        )
        self.out = bytearray()
        self._stop = False
        self._size = (rows, cols)
        self._answered: dict[bytes, int] = {}
        # tmux 3.8 asks its questions again after the first answers (and asks more of them), and
        # holds a lone ESC ~500 ms while any is unanswered ("increasing delay (active query)"):
        # from 3.8 on the pump answers every question as it arrives
        self._live = tmux_version() >= (3, 8)
        self._last_answer = time.monotonic()
        self._t = threading.Thread(target=self._pump, daemon=True)
        self._t.start()
        # answer tmux's start-up queries (DA1, DA2, XTVERSION, OSC 10/11) like a terminal does:
        # while they are unanswered tmux holds a lone ESC ~500 ms (measured), after them
        # escape-time applies
        wait_for(lambda: b"\x1b[c" in self.out, what="tmux DA query")
        if self._live:
            # the pump answers; let the later rounds of questions settle too. A slow runner is
            # late with them, and an answer that arrives right after a lone ESC is read with it.
            wait_for(
                lambda: time.monotonic() - self._last_answer > 1.0, timeout=30, what="quiet tmux"
            )
        else:
            self.send(
                b"\x1b[?62;22c\x1b[>1;10;0c\x1bP>|fake-outer 1.0\x1b\\"
                b"\x1b]10;rgb:ffff/ffff/ffff\x1b\\\x1b]11;rgb:0000/0000/0000\x1b\\"
            )

    def _answers(self) -> dict[bytes, bytes]:
        """Query -> what a terminal answers. A terminal that is 160 columns by 40 rows."""
        rows, cols = self._size
        return {
            b"\x1b[c": b"\x1b[?62;22c",
            b"\x1b[>c": b"\x1b[>1;10;0c",
            b"\x1b[>q": b"\x1bP>|fake-outer 1.0\x1b\\",
            b"\x1b]10;?\x1b\\": b"\x1b]10;rgb:ffff/ffff/ffff\x1b\\",
            b"\x1b]11;?\x1b\\": b"\x1b]11;rgb:0000/0000/0000\x1b\\",
            b"\x1b[?996n": b"\x1b[?997;1n",  # colour scheme: dark
            b"\x1b[?2026$p": b"\x1b[?2026;2$y",  # synchronized output: supported, off
            b"\x1b[18t": f"\x1b[8;{rows};{cols}t".encode(),  # text area, cells
            b"\x1b[14t": f"\x1b[4;{rows * 16};{cols * 8}t".encode(),  # text area, pixels
        }

    def _answer_new_queries(self) -> None:
        asked = bytes(self.out)
        for query, answer in self._answers().items():
            new = asked.count(query) - self._answered.get(query, 0)
            if new > 0:
                self._answered[query] = self._answered.get(query, 0) + new
                self.proc.send(answer * new)
                self._last_answer = time.monotonic()

    def _pump(self) -> None:
        import pexpect

        while not self._stop:
            try:
                self.out += self.proc.read_nonblocking(65536, timeout=0.05)
                if self._live:
                    self._answer_new_queries()
            except pexpect.TIMEOUT:
                continue
            except (pexpect.EOF, OSError):
                return

    def send(self, data: bytes) -> None:
        self.proc.send(data)

    def close(self) -> None:
        self._stop = True
        with contextlib.suppress(Exception):
            self.proc.terminate(force=True)


class Lab:
    def __init__(self, tmp: Path, conf: str):
        self.name = f"pepo-test-k-{uuid.uuid4().hex[:8]}"
        self.base = ["-L", self.name]
        self.tmp = tmp
        self.out = tmp / "out"
        self.out.mkdir(parents=True)
        (tmp / "tmux.conf").write_text(conf)
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        env.update(LANG="en_US.UTF-8", LC_ALL="en_US.UTF-8", PEPO_NO_NOTIFY="1")
        env["PYTHONPATH"] = os.pathsep.join(
            [str(HERE.parents[1] / "src"), env.get("PYTHONPATH", "")]
        ).rstrip(os.pathsep)
        self.env = env
        self.clients: list[OuterClient] = []
        self.socket = ""

    def tmux(self, *args: str, check: bool = True) -> str:
        r = subprocess.run(
            ["tmux", *self.base, *args], capture_output=True, text=True, env=self.env
        )
        if check and r.returncode != 0:
            raise AssertionError(f"tmux {args}: {r.stderr}")
        return r.stdout.rstrip("\n")

    def start(self, child_mode: str = "legacy", copy: str | None = None) -> None:
        cmd = [
            sys.executable,
            str(HERE / "pane_app.py"),
            "--out",
            str(self.out),
            "--child-mode",
            child_mode,
        ]
        if copy:
            cmd += ["--copy", copy]
        # the pane outlives the app (sh sleeps) so the key mode left behind can be read
        # (no 2> redirect: Textual draws on stderr)
        line = " ".join(f"'{c}'" for c in cmd) + "; sleep 600"
        subprocess.run(
            [
                "tmux",
                *self.base,
                "-f",
                str(self.tmp / "tmux.conf"),
                "new-session",
                "-d",
                "-s",
                "lab",
                "-x",
                "160",
                "-y",
                "40",
                "sh",
                "-c",
                line,
            ],
            check=True,
            env=self.env,
        )
        self.socket = self.tmux("display", "-p", "#{socket_path}")
        self.pane = self.tmux("display", "-p", "-t", "lab", "#{pane_id}")
        wait_for(lambda: (self.out / "ready").exists(), timeout=20, what=self.diag)
        if child_mode == "claude":  # the widget reports focus-in (child asked for 1004)
            wait_for(lambda: self.log().endswith(b"\x1b[I"), what="focus-in report")
        # keys sent before the terminal has the focus go to the sidebar
        wait_for(
            lambda: (self.out / "state.json").exists() and self.state()["focused"] == TERMINAL,
            timeout=20,
            what=self.diag,
        )
        (self.out / "child.log").write_bytes(b"")

    def diag(self) -> str:
        screen = self.tmux("capture-pane", "-p", "-t", "lab", check=False)
        return f"app ready; pane shows:\n{screen[-3000:]}"

    def copy_now(self, text: str) -> None:
        tmp = self.out / "copy.tmp"
        tmp.write_text(text)
        tmp.replace(self.out / "copy")

    def key_mode(self) -> str:
        return self.tmux("display", "-p", "-t", self.pane, "#{pane_key_mode}")

    def log(self) -> bytes:
        p = self.out / "child.log"
        return p.read_bytes() if p.exists() else b""

    def state(self) -> dict:
        return json.loads((self.out / "state.json").read_text())

    def keys(self, *keys: str, literal: bool = False) -> None:
        self.tmux("send-keys", "-t", self.pane, *(["-l"] if literal else []), *keys)

    def expect_child(self, data: bytes, timeout: float = 5.0) -> bytes:
        """Wait until the child's input log ends with data; return and clear the log."""
        got = wait_for(
            lambda: self.log().endswith(data) and self.log(),
            timeout,
            what=lambda: f"{data!r}; the child read {self.log()!r}, app {self.state()}",
        )
        (self.out / "child.log").write_bytes(b"")
        return got

    def client(self, **kw) -> OuterClient:
        c = OuterClient(self, **kw)
        self.clients.append(c)
        return c

    def close(self) -> None:
        for c in self.clients:
            c.close()
        subprocess.run(["tmux", *self.base, "kill-server"], capture_output=True, env=self.env)
        if self.socket and os.path.basename(self.socket).startswith("pepo-test-k-"):
            with contextlib.suppress(OSError):
                os.unlink(self.socket)


@pytest.fixture
def lab_factory(tmp_path):
    if shutil.which("tmux") is None:
        pytest.skip("tmux not installed")
    labs: list[Lab] = []

    def make(conf: str = "") -> Lab:
        lab = Lab(tmp_path / f"lab{len(labs)}", conf)
        labs.append(lab)
        return lab

    yield make
    for lab in labs:
        lab.close()
