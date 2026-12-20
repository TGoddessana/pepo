"""Small pieces the P4 screens share (Source Control, Pull request, Board, Ports, Explorer)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pepo.tui.ext import RECONNECTED


def watch_reconnect(screen: Any, reload: Callable[[], Any]) -> Callable[[], None]:
    """Call `reload` when the daemon connection comes back, so an open screen stays where it
    is and shows fresh data instead of the error of its last failed call (docs/09). Returns
    the function that stops listening; a host without listeners (a test harness) gets a no-op."""
    add = getattr(screen.app, "add_listener", None)
    if add is None:
        return lambda: None

    def on_event(topic: str, data: dict[str, Any]) -> None:
        if screen.is_attached:
            reload()

    return add([RECONNECTED], on_event)
