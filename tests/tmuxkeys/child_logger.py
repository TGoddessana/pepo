"""The program inside the pepo terminal widget in tmuxkeys tests: turns on the input modes a
mode asks for, then appends every byte it reads to --log and every size change to --sizes.

    --mode legacy   nothing (bash, vim without negotiation)
    --mode claude   what Claude Code 2.1.341 turns on (P0 S1): kitty flags 5, modifyOtherKeys 2,
                    bracketed paste, focus events
    --mode mok      modifyOtherKeys 2 and bracketed paste only
"""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import sys
import tty

MODES = {
    "legacy": "",
    "claude": "\x1b[>5u\x1b[>4;2m\x1b[?2004h\x1b[?1004h",
    "mok": "\x1b[>4;2m\x1b[?2004h",
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", default="legacy", choices=sorted(MODES))
    ap.add_argument("--log", required=True)
    ap.add_argument("--sizes", required=True)
    a = ap.parse_args()

    def size(*_: object) -> None:
        s = shutil.get_terminal_size()
        with open(a.sizes, "a") as f:
            f.write(f"{s.columns}x{s.lines}\n")

    signal.signal(signal.SIGWINCH, size)
    size()
    tty.setraw(0)
    sys.stdout.write(MODES[a.mode] + "READY> ")
    sys.stdout.flush()
    fd = os.open(a.log, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    while True:
        try:
            data = os.read(0, 4096)
        except InterruptedError:
            continue
        if not data:
            break
        os.write(fd, data)


if __name__ == "__main__":
    main()
