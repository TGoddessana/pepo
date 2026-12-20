"""pyte screen with the fixes an agent TUI needs. Seeded from spikes/s3/vt.py; lane C owns it and
merges the S1 fixes (ModeTracker, snapshot render). Lane D imports VtScreen / ByteFilter from here.

VtScreen  = pyte.Screen + dim, indexed colors kept as palette indices, alt screen (1049/1047/47),
            draw() that does not drop text after VS16 / ZWJ, wide char wrap at the last column.
ByteFilter = runs before pyte on raw bytes: answers queries pyte does not know (kitty keys,
            DECRQM, XTVERSION, DA2, OSC 10/11 colors), tracks kitty / modifyOtherKeys state,
            strips DCS/APC/PM/SOS strings and private CSI that pyte would misread as SGR,
            rewrites colon SGR (38:2::r:g:b, 4:3) to the form pyte parses.
"""

from __future__ import annotations

import re
import zlib
from collections import deque, namedtuple
from collections.abc import Callable

import pyte
from pyte import modes as mo
from wcwidth import wcswidth, wcwidth

# pyte.Char has no "dim"; keep the same field order and add it at the end.
Cell = namedtuple(
    "Cell",
    [
        "data",
        "fg",
        "bg",
        "bold",
        "italics",
        "underscore",
        "strikethrough",
        "reverse",
        "blink",
        "dim",
    ],
    defaults=["default", "default", False, False, False, False, False, False, False],
)
_make_cell = Cell._make

ALT_MODES = {1049, 1047, 47}
SYNC_MODE = 2026 << 5
BRACKETED_PASTE = 2004 << 5
FOCUS_EVENTS = 1004 << 5
APP_CURSOR = 1 << 5  # DECCKM
# mouse tracking (xterm ctlseqs "Mouse Tracking"): 9 X10 press only, 1000 press+release,
# 1002 + motion while a button is held, 1003 + all motion. Encodings: 1006 SGR, 1015 urxvt,
# 1005 UTF-8, else the legacy `CSI M Cb Cx Cy` bytes.
MOUSE_X10 = 9 << 5
MOUSE_NORMAL = 1000 << 5
MOUSE_BUTTON = 1002 << 5
MOUSE_ANY = 1003 << 5
MOUSE_MODES = {MOUSE_X10, MOUSE_NORMAL, MOUSE_BUTTON, MOUSE_ANY}
MOUSE_UTF8 = 1005 << 5
MOUSE_SGR = 1006 << 5
MOUSE_URXVT = 1015 << 5

# Lines kept above the main screen. orca's default (tmp/orca/src/shared/terminal/replay/
# terminal-scrollback-policy.ts:1, DESKTOP_TERMINAL_SCROLLBACK_ROWS_DEFAULT = 5_000, also the
# headless emulator's, tmp/orca/src/main/daemon/emulation/headless-emulator.ts:98).
HISTORY_LINES = 5000


