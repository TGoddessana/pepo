"""Which events become a desktop notification (docs/08 section 4, Settings > Notifications).

orca: tmp/orca/src/shared/notifications/notification-source-gate.ts:9-24 (the master switch, then
terminal bell, then "needs input" and "task complete") and
tmp/orca/src/main/notifications/notification-delivery-service.ts:202 (suppress while focused:
the triggering worktree is the one on screen). The settings are read from settings.json each
time, so a change applies to the next event with no restart. PEPO_NO_NOTIFY still turns every
notification off (notifications_enabled).

pepo's own signal for "on screen": the TUI writes layout.visible["focused"] when the terminal tells
it that it gained or lost focus (tui/shell.py), and the layout names the open worktree and tab.
Without a focus report (a terminal or tmux that does not forward focus events) nothing is known to
be on screen, so nothing is suppressed.
"""

from __future__ import annotations

import logging
from typing import Any

from pepo.contracts.models import LayoutValue
from pepo.contracts.rpc import NotificationSettings
from pepo.settings import read_settings

log = logging.getLogger("pepo.notify")

# ActivityEntry.kind -> the switch that governs it; "failed" has no switch of its own (orca's gate
# lets every other source through while notifications are on)
KIND_SWITCH = {"done": "agent_task_complete", "needs_you": "agent_needs_input"}


def notification_settings(daemon: Any) -> NotificationSettings:
    try:
        return read_settings(daemon.paths).notifications
    except Exception:
        log.debug("could not read the notification settings", exc_info=True)
        return NotificationSettings()


def _layout(daemon: Any) -> LayoutValue | None:
    try:
        from pepo.store.rpc import read_layout

        return read_layout(daemon.store, "main").value
    except Exception:
        return None


def tui_connected(daemon: Any) -> bool:
    conns = getattr(daemon, "connections", None)
    if not isinstance(conns, dict):
        return False
    return any(getattr(c, "client", None) == "tui" for c in conns.values())


def _active_tab(layout: LayoutValue) -> Any:
    group = next((g for g in layout.groups if g.id == layout.active_group), None)
    if group is None or group.active is None:
        return None
    return next((t for t in group.tabs if t.id == group.active), None)


def _worktree_of(daemon: Any, subject: str) -> str | None:
    kind, _, ident = subject.partition(":")
    try:
        if kind == "agent" and daemon.has_service("agents"):
            return daemon.service("agents").get(ident).worktree_id
        if kind == "terminal" and daemon.has_service("pty"):
            return daemon.service("pty").get(ident).worktree_id
    except Exception:
        return None
    return None


def on_screen(daemon: Any, subject: str) -> bool:
    """The TUI is focused and shows what `subject` ("agent:<id>", "chat:<id>") is about."""
    layout = _layout(daemon)
    if layout is None or layout.visible.get("focused") is not True or not tui_connected(daemon):
        return False
    kind, _, ident = subject.partition(":")
    tab = _active_tab(layout)
    if tab is not None and tab.target == ident and kind in ("agent", "chat", "terminal"):
        return True
    wt = _worktree_of(daemon, subject)
    return bool(wt and layout.active_group == wt)


def allow(daemon: Any, kind: str, subject: str) -> NotificationSettings | None:
    """The settings to notify with, or None when this event must stay quiet."""
    s = notification_settings(daemon)
    if not s.enabled:
        return None
    switch = KIND_SWITCH.get(kind)
    if switch is not None and not getattr(s, switch):
        return None
    if s.suppress_when_focused and on_screen(daemon, subject):
        return None
    return s


def allow_bell(daemon: Any, terminal_id: str) -> NotificationSettings | None:
    """A bell from a terminal: only when "Terminal bell" is on, and the same quiet rule as the
    done / needs-input ones: not while the TUI is focused, connected and showing the terminal
    (Suppress while focused)."""
    s = notification_settings(daemon)
    if not s.enabled or not s.terminal_bell:
        return None
    if s.suppress_when_focused and on_screen(daemon, f"terminal:{terminal_id}"):
        return None
    return s
