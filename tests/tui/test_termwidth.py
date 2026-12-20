"""Width probe (tui/termwidth.py): parse the cursor answer, decide the mode, the setting and env
override, configure(), the real tty path through a pty, and the doctor line."""

from __future__ import annotations

import json
import os
import pty
import select
import termios
import threading
import time

import pytest

from pepo.cli.doctor import check_glyphs
from pepo.contracts.paths import PepoPaths
from pepo.tui import glyphs, termwidth
from pepo.tui.termwidth import Decision, Measured
from tests.tui.glyphcheck import glyph_mode


@pytest.fixture(autouse=True)
def _restore_glyphs():
    with glyph_mode("unicode"):
        yield


class FakeTerminal:
    """Answers each question from a list of byte strings (None: silence)."""

    def __init__(self, answers: list[bytes | None]) -> None:
        self.answers = list(answers)
        self.asked: list[str] = []
        self.finished = False

    def ask(self, out: str, timeout: float) -> bytes:
        self.asked.append(out)
        a = self.answers.pop(0) if self.answers else None
        return a or b""

    def finish(self) -> None:
        self.finished = True


def cpr(col: int, row: int = 1) -> bytes:
    return f"\x1b[{row};{col}R".encode()


# ------------------------------------------------------------------------------------ parsing


def test_parse_cpr():
    assert termwidth.parse_cpr(b"\x1b[1;2R") == (1, 2)
    assert termwidth.parse_cpr(b"junk\x1b[12;40Rmore") == (12, 40)
    assert termwidth.parse_cpr(b"\x1b[1;2R\x1b[1;3R") == (1, 3)  # the last answer wins
    for bad in (b"", b"hello", b"\x1b[1;R", b"\x1b[;2R", b"\x1b[0;0R", b"\x1b[1;2"):
        assert termwidth.parse_cpr(bad) is None


# ------------------------------------------------------------------------------------ measure


def test_one_cell_answers_keep_unicode():
    t = FakeTerminal([cpr(2), cpr(2)])
    m = termwidth.measure(t)
    assert m == Measured(1, 1) and t.finished
    d = termwidth.decide("auto", m)
    assert d.mode == "unicode" and "1 cell" in d.reason
    assert t.asked[0] == "\x1b[H●\x1b[6n" and t.asked[1] == "\x1b[H─\x1b[6n"


def test_two_cell_dot_switches_to_ascii():
    d = termwidth.decide("auto", termwidth.measure(FakeTerminal([cpr(3), cpr(2)])))
    assert d == Decision("ascii", "measured: ● is 2 cells")


def test_two_cell_line_switches_to_ascii():
    d = termwidth.decide("auto", termwidth.measure(FakeTerminal([cpr(2), cpr(3)])))
    assert d == Decision("ascii", "measured: ─ is 2 cells")


@pytest.mark.parametrize(
    "answers",
    [[None, None], [b"garbage", b"\x1b[?62c"], [cpr(2), None], [None, cpr(2)]],
    ids=["silence", "garbage", "dot only", "line only"],
)
def test_no_usable_answer_keeps_unicode(answers):
    d = termwidth.decide("auto", termwidth.measure(FakeTerminal(answers)))
    assert d == Decision("unicode", "no answer")


def test_one_wide_answer_is_enough_even_if_the_other_is_missing():
    d = termwidth.decide("auto", termwidth.measure(FakeTerminal([cpr(3), None])))
    assert d.mode == "ascii"


def test_finish_runs_even_if_asking_raises():
    class Boom(FakeTerminal):
        def ask(self, out, timeout):
            raise OSError("tty gone")

    t = Boom([])
    with pytest.raises(OSError):
        termwidth.measure(t)
    assert t.finished
    # probe() swallows it: the app must start
    assert termwidth.probe("auto", lambda: t) == Decision("unicode", "no answer")


def test_not_a_tty_keeps_unicode_without_asking():
    assert termwidth.probe("auto", lambda: None) == Decision("unicode", "no answer")