class History:
    """Lines that scrolled off the top of the main screen, oldest first, as compact ANSI text
    (line_ansi). Bounded: the oldest go first. `total` counts every line ever pushed, so a line
    has a stable number (seq) and a client can ask for a range of them; the ring holds seq
    `first` .. `total - 1`.

    Memory: full blocks of BLOCK lines are kept zlib-compressed (level 1), only the newest
    block is plain text. Measured with mixed log/color/Korean lines: ~164 bytes per line as
    Python strings, ~21 compressed (see the lane D report). At most `limit` lines are given
    out; up to BLOCK - 1 more sit in memory until their block is dropped."""

    BLOCK = 128

    __slots__ = ("_blocks", "_cache", "_tail", "clears", "limit", "total")

    def __init__(self, limit: int = HISTORY_LINES):
        self.limit = max(0, limit)
        self.total = 0
        self.clears = 0  # times ED 3 erased the lines (a client drops what it fetched)
        self._blocks: deque[bytes] = deque()  # compressed, BLOCK lines each, oldest first
        self._tail: list[str] = []
        self._cache: tuple[int, list[str]] | None = None  # (block index from first, lines)

    def _held(self) -> int:
        return len(self._blocks) * self.BLOCK + len(self._tail)

    def __len__(self) -> int:
        return min(self._held(), self.limit)

    @property
    def first(self) -> int:
        return self.total - len(self)

    def push(self, text: str) -> None:
        self.total += 1
        if not self.limit:
            return
        tail = self._tail
        tail.append(text)
        if len(tail) >= self.BLOCK:
            self._blocks.append(zlib.compress("\n".join(tail).encode(), 1))
            self._tail = []
            while len(self._blocks) * self.BLOCK > self.limit:
                self._blocks.popleft()
                self._cache = None

    def clear(self) -> None:
        self._blocks.clear()
        self._tail = []
        self._cache = None
        self.clears += 1

    def load(self, lines: list[str], total: int) -> None:
        """Replace the content (a saved screen): `lines` oldest first, the last one is seq
        `total - 1`."""
        self._blocks.clear()
        self._tail = []
        self._cache = None
        keep = lines[-self.limit :] if self.limit else []
        self.total = max(int(total), len(keep)) - len(keep)
        for line in keep:
            self.push(line)

    def _block(self, i: int) -> list[str]:
        if self._cache is not None and self._cache[0] == i:
            return self._cache[1]
        lines = zlib.decompress(self._blocks[i]).decode().split("\n")
        self._cache = (i, lines)
        return lines

    def get(self, start: int, end: int) -> list[str]:
        """Lines seq start .. end-1, clipped to what is kept."""
        held_first = self.total - self._held()
        a = max(start, self.first) - held_first
        b = min(end, self.total) - held_first
        out: list[str] = []
        nb = len(self._blocks) * self.BLOCK
        i = a
        while i < b:
            if i >= nb:
                out.extend(self._tail[i - nb : b - nb])
                break
            bi, off = divmod(i, self.BLOCK)
            chunk = self._block(bi)[off : off + (b - i)]
            out.extend(chunk)
            i += len(chunk)
        return out

    def page(self, before: int | None, limit: int) -> tuple[int, list[str]]:
        """Up to `limit` lines ending just before seq `before` (None: the newest).
        Returns (seq of the first line returned, lines)."""
        end = self.total if before is None else max(self.first, min(int(before), self.total))
        start = max(self.first, end - max(0, int(limit)))
        return start, self.get(start, end)


_WIDTH: dict[str, int] = {}


def char_width(ch: str) -> int:
    w = _WIDTH.get(ch)
    if w is None:
        w = wcwidth(ch)
        _WIDTH[ch] = w
    return w


