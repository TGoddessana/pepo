"""Claude's plan usage, as Claude itself reports it.

Claude Code (2.1.80 and later) hands every status line command a JSON payload with
`rate_limits.five_hour` and `seven_day`. orca installs a small status line script that forwards
that payload and prints nothing (tmp/orca/src/main/claude/hooks/statusline-script.ts:107-194,
statusline-install.ts:16-40); pepo does the same for the agents it launches:

- with_usage_statusline() adds `statusLine` to the inline `--settings` pepo already passes, only
  when the person has no status line of their own (orca: slot 'user' is left alone). Nothing is
  written into the person's settings.json.
- The script (PEPO_HOME/run/claude-statusline.sh) reads the payload with shell builtins, stops at
  once when it has no "rate_limits" (no subscription: nothing is spawned), and otherwise, at most
  every 15 seconds per agent, hands it to `python -m pepo.usage.statusline` in the background.
- That module sends usage.report-limits to the daemon over the socket the agent was launched with.

No sign-in is read anywhere: this is orca's "live terminal readings only" mode.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import sys
from pathlib import Path
from typing import Any

from pepo.contracts.paths import PepoPaths

log = logging.getLogger("pepo.usage.statusline")

# claude-statusline-rate-limits.ts:5-6 (CLAUDE_STATUSLINE_MIN_POST_INTERVAL_SECONDS)
MIN_POST_INTERVAL_S = 15
SCRIPT_NAME = "claude-statusline.sh"

SCRIPT = """#!/bin/sh
# Written by pepo. Forwards Claude's plan usage to the pepo daemon; prints nothing.
payload=
while IFS= read -r pepo_line || [ -n "$pepo_line" ]; do
  payload="${{payload}}${{pepo_line}}
"
done
case "$payload" in
  *'"rate_limits"'*) ;;
  *) exit 0 ;;
esac
[ -n "$PEPO_SOCKET" ] || exit 0
stamp={run_dir}"/statusline-${{PEPO_AGENT_SESSION_ID:-shell}}.stamp"
now=$(date +%s)
last=0
[ -r "$stamp" ] && read -r last < "$stamp"
case "$last" in
  ''|*[!0-9]*) last=0 ;;
esac
[ $((now - last)) -lt {interval} ] && exit 0
printf '%s\\n' "$now" > "$stamp" 2>/dev/null
printf '%s' "$payload" | {python} -m pepo.usage.statusline >/dev/null 2>&1 &
exit 0
"""


def _quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def script_path(paths: PepoPaths) -> Path:
    return paths.run_dir / SCRIPT_NAME


def ensure_script(paths: PepoPaths) -> Path:
    """Write the script when it is missing or differs; returns its path."""
    text = SCRIPT.format(
        run_dir=_quote(str(paths.run_dir)),  # single quotes: nothing in the path is expanded
        interval=MIN_POST_INTERVAL_S,
        python=_quote(sys.executable),
    )
    path = script_path(paths)
    try:
        if path.read_text() == text:
            return path
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text)
    os.chmod(tmp, stat.S_IRWXU)
    os.replace(tmp, path)
    return path


def has_own_statusline(config_dir: Path) -> bool:
    """The person set a status line in this Claude folder's settings (settings.json or
    settings.local.json). A file that cannot be read counts as "has one": pepo then adds nothing."""
    for name in ("settings.json", "settings.local.json"):
        try:
            data = json.loads((config_dir / name).read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return True
        if isinstance(data, dict) and data.get("statusLine"):
            return True
    return False


def with_usage_statusline(
    daemon: Any, settings: dict[str, Any] | None, env: dict[str, str] | None
) -> dict[str, Any] | None:
    """The inline Claude settings pepo launches with, plus the status line that reports plan
    usage. Called from pepo.agents (one line); any failure leaves the settings as they were."""
    if settings is None or "statusLine" in settings or not daemon.has_service("usage"):
        return settings
    try:
        from pepo.accounts import homes

        config = (env or {}).get("CLAUDE_CONFIG_DIR") or ""
        config_dir = Path(config) if config else homes.claude_home(daemon.paths)
        if has_own_statusline(config_dir):
            return settings
        script = ensure_script(daemon.paths)
        return {**settings, "statusLine": {"type": "command", "command": _quote(str(script))}}
    except Exception:
        log.exception("could not add the usage status line")
        return settings


def cleanup_stamps(paths: PepoPaths, older_than_s: int = 86_400) -> None:
    import time

    try:
        names = os.listdir(paths.run_dir)
    except OSError:
        return
    now = time.time()
    for name in names:
        if name.startswith("statusline-") and name.endswith(".stamp"):
            path = paths.run_dir / name
            try:
                if now - path.stat().st_mtime > older_than_s:
                    path.unlink()
            except OSError:
                pass


def main() -> int:
    """stdin: Claude's status line payload. Sends it to the daemon; silent whatever happens."""
    try:
        payload = json.loads(sys.stdin.read())
        if not isinstance(payload, dict) or not isinstance(payload.get("rate_limits"), dict):
            return 0
        from pepo.client import SyncClient

        slim = {"rate_limits": payload["rate_limits"], "session_id": payload.get("session_id")}
        with SyncClient() as client:
            client.call(
                "usage.report-limits",
                {
                    "provider": "claude",
                    "config_dir": os.environ.get("CLAUDE_CONFIG_DIR") or None,
                    "payload": slim,
                },
            )
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
