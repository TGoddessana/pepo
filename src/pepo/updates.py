"""New versions: is there one, how was this pepo installed, and what upgrades it.

`pepo update` and the app's one notice use this. The question is one request to
github.com/<repo>/releases/latest, whose redirect names the newest tag (scripts/install.sh asks
the same way: no API, no rate limit). Nothing about the person or the computer is sent. At most
one request a day, remembered in PEPO_HOME/update-check.json; a failed one waits an hour.

Off with `pepo update --notices off` (settings.json `update_check`) or PEPO_NO_UPDATE_CHECK=1.
pepo never installs a version by itself: only `pepo update` does.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from pepo import httpguard
from pepo.contracts.paths import PepoPaths
from pepo.settings import setting_enabled

log = logging.getLogger("pepo.updates")

REPO = "TGoddessana/pepo"
LATEST_URL = f"https://github.com/{REPO}/releases/latest"
SETTING = "update_check"
TIMEOUT_S = 5.0
CHECK_EVERY_S = 24 * 3600
RETRY_AFTER_S = 3600
TAG = re.compile(r"/releases/tag/v(\d+\.\d+\.\d+)$")


def parse(version: str) -> tuple[int, ...] | None:
    """(1, 2, 3) of a plain release version; None for anything else (a source tree, a preview)."""
    return tuple(map(int, version.split("."))) if re.fullmatch(r"\d+\.\d+\.\d+", version) else None


def newer(candidate: str | None, own: str) -> bool:
    a, b = parse(candidate or ""), parse(own)
    return a is not None and b is not None and a > b


def fetch_latest() -> str | None:
    """The newest released version; None when GitHub does not answer or there is no release."""
    url = os.environ.get("PEPO_UPDATE_URL") or LATEST_URL
    request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "pepo"})
    try:
        with httpguard.no_redirect().open(request, timeout=TIMEOUT_S):
            return None  # an answer that is no redirect names no release
    except urllib.error.HTTPError as e:
        with e:
            found = TAG.search(e.headers.get("Location") or "")
        return found.group(1) if found else None
    except (OSError, ValueError) as e:
        log.debug("no answer about the newest version: %s", e)
        return None


def checks_enabled(paths: PepoPaths) -> bool:
    return not os.environ.get("PEPO_NO_UPDATE_CHECK") and setting_enabled(paths, SETTING)


def cached_latest(paths: PepoPaths, now: float | None = None) -> str | None:
    """The newest version, asked at most once a day."""
    now = time.time() if now is None else now
    file = paths.home / "update-check.json"
    known: str | None = None
    try:
        data = json.loads(file.read_text())
        known = data["latest"] if isinstance(data["latest"], str) else None
        if 0 <= now - float(data["checked_at"]) < (CHECK_EVERY_S if data["ok"] else RETRY_AFTER_S):
            return known
    except (OSError, ValueError, KeyError, TypeError):
        pass
    found = fetch_latest()
    try:
        tmp = file.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(
            json.dumps({"checked_at": now, "ok": found is not None, "latest": found or known})
        )
        os.replace(tmp, file)
    except OSError as e:
        log.debug("could not remember the version check: %s", e)
    return found or known


@dataclass(frozen=True)
class Install:
    """How this pepo got here. `command` is the pepo to run after the upgrade."""

    method: str  # "uv" | "pipx" | "homebrew" | "source"
    command: str
    tool: str | None = None  # the program that upgrades it; None = not found


def _find(name: str, *folders: Path) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for folder in folders:
        if os.access(folder / name, os.X_OK):
            return str(folder / name)
    return None


def detect(prefix: str | None = None) -> Install:
    root = Path(prefix or sys.prefix).resolve()
    home = Path.home()
    here = str(root / "bin" / "pepo")
    for parent in root.parents:
        if parent.name == "Cellar" and (parent / "pepo") in root.parents:
            brew = parent.parent / "bin" / "brew"
            return Install(
                "homebrew",
                str(parent.parent / "bin" / "pepo"),
                str(brew) if brew.exists() else _find("brew"),
            )
    if (root / "uv-receipt.toml").is_file():
        return Install("uv", here, _find("uv", home / ".local/bin", home / ".cargo/bin"))
    if (root / "pipx_metadata.json").is_file():
        return Install("pipx", here, _find("pipx", home / ".local/bin"))
    return Install("source", here)


def wheel_url(version: str) -> str:
    return f"https://github.com/{REPO}/releases/download/v{version}/pepo-{version}-py3-none-any.whl"


def upgrade_commands(install: Install, version: str) -> list[list[str]]:
    """What `pepo update` runs, in order; empty when pepo cannot upgrade this install."""
    if install.tool is None:
        return []
    if install.method == "homebrew":
        return [[install.tool, "update"], [install.tool, "upgrade", "tgoddessana/pepo/pepo"]]
    python = f"{sys.version_info.major}.{sys.version_info.minor}"
    if install.method == "uv":
        spec = ["--force", "--python", python, wheel_url(version)]
        return [[install.tool, "tool", "install", *spec]]
    if install.method == "pipx":
        # the interpreter below the environment: the environment itself is about to be replaced
        base = getattr(sys, "_base_executable", None) or sys.executable
        return [[install.tool, "install", "--force", "--python", base, wheel_url(version)]]
    return []