class VtScreen(pyte.Screen):
    """`history_lines` = how many scrolled-off lines to keep (0: only count them, which is what
    the TUI widget needs: the daemon keeps the lines, the widget asks for them by seq)."""

    def __init__(
        self,
        columns: int,
        lines: int,
        reply: Callable[[str], None] | None = None,
        history_lines: int = 0,
    ):
        self._reply = reply
        self._alt_saved = None
        self._alt_main_cursor: tuple[int, int] | None = None
        # saved cursors (DECSC) made before the alt screen was entered, and whether ?1049h
        # pushed one of its own: a snapshot replays them on the right side of ?1049h
        self._alt_savepoints = (0, 0)
        self._join_next = False
        self.history = History(history_lines)
        self.on_bell: Callable[[], None] | None = (
            None  # v2.9: Settings > Notifications > Terminal bell
        )
        super().__init__(columns, lines)

    def bell(self, *args) -> None:  # type: ignore[override]
        """BEL outside a string sequence (pyte hands OSC terminators to the string, not here)."""
        if self.on_bell is not None:
            self.on_bell()

    # ----------------------------------------------------------- cells and replies
    @property
    def default_char(self):  # type: ignore[override]
        return Cell(" ", reverse=mo.DECSCNM in self.mode)

    def reset(self) -> None:
        super().reset()
        self.cursor.attrs = self.default_char
        self._alt_saved = None
        self._alt_main_cursor = None
        self._alt_savepoints = (0, 0)
        self._join_next = False

    def write_process_input(self, data: str) -> None:
        if self._reply:
            self._reply(data)

    def report_device_attributes(self, mode: int = 0, **kwargs) -> None:
        # pyte answers "CSI > c" (DA2) as if it were DA1; ByteFilter handles DA2 itself.
        if mode == 0 and not kwargs.get("private"):
            self.write_process_input("\x1b[?62;22c")  # VT220 with ANSI color

    @property
    def alt_screen(self) -> bool:
        return self._alt_saved is not None

    # ----------------------------------------------------------- scrollback
    def _push_history(self, row) -> None:
        h = self.history
        if h.limit:
            h.push(line_ansi(row, self.columns, self.default_char))
        else:
            h.total += 1

    def index(self) -> None:
        # A line leaves the top of the main screen: keep it, as xterm does only when the scroll
        # region starts at the top row (a region below a fixed header scrolls nothing away).
        # The alt screen has no scrollback.
        if self._alt_saved is None:
            top, bottom = self.margins or (0, self.lines - 1)
            if top == 0 and self.cursor.y == bottom:
                self._push_history(self.buffer[0])
        super().index()

    def erase_in_display(self, how: int = 0, *args, **kwargs) -> None:
        # ED 3 erases the saved lines only (xterm ctlseqs "Erase Saved Lines"; `clear` sends
        # `CSI H CSI 2 J CSI 3 J`). pyte treats 3 like 2, clearing the screen too.
        if how == 3:
            if self._alt_saved is None:
                self.history.clear()
            return
        super().erase_in_display(how, *args, **kwargs)

    # ----------------------------------------------------------- size
    def resize(self, lines: int | None = None, columns: int | None = None) -> None:
        """pyte.Screen.resize, with fewer rows handled the way xterm does (shrink_rows) and the
        main buffer saved under an alt screen clipped too."""
        lines = lines or self.lines
        columns = columns or self.columns
        if (lines, columns) == (self.lines, self.columns):
            return
        if lines < self.lines:
            shrink_rows(self, lines)
        if columns < self.columns and self._alt_saved is not None:
            for line in self._alt_saved.values():
                for x in range(columns, self.columns):
                    line.pop(x, None)
        super().resize(lines, columns)
        self.set_margins()  # pyte skips this when shrink_rows already set the row count

    # ----------------------------------------------------------- modes
    def set_mode(self, *modes: int, **kwargs) -> None:
        if kwargs.get("private"):
            modes = tuple(m for m in modes if m != 3)  # DECCOLM would resize us to 132 cols
            if any(m in ALT_MODES for m in modes) and self._alt_saved is None:
                self._alt_main_cursor = (self.cursor.x, self.cursor.y)
                self._alt_savepoints = (len(self.savepoints), int(1049 in modes))
                if 1049 in modes:
                    self.save_cursor()
                self._alt_saved = self.buffer
                self.buffer = type(self.buffer)(self.buffer.default_factory)
                self.dirty.update(range(self.lines))
        super().set_mode(*modes, **kwargs)

    def reset_mode(self, *modes: int, **kwargs) -> None:
        if kwargs.get("private"):
            modes = tuple(m for m in modes if m != 3)
            if any(m in ALT_MODES for m in modes) and self._alt_saved is not None:
                self.buffer = self._alt_saved
                self._alt_saved = None
                self._alt_main_cursor = None
                if 1049 in modes:
                    self.restore_cursor()
                self.dirty.update(range(self.lines))
        super().reset_mode(*modes, **kwargs)

    # ----------------------------------------------------------- SGR
    def select_graphic_rendition(self, *attrs: int, **kwargs) -> None:
        if kwargs.get("private"):
            return  # "CSI ? ... m" is not SGR
        a = list(attrs) or [0]
        cur = self.cursor.attrs
        rep: dict = {}
        i, n = 0, len(a)
        while i < n:
            p = a[i]
            i += 1
            if p == 0:
                rep = dict(
                    fg="default",
                    bg="default",
                    bold=False,
                    italics=False,
                    underscore=False,
                    strikethrough=False,
                    reverse=False,
                    blink=False,
                    dim=False,
                )
            elif p == 1:
                rep["bold"] = True
            elif p == 2:
                rep["dim"] = True
            elif p == 3:
                rep["italics"] = True
            elif p in (4, 21):
                rep["underscore"] = True
            elif p in (5, 6):
                rep["blink"] = True
            elif p == 7:
                rep["reverse"] = True
            elif p == 9:
                rep["strikethrough"] = True
            elif p == 22:
                rep["bold"] = rep["dim"] = False
            elif p == 23:
                rep["italics"] = False
            elif p == 24:
                rep["underscore"] = False
            elif p == 25:
                rep["blink"] = False
            elif p == 27:
                rep["reverse"] = False
            elif p == 29:
                rep["strikethrough"] = False
            elif 30 <= p <= 37:
                rep["fg"] = p - 30
            elif p == 39:
                rep["fg"] = "default"
            elif 40 <= p <= 47:
                rep["bg"] = p - 40
            elif p == 49:
                rep["bg"] = "default"
            elif 90 <= p <= 97:
                rep["fg"] = p - 90 + 8
            elif 100 <= p <= 107:
                rep["bg"] = p - 100 + 8
            elif p in (38, 48, 58) and i < n:
                kind = a[i]
                color = None
                if kind == 5 and i + 1 < n:
                    color = a[i + 1]
                    i += 2
                elif kind == 2 and i + 3 < n:
                    r, g, b = a[i + 1 : i + 4]
                    color = (r & 255, g & 255, b & 255)
                    i += 4
                else:
                    i += 1
                if color is not None and p != 58:  # 58 = underline color, ignored
                    rep["fg" if p == 38 else "bg"] = color
        self.cursor.attrs = cur._replace(**rep)

    # ----------------------------------------------------------- drawing
    def draw(self, data: str) -> None:
        data = data.translate(self.g1_charset if self.charset else self.g0_charset)
        cursor = self.cursor
        columns = self.columns
        rest = tuple(cursor.attrs[1:])
        autowrap = mo.DECAWM in self.mode
        insert = mo.IRM in self.mode
        line = self.buffer[cursor.y]
        for ch in data:
            w = 1 if " " <= ch <= "~" else char_width(ch)
            if w <= 0 or self._join_next or (ch >= "\U0001f1e6" and _glues(ch, line, cursor.x)):
                # Zero width (combining mark, VS16, ZWJ) or the emoji after a ZWJ: glue to the
                # previous cell. pyte stops drawing the whole run here and loses the text after it.
                self._join_next = ch == "‍"
                px = cursor.x - 1
                if px >= 0 and line[px].data == "" and px > 0:
                    px -= 1
                if px >= 0 and w >= 0:
                    prev = line[px]
                    if prev.data:
                        joined = prev.data + ch
                        line[px] = prev._replace(data=joined)
                        # "❤" + VS16 is drawn 2 wide by modern terminals (and by wcswidth/Rich)
                        if (
                            ch == "️"
                            and px == cursor.x - 1
                            and wcswidth(joined) == 2
                            and cursor.x < columns
                        ):
                            line[cursor.x] = _make_cell(("",) + rest)
                            cursor.x += 1
                continue
            if cursor.x + w > columns:
                if autowrap:
                    self.dirty.add(cursor.y)
                    self.carriage_return()
                    self.linefeed()
                    line = self.buffer[cursor.y]
                else:
                    cursor.x = max(0, columns - w)
            if insert:
                self.insert_characters(w)
            x = cursor.x
            line[x] = _make_cell((ch,) + rest)
            if w == 2:
                if x + 1 < columns:
                    line[x + 1] = _make_cell(("",) + rest)
            cursor.x = x + w
        self.dirty.add(cursor.y)


