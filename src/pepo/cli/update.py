"""`pepo update`: install the newest release the way this pepo was installed (pepo.updates)."""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys


def _installed(command: str) -> str | None:
    """The version of the pepo on disk now (this process is still the old one)."""
    try:
        r = subprocess.run([command, "--version"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    words = r.stdout.split()
    return words[1] if r.returncode == 0 and len(words) > 1 else None


def _daemon_running() -> bool:
    from pepo.daemon.launcher import probe

    return probe() is not None


def _wants_restart(args: argparse.Namespace) -> bool:
    if args.restart is not None:
        return args.restart
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    print("The daemon still runs the old version. Terminals keep running through a restart;")
    try:
        answer = input("a chat reply that is being written now ends. Restart it? [Y/n] ")
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer.strip().lower() in ("", "y", "yes")


def _update(args: argparse.Namespace) -> int:
    import pepo
    from pepo import updates
    from pepo.contracts.paths import PepoPaths

    paths = PepoPaths.from_env()
    if args.notices is not None:
        from pepo.settings import update_settings

        try:
            paths.home.mkdir(mode=0o700, parents=True, exist_ok=True)
            update_settings(paths, {updates.SETTING: args.notices == "on"})
        except (OSError, ValueError) as e:
            print(f"pepo: could not change the settings: {e}", file=sys.stderr)
            return 1
        print(f"new version notices: {args.notices}")
        return 0

    own = pepo.__version__
    install = updates.detect()
    latest = updates.fetch_latest()
    available = updates.newer(latest, own)
    if args.json:
        found = {"version": own, "latest": latest, "available": available}
        print(json.dumps({**found, "installed_with": install.method}))
        return 0 if latest else 1
    if latest is None:
        print(f"pepo: could not find the newest release at {updates.LATEST_URL}", file=sys.stderr)
        return 1
    if not available:
        print(f"pepo {own} is up to date (newest release: {latest})")
        return 0
    print(f"pepo {latest} is available, this is {own} (installed with {install.method})")
    if args.check:
        print("Install it with: pepo update")
        return 0
    commands = updates.upgrade_commands(install, latest)
    if not commands:
        if install.method == "source":
            print("pepo: this is a source checkout: git pull && uv sync", file=sys.stderr)
        else:
            print(f"pepo: {install.method} was not found, so it cannot upgrade", file=sys.stderr)
        return 1
    # loaded before the files under this process are replaced
    running = _daemon_running()
    for command in commands:
        print(f"$ {shlex.join(command)}", flush=True)
        try:
            code = subprocess.run(command).returncode
        except OSError as e:
            print(f"pepo: {e}", file=sys.stderr)
            return 1
        if code != 0:
            print(f"pepo: the upgrade failed (exit code {code})", file=sys.stderr)
            return 1
    now = _installed(install.command)
    if now != latest:
        print(f"pepo: the installed version is {now or 'unknown'}, not {latest}", file=sys.stderr)
        if install.method == "homebrew":
            print("The tap follows a release within about an hour. Try again later.")
        return 1
    print(f"Updated to pepo {now}")
    if not running:
        return 0
    if not _wants_restart(args):
        print("To finish: pepo daemon stop && pepo daemon start  (terminals keep running)")
        return 0
    for action in ("stop", "start"):
        if subprocess.run([install.command, "daemon", action]).returncode != 0:
            print(f"pepo: could not {action} the daemon (see pepo daemon logs)", file=sys.stderr)
            return 1
    return 0


def register(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    p = sub.add_parser("update", help="install the newest pepo release")
    p.add_argument("--check", action="store_true", help="only say whether there is a new version")
    p.add_argument("--json", action="store_true", help="like --check, as JSON")
    p.add_argument(
        "--restart",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="restart the daemon afterwards (asked in a terminal, otherwise not done)",
    )
    p.add_argument("--notices", choices=("on", "off"), help="the app's notice about new versions")
    p.set_defaults(func=_update)
