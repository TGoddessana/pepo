"""Stands in for `pepo attach <id>` while the lab app is suspended (Ctrl+] a): records the
pane's key mode at that moment, then resets modifyOtherKeys like the real attach does on exit
(pepo.cli.attach.RESET_MODES) and returns."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

out = Path(sys.argv[1])
# the pane's own $TMUX names the test server (always given with -S, never the default socket)
sock = os.environ["TMUX"].split(",")[0]
mode = subprocess.run(
    ["tmux", "-S", sock, "display", "-p", "-t", os.environ["TMUX_PANE"], "#{pane_key_mode}"],
    capture_output=True,
    text=True,
).stdout.strip()
(out / "suspended_mode").write_text(mode)
sys.stdout.write("\x1b[>4m")
sys.stdout.flush()