def _keep_rows(buf, drop: int, rows: int) -> None:
    kept = {y - drop: buf[y] for y in list(buf) if drop <= y < drop + rows}
    buf.clear()
    buf.update(kept)


def shrink_rows(scr: VtScreen, rows: int) -> None:
    """Fewer rows, the way xterm does it: drop only the top rows the cursor needs to stay on
    screen. pyte.Screen.resize always drops (old - new) rows from the top and leaves the cursor
    where it was, so a screen that got smaller for a moment (a tab attached at the 120x36
    placeholder, then sized) lost its first lines, the header of an agent TUI that does not
    repaint them. Under an alt screen the saved main buffer is clipped the same way around the
    cursor it had when the alt screen was entered."""
    if rows >= scr.lines:
        return
    drop = max(0, scr.cursor.y - (rows - 1))
    if scr._alt_saved is None:
        for y in range(drop):  # xterm keeps them in the scrollback
            scr._push_history(scr.buffer[y])
    _keep_rows(scr.buffer, drop, rows)
    scr.cursor.y -= drop
    main_drop = drop
    if scr._alt_saved is not None:
        mx, my = scr._alt_main_cursor or (0, 0)
        main_drop = max(0, my - (rows - 1))
        for y in range(main_drop):
            scr._push_history(scr._alt_saved[y])
        _keep_rows(scr._alt_saved, main_drop, rows)
        scr._alt_main_cursor = (mx, my - main_drop)
    for sp in scr.savepoints:  # saved cursors (DECSC, ?1049h) move with the main screen's text
        sp.cursor.y = max(0, sp.cursor.y - main_drop)
    scr.lines = rows
    scr.dirty.update(range(rows))


def _glues(ch: str, line, x: int) -> bool:
    """Skin-tone modifier after an emoji, or the second regional indicator of a flag: one
    2-cell grapheme, as tmux 3.7c, Rich and Claude Code (string-width) count it. pyte and plain
    wcwidth give each half 2 cells, which pushed the rest of the line 2 columns right."""
    o = ord(ch)
    skin = 0x1F3FB <= o <= 0x1F3FF
    flag = 0x1F1E6 <= o <= 0x1F1FF
    if not (skin or flag):
        return False
    px = x - 1
    if px > 0 and line[px].data == "":
        px -= 1
    if px < 0:
        return False
    prev = line[px].data
    if skin:
        return bool(prev) and char_width(prev[0]) == 2
    return len(prev) == 1 and 0x1F1E6 <= ord(prev) <= 0x1F1FF


