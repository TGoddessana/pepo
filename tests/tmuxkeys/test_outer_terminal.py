"""Outer terminal -> tmux -> pepo app -> child, with a tmux client in a PTY we own playing the
outer terminal (it stands in for Ghostty; what Ghostty really sends is not checked here)."""

from __future__ import annotations

import base64
import os
import signal
import time

import pytest

from .conftest import slow, wait_for

CONF = (
    "set -s extended-keys on\n"
    "set -s extended-keys-format csi-u\n"
    "set -as terminal-features ',xterm*:extkeys'\n"
    "set -s set-clipboard on\n"
    "set -g focus-events on\n"
    "set -s escape-time 10\n"
)

pytestmark = slow


def test_outer_extended_keys_both_formats(lab_factory):
    lab = lab_factory(CONF)
    lab.start("claude")
    c = lab.client()
    # tmux asked the outer terminal for modifyOtherKeys 2 (extkeys feature)
    wait_for(lambda: b"\x1b[>4;2m" in c.out, what="tmux asks the outer terminal")
    for outer in (b"\x1b[27;2;13~", b"\x1b[13;2u"):  # Shift+Enter as xterm / csi-u
        c.send(outer)
        assert lab.expect_child(b"\x1b[13;2u") == b"\x1b[13;2u"
    # the pepo prefix in all three outer encodings, then "]" = literal Ctrl+] to the child
    for prefix in (b"\x1d", b"\x1b[93;5u", b"\x1b[27;5;93~"):
        c.send(prefix + b"]")
        assert lab.expect_child(b"\x1b[93;5u") == b"\x1b[93;5u"
    c.send("한글".encode())
    assert lab.expect_child("한글".encode()) == "한글".encode()


def test_outer_legacy_shift_enter_is_lost_without_extkeys(lab_factory):
    """Without the extkeys feature the outer terminal is never asked; a legacy terminal sends
    Shift+Enter as CR, which nobody can tell from Enter (documented limit)."""
    lab = lab_factory("set -s extended-keys on\n")
    lab.start("claude")
    c = lab.client()
    time.sleep(0.3)
    assert b"\x1b[>4;2m" not in c.out
    c.send(b"\r")
    assert lab.expect_child(b"\r") == b"\r"


def test_paste_focus_mouse_through_tmux(lab_factory):
    lab = lab_factory(CONF)
    lab.start("claude")  # child turned on bracketed paste and focus events
    c = lab.client()
    c.send(b"\x1b[200~line1\nline2\x1b[201~")
    want = b"\x1b[200~line1\rline2\x1b[201~"
    assert lab.expect_child(want) == want
    # the terminal window losing and regaining focus (tmux focus-events on) reaches the child
    # as focus reports, because Textual blurs and refocuses the focused widget
    c.send(b"\x1b[O")
    assert lab.expect_child(b"\x1b[O") == b"\x1b[O"
    c.send(b"\x1b[I")
    assert lab.expect_child(b"\x1b[I") == b"\x1b[I"
    # a mouse click on the sidebar takes focus away from the terminal widget
    c.send(b"\x1b[<0;5;10M\x1b[<0;5;10m")
    assert lab.expect_child(b"\x1b[O") == b"\x1b[O"
    wait_for(lambda: lab.state()["focused"] != "TerminalWidget", what="focus moved")


def test_esc_is_quick(lab_factory):
    lab = lab_factory(CONF)
    lab.start("legacy")
    c = lab.client()
    time.sleep(0.5)  # DA replies settled

    def fastest(key: bytes) -> float:
        lat = []
        for _ in range(8):
            t0 = time.monotonic()
            c.send(key)
            lab.expect_child(key)
            lat.append(time.monotonic() - t0)
            time.sleep(0.1)
        return min(lat)

    # What Esc costs on top of a plain letter on the same machine, so a slow runner does not
    # count. Measured: +27 ms with pepo's 30 ms wait, +94 ms with Textual's own 100 ms.
    plain, esc = fastest(b"x"), fastest(b"\x1b")
    assert esc - plain < 0.07, (plain, esc)


@pytest.mark.parametrize("clip", ["on", "external"])
def test_osc52_from_app(lab_factory, clip):
    conf = CONF.replace("set-clipboard on", f"set-clipboard {clip}")
    lab = lab_factory(conf)
    lab.start("legacy")
    c = lab.client()
    time.sleep(0.3)
    lab.copy_now("pepo-clip")
    want = b"\x1b]52;c;" + base64.b64encode(b"pepo-clip")
    if clip == "on":
        wait_for(lambda: want in c.out, what="OSC 52 at the outer terminal")
    else:
        time.sleep(0.8)
        assert want not in c.out


def test_resize_reaches_child(lab_factory):
    lab = lab_factory(CONF)
    lab.start("legacy")
    sizes = lab.out / "sizes.log"
    before = sizes.read_text().split()[-1]
    lab.tmux("resize-window", "-t", "lab", "-x", "150", "-y", "35")
    wait_for(lambda: sizes.read_text().split()[-1] != before, what="child resized")
    cols, rows = map(int, sizes.read_text().split()[-1].split("x"))
    assert (cols, rows) != tuple(map(int, before.split("x")))
    assert rows < 35 and cols < 150  # the tab area is smaller than the window


def test_suspend_resume_and_sigterm_reset_key_mode(lab_factory):
    lab = lab_factory(CONF)
    lab.start("claude")
    assert lab.key_mode() == "Ext 1"
    lab.keys("C-]", "a")  # suspend + `pepo attach` (fake_attach.py records the mode)
    wait_for(lambda: (lab.out / "suspended_mode").exists(), what="attach ran")
    assert (lab.out / "suspended_mode").read_text() == "VT10x"  # reset while suspended
    wait_for(lambda: lab.key_mode() == "Ext 1", what="re-requested after resume")
    lab.log()  # resume may report focus again
    (lab.out / "child.log").write_bytes(b"")
    lab.keys("S-Enter")
    assert lab.expect_child(b"\x1b[13;2u") == b"\x1b[13;2u"
    pid = int(lab.tmux("display", "-p", "-t", lab.pane, "#{pane_pid}"))
    app_pid = _child_pid(pid)
    os.kill(app_pid, signal.SIGTERM)
    wait_for(lambda: (lab.out / "exit").exists(), what="app exited on SIGTERM")
    wait_for(lambda: lab.key_mode() == "VT10x", what="key mode reset")


def _child_pid(pid: int) -> int:
    import subprocess

    out = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()
    assert out, "app process not found"
    return int(out[0])