def test_forced_values_skip_the_probe():
    def never() -> None:
        raise AssertionError("the terminal must not be asked")

    assert termwidth.probe("ascii", never, "setting") == Decision("ascii", "setting")
    assert termwidth.probe("unicode", never, "env") == Decision("unicode", "env")


# ------------------------------------------------------------------------------------ setting


def paths_with(tmp_path, content: str | None) -> PepoPaths:
    paths = PepoPaths.from_env()
    paths.ensure()
    if content is not None:
        paths.settings.write_text(content)
    return paths


def test_default_is_auto(tmp_path):
    p = paths_with(tmp_path, None)
    assert termwidth.read_setting(p, {}) == "auto"
    assert termwidth.setting_source(p, {}) == "default"


@pytest.mark.parametrize("value", ["ascii", "unicode", "auto", "ASCII"])
def test_settings_json_key(tmp_path, value):
    p = paths_with(tmp_path, json.dumps({"glyphs": value}))
    assert termwidth.read_setting(p, {}) == value.lower()


@pytest.mark.parametrize("content", ['{"glyphs": "wide"}', '{"glyphs": 3}', "not json", "[]"])
def test_bad_setting_means_auto(tmp_path, content):
    assert termwidth.read_setting(paths_with(tmp_path, content), {}) == "auto"


def test_env_beats_the_setting(tmp_path):
    p = paths_with(tmp_path, json.dumps({"glyphs": "ascii"}))
    assert termwidth.read_setting(p, {"PEPO_GLYPHS": "unicode"}) == "unicode"
    assert termwidth.setting_source(p, {"PEPO_GLYPHS": "unicode"}) == "env"
    assert termwidth.setting_source(p, {}) == "setting"
    # a junk env value does not hide the setting
    assert termwidth.read_setting(p, {"PEPO_GLYPHS": "x"}) == "ascii"


def test_configure_sets_ascii_mode_and_borders(tmp_path):
    from textual import _border

    p = paths_with(tmp_path, None)
    term = FakeTerminal([cpr(3), cpr(3)])
    d = termwidth.configure(p, {}, lambda: term)
    assert d.mode == "ascii" and glyphs.mode() == "ascii"
    assert "2 cells" in glyphs.reason()
    assert _border.BORDER_CHARS["round"] == _border.BORDER_CHARS["ascii"]


def test_configure_unicode_leaves_borders(tmp_path):
    from textual import _border

    d = termwidth.configure(paths_with(tmp_path, None), {}, lambda: FakeTerminal([cpr(2)] * 2))
    assert d.mode == "unicode" and glyphs.mode() == "unicode"
    assert _border.BORDER_CHARS["round"][0][0] == "╭"


def test_configure_env_forces_without_a_terminal(tmp_path):
    def never() -> None:
        raise AssertionError("asked")

    d = termwidth.configure(paths_with(tmp_path, None), {"PEPO_GLYPHS": "ascii"}, never)
    assert (d.mode, d.reason) == ("ascii", "env") and glyphs.reason() == "env"


# ------------------------------------------------------------------------------------ real tty


def _modes(fd: int) -> list:
    """tcgetattr without PENDIN, a flag the kernel sets itself after a change of line mode."""
    a = termios.tcgetattr(fd)
    a[3] &= ~getattr(termios, "PENDIN", 0)
    return a


def _terminal_emulator(
    master: int, wide: bool, seen: list[bytes], stop: threading.Event
) -> threading.Thread:
    """Plays the terminal on the pty master: answers every ESC[6n with the cursor position after
    the last printed glyph."""

    def run() -> None:
        glyph_cells = 2 if wide else 1
        pending = b""
        while not stop.is_set():
            if not select.select([master], [], [], 0.05)[0]:
                continue
            try:
                chunk = os.read(master, 256)
            except OSError:
                return
            seen.append(chunk)
            pending += chunk
            while b"\x1b[6n" in pending:
                before, _, pending = pending.partition(b"\x1b[6n")
                has_glyph = any(ch in before.decode(errors="ignore") for ch in "●─")
                os.write(master, f"\x1b[1;{1 + (glyph_cells if has_glyph else 0)}R".encode())

    th = threading.Thread(target=run, daemon=True)
    th.start()
    return th