# ------------------------------------------------------------------ byte filter

_CSI_DONE = re.compile(rb"\x1b\[[\x30-\x3f]*[\x20-\x2f]*[\x40-\x7e]")
_STRING_START = re.compile(rb"\x1b[P_^X]")
_STRING_END = re.compile(rb"\x1b\\|\x07")
_SEQ = re.compile(
    rb"\x1b\[([<>=?])([0-9;:]*)([\x20-\x2f]*)([\x40-\x7e])"  # 1-4: private CSI
    rb"|\x1b\[([0-9;]*:[0-9;:]*)m"  # 5: colon SGR
    rb"|\x1b[P_^X].*?(?:\x1b\\|\x07)"  # DCS / APC / PM / SOS string
    rb"|\x1b\](1[01]);\?(?:\x1b\\|\x07)",  # 6: OSC 10/11 color query
    re.S,
)


def _fix_colon_sgr(params: bytes) -> bytes:
    out = []
    for group in params.split(b";"):
        if b":" not in group:
            out.append(group)
            continue
        parts = group.split(b":")
        head = parts[0]
        if head in (b"38", b"48"):
            if len(parts) >= 2 and parts[1] == b"2":
                rgb = [p for p in parts[2:]]
                if len(rgb) == 4:  # 38:2:<colorspace>:r:g:b
                    rgb = rgb[1:]
                out.append(b";".join([head, b"2", *[p or b"0" for p in rgb[:3]]]))
            elif len(parts) >= 3 and parts[1] == b"5":
                out.append(b";".join([head, b"5", parts[2] or b"0"]))
        elif head == b"4":
            out.append(b"4" if parts[1:2] != [b"0"] else b"24")
        # 58:... underline color and anything else: dropped
    return b";".join(p for p in out if p)


