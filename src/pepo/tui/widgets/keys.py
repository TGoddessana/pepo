"""Textual key events -> bytes for the child PTY. Ported near-verbatim from the P0 S3 spike
(spikes/s3/keys.py); the table is pinned by tests/tui/test_terminal.py.

Policy
- Legacy xterm encoding by default (what Claude Code, vim, less, bash expect without negotiation).
- Shift+Enter: CSI u (ESC[13;2u) when the child pushed kitty flags, ESC[27;2;13~ when it turned on
  modifyOtherKeys, else ESC CR. ESC CR is what Claude Code's own /terminal-setup binds Shift+Enter
  to in VS Code ("\\u001b\\r", found in the 2.1.341 binary), so it is the safe default.
- Kitty flag 1 (disambiguate): Esc, Alt+x, Ctrl+x and modified Enter/Tab/Backspace go as CSI u.
- Cursor keys follow DECCKM (ESC O A vs ESC [ A).
"""

from __future__ import annotations

MOD_BITS = {"shift": 1, "alt": 2, "ctrl": 4, "super": 8, "meta": 2}

CURSOR = {"up": "A", "down": "B", "right": "C", "left": "D", "home": "H", "end": "F"}
TILDE = {
    "insert": 2,
    "delete": 3,
    "pageup": 5,
    "pagedown": 6,
    "f5": 15,
    "f6": 17,
    "f7": 18,
    "f8": 19,
    "f9": 20,
    "f10": 21,
    "f11": 23,
    "f12": 24,
}
SS3_F = {"f1": "P", "f2": "Q", "f3": "R", "f4": "S"}
# Textual names for the punctuation control keys
CTRL_PUNCT = {
    "space": 0,
    "@": 0,
    "commercial_at": 0,
    "left_square_bracket": 0x1B,
    "backslash": 0x1C,
    "right_square_bracket": 0x1D,
    "circumflex_accent": 0x1E,
    "underscore": 0x1F,
    "minus": 0x1F,
    "question_mark": 0x7F,
}
NAMED_CHAR = {
    "space": " ",
    "minus": "-",
    "underscore": "_",
    "slash": "/",
    "backslash": "\\",
    "left_square_bracket": "[",
    "right_square_bracket": "]",
    "full_stop": ".",
    "comma": ",",
    "semicolon": ";",
    "apostrophe": "'",
    "grave_accent": "`",
    "equals_sign": "=",
    "plus_sign": "+",
    "number_sign": "#",
}
FUNC_CODE = {"enter": 13, "tab": 9, "backspace": 127, "escape": 27}


def split_key(key: str) -> tuple[set[str], str]:
    parts = key.split("+")
    return set(parts[:-1]), parts[-1]


def encode_key(
    key: str,
    character: str | None,
    *,
    app_cursor: bool = False,
    kitty_flags: int = 0,
    modify_other_keys: int = 0,
) -> bytes | None:
    """Return bytes for one Textual key event, or None if we do not know it."""
    mods, base = split_key(key)
    base = {"\r": "enter", "\t": "tab", "\x7f": "backspace"}.get(
        base, base
    )  # "shift+\r" (xterm mOK)
    m = 1 + sum(MOD_BITS.get(x, 0) for x in mods)
    kitty = bool(kitty_flags & 1)

    # Textual legacy oddity: ESC DEL (Alt+Backspace) arrives as "ctrl+w"; we keep 0x17.
    if base in FUNC_CODE:
        if base == "escape" and not mods:
            return b"\x1b[27u" if kitty else b"\x1b"
        if base == "enter":
            if not mods:
                return b"\r"
            if kitty:
                return f"\x1b[13;{m}u".encode()
            if modify_other_keys:
                return f"\x1b[27;{m};13~".encode()
            if mods == {"shift"}:
                return b"\x1b\r"  # Claude Code /terminal-setup convention
            if "alt" in mods:
                return b"\x1b\r"
            if mods == {"ctrl"}:
                return b"\n"  # Ctrl+J style newline; many TUIs treat it as "insert newline"
            return b"\r"
        if base == "tab":
            if not mods:
                return b"\t"
            if mods == {"shift"}:
                return b"\x1b[Z"
            if kitty:
                return f"\x1b[9;{m}u".encode()
            return b"\x1b\t" if "alt" in mods else b"\t"
        if base == "backspace":
            if not mods:
                return b"\x7f"
            if kitty:
                return f"\x1b[127;{m}u".encode()
            if "alt" in mods:
                return b"\x1b\x7f"
            return b"\x08" if "ctrl" in mods else b"\x7f"
        if base == "escape":
            return f"\x1b[27;{m}u".encode() if kitty else b"\x1b"

    if base in CURSOR:
        c = CURSOR[base]
        if m > 1:
            return f"\x1b[1;{m}{c}".encode()
        return (f"\x1bO{c}" if app_cursor else f"\x1b[{c}").encode()
    if base in TILDE:
        n = TILDE[base]
        return (f"\x1b[{n};{m}~" if m > 1 else f"\x1b[{n}~").encode()
    if base in SS3_F:
        c = SS3_F[base]
        return (f"\x1b[1;{m}{c}" if m > 1 else f"\x1bO{c}").encode()

    # Ctrl / Alt combos on characters
    if "ctrl" in mods or "alt" in mods:
        ch = base if len(base) == 1 else NAMED_CHAR.get(base)
        if kitty and ch is not None:
            return f"\x1b[{ord(ch.lower())};{m}u".encode()
        out = b""
        if "ctrl" in mods:
            if ch is not None and ch.isalpha() and ch.isascii():
                out = bytes([ord(ch.lower()) & 0x1F])
            elif base in CTRL_PUNCT:
                out = bytes([CTRL_PUNCT[base]])
            elif ch is not None and ch in "234567":
                out = bytes([{"2": 0, "3": 27, "4": 28, "5": 29, "6": 30, "7": 31}[ch]])
            else:
                return None
        else:
            if ch is None:
                return None
            if "shift" in mods and len(ch) == 1:
                ch = ch.upper()
            out = ch.encode()
        return (b"\x1b" + out) if "alt" in mods else out

    # Plain printable (includes Korean, emoji, shifted letters)
    if character and character.isprintable():
        return character.encode("utf-8")
    if base in NAMED_CHAR:
        return NAMED_CHAR[base].encode()
    return None


