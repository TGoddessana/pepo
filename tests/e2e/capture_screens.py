"""Capture the 4 docs/05 screens from a real daemon in a throwaway tmux server (run by hand).

    uv run python -m tests.e2e.capture_screens [--out DIR] [--keep]

Seeds a temp pepo world through the CLI (tests/e2e/screens.py:seed), starts
`tmux -L pepo-test-e2e-<n> -f /dev/null` at 200x50, runs the pepo app in its one pane, opens
(a) the main work screen, (b) the bot screen, (c) an item pane with an open ask, (d) a group room,
and writes `capture-pane -e -p` of the pane to <out>/<screen>.{ansi,txt} (default
tests/e2e/shots). `cat tests/e2e/shots/bot.ansi` in a truecolor terminal shows it as pepo drew it.
The tmux server, the daemon and every agent it started are stopped at the end (--keep waits for
Enter first, so you can `tmux -L <name> attach`).
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from pathlib import Path

from .harness import PepoE2E
from .screens import SHOTS, TmuxRig, drive, seed, tmux_bin


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=SHOTS)
    ap.add_argument("--keep", action="store_true", help="wait for Enter before cleaning up")
    a = ap.parse_args(argv)
    if tmux_bin() is None:
        print("tmux is not installed", file=sys.stderr)
        return 2
    root = Path(tempfile.mkdtemp(prefix="pepo-e2e-shots-"))
    w = PepoE2E(root, FAKE_AGENT_SCENARIO="basic")
    rig = TmuxRig(w)
    try:
        t0 = time.monotonic()
        w.start_daemon()
        seed(w)
        rig.start()
        shots = drive(rig, a.out)
        print("screens: " + ", ".join(shots))
        print(f"saved to {a.out} in {time.monotonic() - t0:.1f}s")
        if a.keep:
            input(f"tmux -L {rig.name} attach -t work   (Enter to clean up) ")
        return 0
    finally:
        rig.close()
        w.close()


if __name__ == "__main__":
    sys.exit(main())