class ByteFilter:
    def __init__(
        self,
        reply: Callable[[bytes], None],
        screen_modes: Callable[[], set],
        bg_rgb: tuple[int, int, int] = (0x0F, 0x11, 0x15),
        fg_rgb: tuple[int, int, int] = (0xD6, 0xDB, 0xE3),
    ):
        self._reply = reply
        self._modes = screen_modes
        self._tail = b""
        self.kitty_stack: list[int] = []
        self.modify_other_keys = 0
        self.bg_rgb, self.fg_rgb = bg_rgb, fg_rgb
        self.seen: dict[str, int] = {}

    @property
    def kitty_flags(self) -> int:
        return self.kitty_stack[-1] if self.kitty_stack else 0

    def _count(self, name: str) -> None:
        self.seen[name] = self.seen.get(name, 0) + 1

    def feed(self, data: bytes) -> bytes:
        buf = self._tail + data
        self._tail = b""
        # hold back an unfinished sequence at the end so the regex sees it whole next time
        cut = len(buf)
        for m in _STRING_START.finditer(buf):
            if not _STRING_END.search(buf, m.end()):
                cut = m.start()
                break
        i = buf.rfind(b"\x1b", 0, cut)
        if i != -1 and cut == len(buf):
            tail = buf[i:]
            if tail == b"\x1b" or (
                tail.startswith(b"\x1b[") and not _CSI_DONE.match(tail) and len(tail) < 64
            ):
                cut = i
            elif tail.startswith(b"\x1b]") and not _STRING_END.search(tail) and len(tail) < 64:
                cut = i  # possible OSC 10/11 query split in two
        if len(buf) - cut > 65536:  # runaway string: give up holding it
            cut = len(buf)
        self._tail = buf[cut:]
        buf = buf[:cut]
        if b"\x1b" not in buf:
            return buf
        return _SEQ.sub(self._sub, buf)

    def _sub(self, m: re.Match) -> bytes:
        if m.group(1) is not None:
            prefix, params, inter, final = m.group(1), m.group(2), m.group(3), m.group(4)
            return self._private_csi(prefix, params, inter, final, m.group(0))
        if m.group(5) is not None:
            self._count("colon-sgr")
            return b"\x1b[" + _fix_colon_sgr(m.group(5)) + b"m"
        if m.group(6) is not None:
            self._count("osc-color-query")
            r, g, b = self.fg_rgb if m.group(6) == b"10" else self.bg_rgb
            self._reply(
                f"\x1b]{m.group(6).decode()};rgb:{r:02x}{r:02x}/{g:02x}{g:02x}/{b:02x}{b:02x}\x1b\\".encode()
            )
            return b""
        self._count("dcs/apc-string")
        return b""

    def _private_csi(
        self, prefix: bytes, params: bytes, inter: bytes, final: bytes, raw: bytes
    ) -> bytes:
        nums = [int(p) if p.isdigit() else 0 for p in params.split(b";")] if params else []
        if final == b"u":
            if prefix == b"?":
                self._count("kitty-query")
                self._reply(f"\x1b[?{self.kitty_flags}u".encode())
            elif prefix == b">":
                self._count("kitty-push")
                self.kitty_stack.append(nums[0] if nums else 0)
                del self.kitty_stack[:-16]
            elif prefix == b"<":
                self._count("kitty-pop")
                for _ in range(nums[0] if nums else 1):
                    if self.kitty_stack:
                        self.kitty_stack.pop()
            elif prefix == b"=":
                self._count("kitty-set")
                flags = nums[0] if nums else 0
                how = nums[1] if len(nums) > 1 else 1
                cur = self.kitty_flags
                new = flags if how == 1 else (cur | flags if how == 2 else cur & ~flags)
                if self.kitty_stack:
                    self.kitty_stack[-1] = new
                else:
                    self.kitty_stack.append(new)
            return b""
        if prefix == b">" and final == b"m":
            self._count("modifyOtherKeys")
            if nums and nums[0] == 4:
                self.modify_other_keys = nums[1] if len(nums) > 1 else 0
            return b""  # pyte would read "CSI > 4;2 m" as SGR underline
        if prefix == b">" and final == b"c":
            self._count("DA2")
            self._reply(b"\x1b[>1;10;0c")
            return b""
        if prefix == b">" and final == b"q":
            self._count("XTVERSION")
            self._reply(b"\x1bP>|pepo-term(0.0)\x1b\\")
            return b""
        if prefix == b"?" and inter == b"$" and final == b"p":
            self._count("DECRQM")
            mode = nums[0] if nums else 0
            known = {1, 7, 25, 47, 1000, 1002, 1003, 1004, 1006, 1047, 1049, 2004, 2026}
            if mode in known:
                state = 1 if (mode << 5) in self._modes() else 2
            else:
                state = 0
            self._reply(f"\x1b[?{mode};{state}$y".encode())
            return b""
        if prefix == b"?":
            # DEC private modes (h/l), DECSED/DECSEL (J/K) and "CSI ? Pm m" (ignored by VtScreen)
            # are safe; pyte calls any other final with private=True and some handlers raise
            # TypeError on it (S1 bug 2: vim's "CSI ? 4 m" family, XTSAVE "CSI ? Pm s"/"r").
            if not inter and final in b"hlJKm":
                return raw
            self._count(f"dropped CSI ?..{final.decode()}")
            return b""
        self._count(f"dropped CSI {prefix.decode()}..{final.decode()}")
        return b""


# ------------------------------------------------------------------ snapshot (P0 S1 fixes)
#
# The daemon keeps one VtState per terminal; a fresh client (`pepo attach`, or
# the pyte widget) is brought up to date with render_snapshot(): screen first, then the sequences
# that turn the app's input modes back on. Without the input modes, Shift+Enter and the Ctrl+]
# detach key break after a re-attach (P0 S1 criterion 1a).

# DEC private modes replayed to a fresh client. 25 (cursor) and 1049 (alt screen) are handled
# separately; 7 (autowrap) is on by default, so it is replayed only when off.
REPLAY_MODES = (1, 12, 1000, 1002, 1003, 1004, 1005, 1006, 1015, 2004, 2031)
_SYNC_ON = "\x1b[?2026h"
_SYNC_OFF = "\x1b[?2026l"


def dec_modes(screen: VtScreen) -> list[int]:
    """DEC private modes currently on (pyte keeps them shifted left by 5)."""
    return sorted(m >> 5 for m in screen.mode if m >= 32 and m % 32 == 0)


def screen_lines(screen: VtScreen, buffer=None) -> list[str]:
    """Plain text rows, right-trimmed. pyte's `display` asserts on joined emoji, so not used."""
    buf = screen.buffer if buffer is None else buffer
    out = []
    for y in range(screen.lines):
        line = buf[y]
        out.append("".join(line[x].data for x in range(screen.columns)).rstrip())
    return out


