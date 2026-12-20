"""Keys through tmux into the pepo app and on to the program in its terminal widget."""

from __future__ import annotations

import pytest

from .conftest import wait_for

ON_CSIU = "set -s extended-keys on\nset -s extended-keys-format csi-u\n"
ON_XTERM = "set -s extended-keys on\nset -s extended-keys-format xterm\n"
ALWAYS_XTERM = "set -s extended-keys always\nset -s extended-keys-format xterm\n"

# tmux key -> what a legacy child (bash, vim) and a Claude-like child (kitty flags 5) receive
KEYS = [
    ("S-Enter", b"\x1b\r", b"\x1b[13;2u"),
    ("C-Enter", b"\n", b"\x1b[13;5u"),
    ("M-Enter", b"\x1b\r", b"\x1b[13;3u"),
    ("Enter", b"\r", b"\r"),
    ("Tab", b"\t", b"\t"),
    ("BTab", b"\x1b[Z", b"\x1b[Z"),
    ("C-c", b"\x03", b"\x1b[99;5u"),
    ("M-a", b"\x1ba", b"\x1b[97;3u"),
    ("S-Space", b" ", b" "),
    ("C-BSpace", b"\x08", b"\x1b[127;5u"),
]


@pytest.mark.parametrize(
    "conf", [ON_CSIU, ON_XTERM, ALWAYS_XTERM], ids=["on-csiu", "on-xterm", "always-xterm"]
)
def test_keys_reach_legacy_child(lab_factory, conf):
    lab = lab_factory(conf)
    lab.start("legacy")
    assert lab.key_mode() == "Ext 1"  # the app asked tmux for modifyOtherKeys 1
    for key, legacy, _ in KEYS:
        lab.keys(key)
        assert lab.expect_child(legacy) == legacy, key
    lab.keys("한글 ok", literal=True)
    assert lab.expect_child("한글 ok".encode()) == "한글 ok".encode()


@pytest.mark.parametrize("conf", [ON_CSIU, ON_XTERM], ids=["on-csiu", "on-xterm"])
def test_keys_reach_claude_like_child(lab_factory, conf):
    lab = lab_factory(conf)
    lab.start("claude")
    for key, _, kitty in KEYS:
        lab.keys(key)
        assert lab.expect_child(kitty) == kitty, key


def test_extended_keys_off_loses_shift_enter(lab_factory):
    """Documented limit: with extended-keys off tmux drops the request; Shift+Enter is Enter."""
    lab = lab_factory("set -s extended-keys off\n")
    lab.start("claude")
    assert lab.key_mode() == "VT10x"
    lab.keys("S-Enter")
    assert lab.expect_child(b"\r") == b"\r"


def test_prefix_keys_inside_tmux(lab_factory):
    lab = lab_factory(ON_XTERM)
    lab.start("claude")
    # Ctrl+] ] sends a literal Ctrl+] encoded for the child (kitty flags on: CSI 93;5u)
    lab.keys("C-]", "]")
    assert lab.expect_child(b"\x1b[93;5u") == b"\x1b[93;5u"
    # Ctrl+] b toggles the sidebar (Ctrl+B itself is tmux's default prefix)
    assert lab.state()["sidebar_hidden"] is False
    lab.keys("C-]", "b")
    wait_for(lambda: lab.state()["sidebar_hidden"], what="sidebar hidden")
    assert lab.log() == b""  # nothing of the prefix reached the child


def test_ime_cursor_follows_child_cursor(lab_factory):
    """The real cursor (where a host IME draws preedit) sits on the child's cursor."""
    lab = lab_factory(ON_CSIU)
    lab.start("legacy")
    st = wait_for(lambda: (s := lab.state())["term_origin"] and s, what="state")
    ox, oy = st["term_origin"]
    cx, cy = st["term_cursor"]
    assert st["lines"][0].startswith("READY> ")
    want = f"{ox + cx},{oy + cy}"
    seen: list[str] = []

    def at() -> bool:
        seen.append(lab.tmux("display", "-p", "-t", lab.pane, "#{cursor_x},#{cursor_y}"))
        return seen[-1] == want

    wait_for(at, what=lambda: f"pane cursor at {want}, seen {set(seen)}, {lab.state()}")
