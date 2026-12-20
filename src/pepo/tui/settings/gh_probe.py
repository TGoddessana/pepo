"""Is the GitHub CLI there and signed in? (Settings > Integrations, GitHub card.)

pepo has no GitHub token of its own: the connector runs the owner's `gh` (connectors/github/gh.py,
binary = PEPO_GH_BIN or gh). So the card asks `gh auth status` and says what it said.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
from dataclasses import dataclass

from pepo.connectors.github.gh import gh_binary

TIMEOUT_S = 10.0


@dataclass
class GhState:
    installed: bool
    signed_in: bool = False
    account: str | None = None
    detail: str = ""  # the first line gh printed when it is not signed in


async def probe() -> GhState:
    binary = gh_binary()
    if shutil.which(binary) is None:
        return GhState(False)
    env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1", "NO_COLOR": "1"}
    try:
        proc = await asyncio.create_subprocess_exec(
            binary,
            "auth",
            "status",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), TIMEOUT_S)
    except (OSError, TimeoutError) as e:
        return GhState(True, detail=str(e) or type(e).__name__)
    text = out.decode(errors="replace")
    if proc.returncode == 0:
        m = re.search(r"Logged in to \S+ (?:account|as) (\S+)", text)
        return GhState(True, True, m.group(1) if m else None)
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    return GhState(True, False, detail=first[:200])