def _color(c, fg: bool) -> str:
    if c == "default":
        return "39" if fg else "49"
    if isinstance(c, tuple):
        r, g, b = c
        return f"{38 if fg else 48};2;{r};{g};{b}"
    if isinstance(c, int):
        if c < 8:
            return str((30 if fg else 40) + c)
        if c < 16:
            return str((90 if fg else 100) + c - 8)
        return f"{38 if fg else 48};5;{c}"
    # pyte names or hex strings, in case a cell came from stock pyte code paths
    if isinstance(c, str) and len(c) == 6:
        try:
            r, g, b = int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
            return f"{38 if fg else 48};2;{r};{g};{b}"
        except ValueError:
            pass
    return "39" if fg else "49"


def cell_sgr(ch) -> str:
    parts = ["0"]
    if ch.bold:
        parts.append("1")
    if getattr(ch, "dim", False):
        parts.append("2")  # S1 bug 4: pyte has no dim; VtScreen keeps it
    if ch.italics:
        parts.append("3")
    if ch.underscore:
        parts.append("4")
    if ch.blink:
        parts.append("5")
    if ch.reverse:
        parts.append("7")
    if ch.strikethrough:
        parts.append("9")
    if ch.fg != "default":
        parts.append(_color(ch.fg, True))
    if ch.bg != "default":
        parts.append(_color(ch.bg, False))
    return "\x1b[" + ";".join(parts) + "m"


_DEFAULT_ATTRS = Cell(" ")[1:]


def line_ansi(line, columns: int, default=None) -> str:
    """One screen row as compact text: characters plus an SGR only where the pen changes, the
    pen starting from default; trailing blank cells dropped. What History keeps per line (a
    pyte row dict of Cells costs ~100x more)."""
    blank = default if default is not None else Cell(" ")
    last = -1
    for x in sorted(line, reverse=True):
        if x < columns and line[x] != blank:
            last = x
            break
    if last < 0:
        return ""
    out: list[str] = []
    pen = _DEFAULT_ATTRS
    for x in range(last + 1):
        ch = line[x]
        data = ch.data
        if data == "":  # right half of a wide char
            continue
        attrs = ch[1:]
        if attrs != pen:
            out.append("\x1b[0m" if attrs == _DEFAULT_ATTRS else cell_sgr(ch))
            pen = attrs
        out.append(data)
    return "".join(out)


def _paint(out: list[str], screen: VtScreen, buffer) -> None:
    out.append("\x1b[0m\x1b[H\x1b[2J")
    default = screen.default_char
    for y in range(screen.lines):
        line = buffer[y]
        last = -1
        for x in range(screen.columns - 1, -1, -1):
            if line[x] != default:
                last = x
                break
        if last < 0:
            continue
        out.append(f"\x1b[{y + 1};1H")
        cur = "\x1b[0m"
        for x in range(last + 1):
            ch = line[x]
            if ch.data == "":  # right half of a wide char
                continue
            s = cell_sgr(ch)
            if s != cur:
                out.append(s)
                cur = s
            out.append(ch.data)
        out.append("\x1b[0m")


def _saved_cursors(out: list[str], savepoints) -> None:
    """DECSC state the app set before this client attached. Without it the client's own screen
    has nothing saved, so the app's later `ESC 8` + `ESC [ J` (go back to where the list began
    and wipe it) goes to the top left and wipes the whole screen."""
    for sp in savepoints:
        c = sp.cursor
        out.append(f"{cell_sgr(c.attrs)}\x1b[{c.y + 1};{c.x + 1}H\x1b7")