@pytest.mark.parametrize("wide", [False, True])
def test_real_tty_through_a_pty(wide):
    master, slave = pty.openpty()
    try:
        before = _modes(slave)
        seen: list[bytes] = []
        stop = threading.Event()
        th = _terminal_emulator(master, wide, seen, stop)
        term = termwidth.TtyTerminal(slave, slave)
        m = termwidth.measure(term)
        time.sleep(0.1)  # the emulator has read the closing bytes
        stop.set()
        th.join(1)
        assert (m.dot, m.line) == ((2, 2) if wide else (1, 1))
        assert _modes(slave) == before  # the tty is as it was
        assert not select.select([slave], [], [], 0.05)[0]  # nothing is left for Textual to read
        out = b"".join(seen)
        assert out.startswith(b"\x1b[?1049h") and out.rstrip().endswith(b"\x1b[?1049l")
    finally:
        os.close(master)
        os.close(slave)


def test_real_tty_with_a_silent_terminal_is_fast():
    master, slave = pty.openpty()
    try:
        t0 = time.monotonic()
        term = termwidth.TtyTerminal(slave, slave)
        m = termwidth.measure(term)
        assert not m.answered and time.monotonic() - t0 < 1.0
        assert termwidth.decide("auto", m) == Decision("unicode", "no answer")
    finally:
        os.close(master)
        os.close(slave)


# ------------------------------------------------------------------------------------ doctor


def test_doctor_lines(tmp_path):
    p = paths_with(tmp_path, None)
    one = check_glyphs({}, p, lambda: FakeTerminal([cpr(2), cpr(2)]))
    assert one["line"] == "Glyphs: unicode (● and ─ measured 1 cell)"
    two = check_glyphs({}, p, lambda: FakeTerminal([cpr(3), cpr(2)]))
    assert two["line"] == "Glyphs: ascii (● is 2 cells)" and two["mode"] == "ascii"
    none = check_glyphs({}, p, lambda: FakeTerminal([None, None]))
    assert none["line"] == "Glyphs: unicode (no answer from the terminal)"
    forced = check_glyphs({"PEPO_GLYPHS": "ascii"}, p, lambda: None)
    assert forced["line"] == "Glyphs: ascii (env PEPO_GLYPHS)"
    assert "PEPO_GLYPHS" in forced["hint"] and "tmux" in forced["hint"]
    q = paths_with(tmp_path, json.dumps({"glyphs": "ascii"}))
    assert check_glyphs({}, q, lambda: None)["line"] == "Glyphs: ascii (setting)"


def test_doctor_is_read_only_and_leaves_glyph_mode_alone(tmp_path):
    p = paths_with(tmp_path, None)
    check_glyphs({}, p, lambda: FakeTerminal([cpr(3), cpr(3)]))
    assert glyphs.mode() == "unicode"  # doctor reports, it does not switch the process
    assert not p.settings.exists()


def test_doctor_prints_the_line(capsys, monkeypatch):
    from pepo.cli import doctor

    monkeypatch.setenv("PEPO_GLYPHS", "ascii")
    # run inside the user's tmux, collect() would read their real tmux server
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(doctor, "check_daemon", lambda: doctor.Check("daemon", "ok", "x", "x", ""))
    doctor._doctor(type("A", (), {"undo_old_layout": False, "json": False, "yes": False})())
    out = capsys.readouterr().out
    assert "Glyphs: ascii (env PEPO_GLYPHS)" in out and "hint:" in out


def test_a_failed_start_puts_the_tty_back():
    # the tty is raw before the first write: if that write fails, the user's line mode must not
    # stay raw (Textual would save raw as "before" and leave the shell in it at exit)
    master, slave = pty.openpty()
    r, w = os.pipe()
    try:
        before = _modes(slave)
        with pytest.raises(OSError):
            termwidth.TtyTerminal(slave, r)  # writing to a pipe's read end fails
        assert _modes(slave) == before
    finally:
        for fd in (master, slave, r, w):
            os.close(fd)
