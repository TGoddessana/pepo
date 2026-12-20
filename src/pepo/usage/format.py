"""Small formatters shared by the CLI and the TUI for usage, sessions, accounts and MCP."""

from __future__ import annotations

import time
from typing import Any


def tokens(n: int | float | None) -> str:
    """1234 -> 1.2K, 3400000 -> 3.4M (orca usage-formatters.ts)."""
    n = int(n or 0)
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.1f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def cost(value: float | None, unpriced: bool = False) -> str:
    if value is None:
        return "n/a"
    text = f"${value:,.2f}" if value >= 0.01 or value == 0 else f"${value:.4f}"
    return text + ("+" if unpriced else "")


def duration(ms: int | None) -> str:
    """orca StatsPane formatDuration: 0m, 12m, 3h 4m, 2d 5h."""
    minutes = max(0, int((ms or 0) // 60_000))
    hours, days = minutes // 60, minutes // 1440
    if days:
        return f"{days}d {hours % 24}h"
    if hours:
        return f"{hours}h {minutes % 60}m"
    return f"{minutes}m"


def ago(ms: int | None, now_ms: int | None = None) -> str:
    if not ms:
        return "never"
    seconds = max(0, ((now_ms or int(time.time() * 1000)) - ms) // 1000)
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86_400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86_400}d ago"


def until(ms: int | None, now_ms: int | None = None) -> str:
    if not ms:
        return ""
    seconds = max(0, (ms - (now_ms or int(time.time() * 1000))) // 1000)
    if seconds < 3600:
        return f"resets in {max(1, seconds // 60)}m"
    if seconds < 86_400:
        return f"resets in {seconds // 3600}h {seconds % 3600 // 60}m"
    return f"resets in {seconds // 86_400}d {seconds % 86_400 // 3600}h"


def percent(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.0f}%"


def bar(used_percent: float, width: int = 10) -> str:
    """A meter of `width` cells: [####......]."""
    filled = max(0, min(width, round(used_percent / 100 * width)))
    return "[" + "#" * filled + "." * (width - filled) + "]"


def table(rows: list[list[Any]], head: list[str] | None = None) -> str:
    """Left-aligned columns, two spaces apart; numbers keep their text."""
    cells = [[str(c) for c in row] for row in ([head] if head else []) + rows]
    if not cells:
        return ""
    widths = [max(len(r[i]) for r in cells if i < len(r)) for i in range(max(map(len, cells)))]
    return "\n".join(
        "  ".join(c.ljust(widths[i]) for i, c in enumerate(row)).rstrip() for row in cells
    )


def window_name(name: str) -> str:
    return {"session": "5h", "weekly": "7d"}.get(name, name)