def encode_paste(text: str, bracketed: bool) -> bytes:
    text = text.replace("\r\n", "\r").replace("\n", "\r")
    data = text.encode("utf-8")
    if bracketed:
        data = data.replace(b"\x1b[201~", b"")  # no early end marker inside the paste
        return b"\x1b[200~" + data + b"\x1b[201~"
    return data


# ------------------------------------------------------------------ mouse
#
# xterm ctlseqs "Mouse Tracking". Button code Cb: 0 left, 1 middle, 2 right, 3 release (legacy
# encodings), 64/65 wheel up/down, 66/67 wheel left/right; + 4 Shift, + 8 Meta (Alt), + 16 Ctrl,
# + 32 motion. Coordinates are 1-based cells. The tracking mode says which events go out:
#   9 X10: presses only, no modifiers;  1000: presses, releases, wheel;
#   1002: + motion while a button is held;  1003: + any motion.
# The encoding: 1006 SGR `CSI < Cb ; x ; y M` (release: final `m`, keeps its button),
# 1015 urxvt `CSI Cb+32 ; x ; y M`, 1005 UTF-8 coordinates, else `CSI M` + 3 bytes (each + 32,
# nothing past column/row 223).

MOUSE_PRESS, MOUSE_RELEASE, MOUSE_MOVE = "press", "release", "move"
WHEEL_BUTTONS = {"wheel_up": 64, "wheel_down": 65, "wheel_left": 66, "wheel_right": 67}


def mouse_tracking(modes: set[int] | frozenset[int]) -> int:
    """The active tracking mode (9, 1000, 1002 or 1003), 0 when off. Modes are given the way
    pyte keeps them (DEC private mode << 5). An app that turns on several gets the widest."""
    for m in (1003, 1002, 1000, 9):
        if (m << 5) in modes:
            return m
    return 0


def mouse_encoding(modes: set[int] | frozenset[int]) -> str:
    if (1006 << 5) in modes:
        return "sgr"
    if (1015 << 5) in modes:
        return "urxvt"
    if (1005 << 5) in modes:
        return "utf8"
    return "x10"


def encode_mouse(
    action: str,
    button: str | int | None,
    x: int,
    y: int,
    *,
    tracking: int,
    encoding: str = "sgr",
    shift: bool = False,
    alt: bool = False,
    ctrl: bool = False,
) -> bytes | None:
    """Bytes for one mouse event at cell (x, y), 0-based, or None when the mode does not report
    it. `button`: 0 left, 1 middle, 2 right, None (motion without a button) or a WHEEL_BUTTONS
    name (action "press")."""
    if not tracking:
        return None
    wheel = isinstance(button, str)
    if action == MOUSE_MOVE:
        if tracking == 1003 or (tracking == 1002 and button is not None):
            pass
        else:
            return None
    elif action == MOUSE_RELEASE and (tracking == 9 or wheel):
        return None
    if wheel:
        cb = WHEEL_BUTTONS[button]  # type: ignore[index]
    elif button is None:
        cb = 3
    else:
        cb = int(button) & 3
    if action == MOUSE_MOVE:
        cb += 32
    if tracking != 9:
        cb += (4 if shift else 0) + (8 if alt else 0) + (16 if ctrl else 0)
    cx, cy = max(0, x) + 1, max(0, y) + 1
    if encoding == "sgr":
        final = "m" if action == MOUSE_RELEASE else "M"
        return f"\x1b[<{cb};{cx};{cy}{final}".encode()
    if action == MOUSE_RELEASE:
        cb = (cb & ~3) | 3  # legacy encodings cannot say which button was released
    if encoding == "urxvt":
        return f"\x1b[{cb + 32};{cx};{cy}M".encode()
    if encoding == "utf8":
        if cx + 32 > 2047 or cy + 32 > 2047:
            return None
        return b"\x1b[M" + (chr(cb + 32) + chr(cx + 32) + chr(cy + 32)).encode()
    if cx + 32 > 255 or cy + 32 > 255:
        return None
    return b"\x1b[M" + bytes([cb + 32, cx + 32, cy + 32])
