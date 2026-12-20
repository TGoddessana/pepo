"""Copy to the system clipboard without any tmux or terminal setting.

Textual copies with OSC 52, which tmux drops unless the user sets `set-clipboard on` (measured, lane
K). pepo runs on the same machine as the user's clipboard in the usual case, so it also hands the
text to the platform tool: pbcopy (macOS), wl-copy (Wayland), xclip or xsel (X11). Over ssh the
local tool would fill the wrong machine's clipboard, so there only OSC 52 is used.
PEPO_NO_CLIPBOARD=1 turns the local tool off (tests set it: they must not touch the real one).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping


def clipboard_command(
    environ: Mapping[str, str] | None = None, platform: str | None = None
) -> list[str] | None:
    env = os.environ if environ is None else environ
    platform = platform or sys.platform
    if env.get("PEPO_NO_CLIPBOARD") == "1" or env.get("SSH_CONNECTION") or env.get("SSH_TTY"):
        return None
    if platform == "darwin":
        return ["pbcopy"] if shutil.which("pbcopy") else None
    if env.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
        return ["wl-copy"]
    if env.get("DISPLAY"):
        if shutil.which("xclip"):
            return ["xclip", "-selection", "clipboard"]
        if shutil.which("xsel"):
            return ["xsel", "--clipboard", "--input"]
    return None


def copy_local(text: str, argv: list[str] | None = None) -> bool:
    """Start copying `text` with the platform tool in a thread. False when there is none."""
    cmd = argv if argv is not None else clipboard_command()
    if not cmd:
        return False

    def run() -> None:
        try:
            subprocess.run(cmd, input=text.encode("utf-8"), timeout=3, check=False)
        except (OSError, subprocess.SubprocessError):
            pass

    threading.Thread(target=run, name="pepo-clipboard", daemon=True).start()
    return True
