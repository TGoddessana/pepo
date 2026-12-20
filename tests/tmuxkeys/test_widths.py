"""Cell widths: tmux 3.7c, Rich (how pepo draws its own UI) and pepo's VtScreen (how the terminal
widget lays out what the child prints) must agree, or rows shift inside a tmux pane."""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import uuid

import pyte
import pytest
from rich.cells import cell_len

from pepo.pty.vt import VtScreen

from .conftest import wait_for

SAMPLES = ["😀", "❤️", "❤", "👍🏽", "👨‍👩‍👧", "한", "⚠️", "🇰🇷", "🇰🇷🇯🇵", "…", "●"]


def vt_width(s: str) -> int:
    scr = VtScreen(40, 3)
    pyte.ByteStream(scr).feed(("X" + s).encode())
    return scr.cursor.x - 1


@pytest.mark.parametrize("s", SAMPLES)
def test_vt_matches_rich(s):
    assert vt_width(s) == cell_len(s)


def test_tmux_matches_rich():
    if shutil.which("tmux") is None:
        pytest.skip("tmux not installed")
    name = f"pepo-test-k-{uuid.uuid4().hex[:8]}"
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    env.update(LANG="en_US.UTF-8", LC_ALL="en_US.UTF-8")

    def tm(*a: str) -> str:
        return subprocess.run(
            ["tmux", "-L", name, *a], capture_output=True, text=True, env=env
        ).stdout.strip()

    subprocess.run(
        ["tmux", "-L", name, "-f", "/dev/null", "new", "-d", "-x", "80", "-y", "5", "sleep 60"],
        check=True,
        env=env,
    )
    sock = tm("display", "-p", "#{socket_path}")
    try:
        for s in SAMPLES:
            tm("respawn-pane", "-k", "-t", "0", f"printf 'X{s}#'; sleep 60")
            wait_for(lambda: "#" in tm("capture-pane", "-p", "-t", "0"), what=s)
            assert int(tm("display", "-p", "#{cursor_x}")) - 2 == cell_len(s), s
    finally:
        tm("kill-server")
        if os.path.basename(sock).startswith("pepo-test-k-"):
            with contextlib.suppress(OSError):
                os.unlink(sock)  # tmux leaves the socket file behind
