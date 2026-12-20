"""Confirmations the person can switch off in Settings > General (orca GeneralConfirmationsSection).
`needs_confirm(client, key)` is True unless settings.json has that skip_*_confirm key on.

Only the confirmations pepo has are listed: pepo asks before deleting an automation (press x twice,
widgets/automations.py). Closing a running chat or terminal, deleting a workspace and deleting a
chat have no action in the TUI yet, so there is nothing to ask before and no row for them (docs/08
section 12: no switch that does nothing); a later action calls needs_confirm with its key.
"""

from __future__ import annotations

from typing import Any

# key -> the setting that turns the question off (orca's names, docs/08 section 4)
KEYS = (
    "skip_close_running_confirm",
    "skip_delete_worktree_confirm",
    "skip_delete_automation_confirm",
    "skip_delete_chat_confirm",
    "skip_new_home_chat_confirm",
)

# the ones a person can meet in pepo today
WIRED = ("skip_delete_automation_confirm",)


async def needs_confirm(client: Any, key: str) -> bool:
    """Ask first? A daemon that cannot answer means yes."""
    if key not in KEYS:
        raise KeyError(key)
    try:
        settings = await client.call("settings.get", {})
    except Exception:
        return True
    return not bool(settings.get(key, False))
