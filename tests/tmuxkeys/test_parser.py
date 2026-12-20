"""PepoXTermParser and the key encoder, without tmux: every sequence tmux 3.7c sends to a pane in
modifyOtherKeys mode 1 or 2, both formats (measured with send-keys), decodes to the key Textual
names, and the widget re-encodes it for the child."""

from __future__ import annotations

import pytest
from textual.drivers.linux_driver import LinuxDriver

from pepo.tui.driver import PepoDriver, PepoXTermParser, inside_tmux, normalize_extended
from pepo.tui.widgets.keys import encode_key


def keys(data: str) -> list[tuple[str, str | None]]:
    p = PepoXTermParser()
    evs = list(p.feed(data)) + list(p.feed(""))
    return [(e.key, e.character) for e in evs if hasattr(e, "key")]


# (bytes from tmux, Textual key, child bytes legacy, child bytes with kitty flags 5)
CASES = [
    ("\x1b[13;2u", "shift+enter", b"\x1b\r", b"\x1b[13;2u"),
    ("\x1b[27;2;13~", "shift+enter", b"\x1b\r", b"\x1b[13;2u"),
    ("\x1b[13;5u", "ctrl+enter", b"\n", b"\x1b[13;5u"),
    ("\x1b[27;5;13~", "ctrl+enter", b"\n", b"\x1b[13;5u"),
    ("\x1b[27;3;13~", "alt+enter", b"\x1b\r", b"\x1b[13;3u"),
    ("\x1b\r", "alt+enter", b"\x1b\r", b"\x1b[13;3u"),
    ("\x1b[27;6;13~", "ctrl+shift+enter", b"\r", b"\x1b[13;6u"),
    ("\x1b[27;5;9~", "ctrl+tab", b"\t", b"\x1b[9;5u"),
    ("\x1b[27;2;9~", "shift+tab", b"\x1b[Z", b"\x1b[Z"),
    ("\x1b[9;2u", "shift+tab", b"\x1b[Z", b"\x1b[Z"),
    ("\x1b[Z", "shift+tab", b"\x1b[Z", b"\x1b[Z"),
    ("\x1d", "ctrl+right_square_bracket", b"\x1d", b"\x1b[93;5u"),
    ("\x1b[93;5u", "ctrl+right_square_bracket", b"\x1d", b"\x1b[93;5u"),
    ("\x1b[27;5;93~", "ctrl+right_square_bracket", b"\x1d", b"\x1b[93;5u"),
    ("\x03", "ctrl+c", b"\x03", b"\x1b[99;5u"),
    ("\x1b[99;5u", "ctrl+c", b"\x03", b"\x1b[99;5u"),
    ("\x1b[27;5;99~", "ctrl+c", b"\x03", b"\x1b[99;5u"),
    ("\x1ba", "alt+a", b"\x1ba", b"\x1b[97;3u"),
    ("\x1b[97;3u", "alt+a", b"\x1ba", b"\x1b[97;3u"),
    ("\x1b[27;3;97~", "alt+a", b"\x1ba", b"\x1b[97;3u"),
    ("\x1b[27;6;97~", "ctrl+shift+a", b"\x01", b"\x1b[97;6u"),
    ("\x1b[27;6;65~", "ctrl+shift+a", b"\x01", b"\x1b[97;6u"),
    ("\x1b[32;2u", "space", b" ", b" "),
    ("\x1b[27;2;32~", "space", b" ", b" "),
    ("\x1b[127;5u", "ctrl+backspace", b"\x08", b"\x1b[127;5u"),
    ("\x1b[27;5;127~", "ctrl+backspace", b"\x08", b"\x1b[127;5u"),
    ("\t", "tab", b"\t", b"\t"),
    ("\r", "enter", b"\r", b"\r"),
]


@pytest.mark.parametrize("seq,key,legacy,kitty", CASES, ids=[repr(c[0]) for c in CASES])
def test_tmux_sequences_decode_and_reencode(seq, key, legacy, kitty):
    got = keys(seq)
    assert [k for k, _ in got] == [key]
    k, ch = got[0]
    assert encode_key(k, ch) == legacy
    assert encode_key(k, ch, kitty_flags=5) == kitty


def test_korean_and_plain_text_untouched():
    assert keys("한") == [("한", "한")]
    assert [k for k, _ in keys("A")] == ["A"]


def test_kitty_sequences_from_a_kitty_terminal_unchanged():
    # outside tmux Textual's kitty flags 25 send text fields; those keep Textual's own decoding
    assert keys("\x1b[97;;97u") == [("a", "a")]
    assert keys("\x1b[13;2u") == [("shift+enter", None)]
    assert normalize_extended("\x1b[97;;97u") is None
    assert normalize_extended("\x1b[1;5A") is None


def test_driver_class(monkeypatch):
    from pepo.tui.app import PepoApp

    monkeypatch.delenv("TEXTUAL_DRIVER", raising=False)
    app = PepoApp(start_daemon=False)
    assert app.driver_class is PepoDriver
    assert issubclass(PepoDriver, LinuxDriver)


def test_inside_tmux():
    assert inside_tmux({"TMUX": "/tmp/x,1,0"})
    assert not inside_tmux({})
