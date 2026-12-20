"""After an upgrade, the daemon that still runs is the previous pepo.

`uv tool upgrade`, the install script or Homebrew replace the files, not the running daemon: the
new app would talk to old code until someone restarts it. orca has no such gap (updating restarts
the app, tmp/orca/src/main/updater/lifecycle/updater-install-execution.ts); pepo's daemon is kept
running on purpose, with agents and chats inside, so the app says it once and leaves the restart
to the person. `pepo doctor` says the same (cli/_requirements.py check_daemon_version).
"""

from __future__ import annotations

from typing import Any

from pepo.tui.i18n import t


def is_version(text: Any) -> bool:
    """A real version, not a test double's "fake" and not an uninstalled source tree's marker."""
    return isinstance(text, str) and text[:1].isdigit() and "+source" not in text


def skew(hello: Any, own: str | None = None) -> tuple[str, str] | None:
    """(daemon version, this app's version) when both are real and differ, else None."""
    if own is None:
        import pepo

        own = pepo.__version__
    daemon = hello.get("daemon_version") if isinstance(hello, dict) else None
    if not is_version(daemon) or not is_version(own) or daemon == own:
        return None
    return daemon, own


def notice(hello: Any, own: str | None = None) -> str | None:
    """The words for the app's one notice, or None when the versions agree."""
    found = skew(hello, own)
    return t("pkg.daemon_version", daemon=found[0], app=found[1]) if found else None
