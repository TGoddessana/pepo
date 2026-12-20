"""`pepo` on the PATH of everything the daemon starts.

Bots and agents work through the `pepo` command (`pepo bot item ...`, `pepo orchestration ...`).
Started as `.venv/bin/pepo` or `uv run pepo`, pepo is not on the user's PATH, and every such call
ended in "command not found" (hands-on check 2026-12-12). So the daemon writes PEPO_HOME/bin/pepo,
a script that runs this very installation, and puts that folder first on its own PATH, which its
children inherit. First, so that an agent never talks to this daemon with another version's CLI.
Only that folder is added: the virtualenv's bin would also replace the user's python.
"""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path


def write_script(home: Path) -> Path:
    """Write PEPO_HOME/bin/pepo (the script that runs this installation); returns its path."""
    folder = home / "bin"
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / "pepo"
    # -P: an agent's folder can hold a json.py or pepo/ of its own; never import from there
    body = f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -P -m pepo.cli.main "$@"\n'
    if not script.is_file() or script.read_text() != body:
        tmp = folder / f".pepo.{os.getpid()}"
        tmp.write_text(body)
        tmp.chmod(0o755)
        tmp.replace(script)  # an agent may be starting the old one right now
    return script


def install(home: Path) -> Path:
    """Write the script and put its folder first on os.environ's PATH. Returns the folder."""
    folder = write_script(home).parent
    rest = [p for p in os.environ.get("PATH", os.defpath).split(os.pathsep) if p != str(folder)]
    os.environ["PATH"] = os.pathsep.join([str(folder), *rest])
    return folder
