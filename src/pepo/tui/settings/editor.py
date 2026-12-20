"""Open a file in $VISUAL / $EDITOR (Soul, Memory, settings.json): the TUI steps aside, the editor
runs in the terminal, and the TUI comes back. Like attach_fullscreen in tui/app.py (App.suspend).
Tests replace RUN."""

from __future__ import annotations

import os
import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any


def command() -> list[str]:
    raw = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
    try:
        return shlex.split(raw) or ["vi"]
    except ValueError:  # an unclosed quote: say so where open_file says an editor failed
        raise OSError(f"$EDITOR could not be read: {raw}") from None


def _run(argv: list[str]) -> int:
    return subprocess.call(argv)


RUN: Callable[[list[str]], int] = _run


# editors that take "+<line> file"; others open the file at its top
LINE_FLAG = {
    "vi",
    "vim",
    "nvim",
    "view",
    "nano",
    "pico",
    "emacs",
    "emacsclient",
    "micro",
    "kak",
    "ed",
}


def open_file(app: Any, path: Path, line: int | None = None) -> None:
    """Raises OSError when there is no editor to start. `line` (Explorer content search) is
    passed as +N to the editors known to accept it."""
    cmd = command()
    at = [f"+{line}"] if line and Path(cmd[0]).name in LINE_FLAG else []
    argv = [*cmd, *at, str(path)]
    with app.suspend():
        RUN(argv)
