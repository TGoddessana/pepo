from __future__ import annotations

from pepo.pty.vt import QueryStripper, VtState


def test_query_stripper_handles_split_sequences():
    q = QueryStripper()
    out = q.feed(b"hello \x1b[") + q.feed(b"c world \x1b]11;") + q.feed(b"?\x1b\\ end\x1b[1m")
    assert out == b"hello  world  end\x1b[1m"
    assert q.stripped == 2
    # kitty push / modifyOtherKeys still reach clients (tmux needs them)
    assert q.feed(b"\x1b[>5u\x1b[>4;2m") == b"\x1b[>5u\x1b[>4;2m"


def test_vt_survives_private_csi_pyte_cannot_take():
    replies: list[bytes] = []
    v = VtState(40, 5, replies.append)
    v.feed(b"\x1b[?4m\x1b[?1;2s\x1b[?1;2r\x1b[?6nok")  # vim XTQMODKEYS, XTSAVE, XTRESTORE ...
    assert v.errors == 0 and v.lines()[0] == "ok"


def test_snapshot_reset_turns_modes_off():
    v = VtState(40, 5, lambda b: None)
    v.feed(b"\x1b[?2004h\x1b[?2004l\x1b[>1u\x1b[<u")
    plain = v.render()
    assert "\x1b[?2004" not in plain and "\x1b[>1u" not in plain
    reset = v.render(reset=True)
    assert "\x1b[?2004l" in reset and "\x1b[<99u" in reset and "\x1b[?1049l" in reset


# ------------------------------------------------------------------ size and restore (restart bug)

HEADER = (
    "\x1b[38;5;209m ▐▛███▜▌\x1b[0m   \x1b[1mClaude Code\x1b[0m v9\r\n"
    "\x1b[38;5;209m▝▜█████▛▘\x1b[0m  Haiku · 한글 모델 👍🏽🇰🇷\r\n"
    "\x1b[38;5;209m  ▘▘ ▝▝  \x1b[0m  /private/tmp/x/fix-add\r\n"
)


def agent_screen(cols: int, rows: int, *, alt: bool) -> bytes:
    """A header at the top, a prompt near the bottom and the cursor in it, like Claude Code."""
    out = "main screen before\x1b[?1049h" if alt else ""
    out += "\x1b[H\x1b[2J" + HEADER
    out += f"\x1b[{rows - 2};1H" + "─" * cols + f"\x1b[{rows - 1};1H❯ prompt"
    out += f"\x1b[{rows};1H  status\x1b[{rows - 1};9H"
    return out.encode()


def state(v: VtState) -> tuple:
    s = v.screen
    return (v.lines(), (s.cursor.x, s.cursor.y), s.alt_screen, s.margins, s.cursor.hidden)


def test_fewer_rows_keep_the_top_while_the_cursor_fits():
    """pyte.Screen.resize drops (old - new) rows from the top whatever the cursor; the daemon's
    copy lost an agent's header that way when a client attached at another size."""
    v = VtState(80, 30, lambda b: None)
    v.feed(b"\r\n".join(f"line {i}".encode() for i in range(10)))
    v.resize(70, 20)
    assert v.lines()[0] == "line 0" and v.lines()[9] == "line 9"
    assert (v.screen.cursor.x, v.screen.cursor.y) == (6, 9)
    # cursor on the last row: only the rows it needs go, and it moves up with the text
    v.feed(b"\x1b[20;1Hbottom")
    v.resize(70, 15)
    assert v.lines()[-1] == "bottom" and v.lines()[0] == "line 5"
    assert v.screen.cursor.y == 14
    v.feed(b"\r\nnext")
    assert v.lines()[-1] == "next"


def test_fewer_rows_under_an_alt_screen_clip_the_saved_main_screen_too():
    v = VtState(40, 10, lambda b: None)
    v.feed(b"main 0\r\nmain 1\x1b[?1049h\x1b[3;4r")  # scroll region: a resize resets it
    v.feed(b"\x1b[Halt 0\x1b[10;1Halt 9")
    v.resize(30, 6)
    assert v.lines()[0] == "" and v.lines()[-1] == "alt 9"
    assert v.screen.margins is None
    v.feed(b"\x1b[?1049l")
    assert v.lines()[:2] == ["main 0", "main 1"]
    assert (v.screen.cursor.x, v.screen.cursor.y) == (6, 1)
    # the main cursor low on the screen: the saved main rows and cursor move up together
    v = VtState(40, 10, lambda b: None)
    v.feed(b"\r\n".join(f"main {i}".encode() for i in range(9)) + b"\x1b[?1049h\x1b[Halt")
    v.resize(40, 6)
    assert v.lines()[0] == "alt"
    v.feed(b"\x1b[?1049l")
    assert v.lines() == [f"main {i}" for i in range(3, 9)]
    assert (v.screen.cursor.x, v.screen.cursor.y) == (6, 5)
    v.feed(b"!")
    assert v.lines()[-1] == "main 8!"


def test_a_saved_cursor_travels_in_the_snapshot():
    """An agent saves the cursor (ESC 7), prints a question, and later wipes it with ESC 8 +
    ESC [ J. A client that attached in between must wipe the same rows, not the whole screen."""
    v = VtState(40, 8, lambda b: None)
    v.feed(b"header\r\n> run the tests\r\n\x1b7\x1b[1mAllow Bash?\x1b[0m\r\n 1. Yes\r\n 2. No\r\n")
    late = VtState(40, 8, lambda b: None)
    late.feed(v.render().encode())
    assert late.render() == v.render()
    for screen in (v, late):
        screen.feed(b"\x1b8\x1b[JBash(echo ok)\r\nTurn finished.\r\n")
    assert late.lines()[:4] == ["header", "> run the tests", "Bash(echo ok)", "Turn finished."]
    assert late.lines() == v.lines()
    # under an alt screen: the save made before it stays below the one ?1049h makes
    v = VtState(40, 8, lambda b: None)
    v.feed(b"main one\r\nmain two\x1b7\r\nmain three\x1b[?1049h\x1b[2;3Halt\x1b7 text")
    late = VtState(40, 8, lambda b: None)
    late.feed(v.render().encode())
    assert len(late.screen.savepoints) == len(v.screen.savepoints) == 3
    assert late.render() == v.render()
    for screen in (v, late):
        screen.feed(b"\x1b8A\x1b[?1049l!\x1b8\x1b[J?")
    assert late.lines() == v.lines() and v.lines()[:2] == ["main one", "main two?"]


def test_snapshot_rebuilds_the_same_screen_at_a_non_default_size():
    for alt in (True, False):
        v = VtState(160, 45, lambda b: None)
        v.feed(agent_screen(160, 45, alt=alt))
        v.feed(b"\x1b[2;40r\x1b[44;9H")
        fresh = VtState(160, 45, lambda b: None)
        fresh.feed(v.render().encode())
        assert state(fresh) == state(v)
        assert fresh.lines()[0].startswith(" ▐▛███▜▌   Claude Code")
        assert fresh.render() == v.render()