def render_snapshot(
    screen: VtScreen, filt: ByteFilter | None = None, *, reset: bool = False
) -> str:
    """The attach redraw bytes (rpc.py: terminal.attach). With an alt screen active, the main
    buffer is painted first, then `?1049h` and the alt buffer, so leaving the alt screen later
    shows the right content. `reset=True` also turns off modes the app has turned off, for a
    client that has seen earlier live bytes (slow-client refresh)."""
    out = [_SYNC_ON, "\x1b[?25l", "\x1b[r"]
    if reset:
        out.append("\x1b[?1049l")
    saved = list(screen.savepoints)
    if screen.alt_screen and screen._alt_saved is not None:
        _paint(out, screen, screen._alt_saved)
        before, pushed = screen._alt_savepoints
        before = min(before, len(saved))
        _saved_cursors(out, saved[:before])
        saved = saved[before + pushed :]
        mx, my = screen._alt_main_cursor or (0, 0)
        out.append(f"\x1b[{my + 1};{mx + 1}H\x1b[?1049h")  # 1049h saves this cursor
    _paint(out, screen, screen.buffer)
    _saved_cursors(out, saved)
    if screen.margins is not None:
        top, bottom = screen.margins
        out.append(f"\x1b[{top + 1};{bottom + 1}r")
    c = screen.cursor
    out.append(cell_sgr(c.attrs))
    out.append(f"\x1b[{c.y + 1};{c.x + 1}H")
    on = set(dec_modes(screen))
    for m in REPLAY_MODES:
        if m in on:
            out.append(f"\x1b[?{m}h")
        elif reset:
            out.append(f"\x1b[?{m}l")
    if 7 not in on:
        out.append("\x1b[?7l")
    elif reset:
        out.append("\x1b[?7h")
    if filt is not None:
        # modifyOtherKeys and the kitty keyboard stack, in push order (S1 bug 1)
        if filt.modify_other_keys:
            out.append(f"\x1b[>4;{filt.modify_other_keys}m")
        elif reset:
            out.append("\x1b[>4m")
        if reset:
            out.append("\x1b[<99u")
        for flags in filt.kitty_stack:
            out.append(f"\x1b[>{flags}u")
    title = getattr(screen, "title", "")
    if title:
        out.append(f"\x1b]2;{title}\x07")
    if not c.hidden:
        out.append("\x1b[?25h")
    out.append(_SYNC_OFF)
    return "".join(out)


# ------------------------------------------------------------------ queries answered by the daemon
#
# The daemon answers terminal queries from its own state and strips them from what clients get,
# so a client never answers and the app never gets two replies (rpc.py docstring). This list must
# match what VtScreen/ByteFilter answer: DA1 and CPR/DSR (VtScreen via pyte), DA2, XTVERSION,
# DECRQM, OSC 10/11 and the kitty query "CSI ? u" (ByteFilter).
_QUERY = re.compile(
    rb"\x1b\[0?c"  # DA1
    rb"|\x1b\[>0?c"  # DA2
    rb"|\x1b\[[56]n"  # DSR / CPR
    rb"|\x1b\[>0?q"  # XTVERSION
    rb"|\x1b\[\?[0-9]+\$p"  # DECRQM
    rb"|\x1b\[\?u"  # kitty keyboard query
    rb"|\x1b\]1[01];\?(?:\x1b\\|\x07)"  # OSC 10/11 color query
)
# an unfinished sequence at the end of a chunk that could still become one of the above
_QUERY_PREFIX = re.compile(rb"\x1b(?:\[[?>]?[0-9]*\$?|\]1?[01]?;?\??\x1b?)?\Z")


class QueryStripper:
    """Removes the queries the daemon answers from the byte stream sent to clients."""

    def __init__(self) -> None:
        self._tail = b""
        self.stripped = 0

    def feed(self, data: bytes) -> bytes:
        buf = self._tail + data
        self._tail = b""
        i = buf.rfind(b"\x1b", max(0, len(buf) - 16))
        if i != -1 and _QUERY_PREFIX.match(buf, i):
            self._tail, buf = buf[i:], buf[:i]
        if b"\x1b" not in buf:
            return buf
        out, n = _QUERY.subn(b"", buf)
        self.stripped += n
        return out

    def flush(self) -> bytes:
        t, self._tail = self._tail, b""
        return t


class VtState:
    """One terminal's screen copy: ByteFilter -> pyte ByteStream -> VtScreen. Replies to queries
    go to `reply` (the daemon writes them to the PTY). feed() never raises (S1 bug 2)."""

    def __init__(
        self,
        cols: int,
        rows: int,
        reply: Callable[[bytes], None],
        history_lines: int = HISTORY_LINES,
    ):
        self.screen = VtScreen(
            cols, rows, reply=lambda s: reply(s.encode()), history_lines=history_lines
        )
        self.filter = ByteFilter(reply, lambda: self.screen.mode)
        self.stream = pyte.ByteStream(self.screen)
        self.errors = 0

    def feed(self, data: bytes) -> None:
        try:
            self.stream.feed(self.filter.feed(data))
        except Exception:
            self.errors += 1  # the next repaint heals the copy; live bytes already went out

    def resize(self, cols: int, rows: int) -> None:
        self.screen.resize(rows, cols)

    def render(self, *, reset: bool = False) -> str:
        return render_snapshot(self.screen, self.filter, reset=reset)

    def lines(self) -> list[str]:
        return screen_lines(self.screen)

    @property
    def history(self) -> History:
        return self.screen.history
