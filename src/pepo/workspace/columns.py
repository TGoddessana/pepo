"""The board's columns: orca's four statuses by default, and any the person adds.

orca: tmp/orca/src/shared/workspace/status/workspace-status-defaults.ts:10-20 (defaults),
workspace-statuses.ts:10-11,16,24-36,62-86 (label length, default status, colors, ids from
labels). A card whose status no longer exists shows in the default one (getWorkspaceStatus).

v2.14: each status has an icon, as in orca (WORKSPACE_STATUS_ICON_IDS, workspace-statuses.ts:38-55;
the defaults' icons, workspace-status-defaults.ts:3-20; sanitizeWorkspaceStatusIcon, :117-140).
The setting keeps orca's icon id. A terminal draws it as a one-cell mark with an ASCII fallback
(pepo.tui.screens.board_icons), so the id is what is stored and shared, never a glyph.
"""

from __future__ import annotations

import re
from typing import Any

from pepo.contracts.rpc import ErrorCode, RpcError, SettingsChangedEvent
from pepo.settings import read_settings, update_settings

DEFAULT_ID = "in-progress"
MAX_LABEL = 32
MAX_COLUMNS = 24
COLORS = ("neutral", "blue", "sky", "violet", "amber", "emerald", "rose", "zinc")
# workspace-statuses.ts:38-55, in orca's order (the order of its icon picker)
ICONS = (
    "circle",
    "circle-dot",
    "circle-progress",
    "circle-dashed",
    "circle-ellipsis",
    "git-pull-request",
    "timer",
    "flag",
    "circle-alert",
    "circle-pause",
    "circle-play",
    "circle-check",
    "ban",
    "conductor-done",
    "conductor-review",
    "conductor-progress",
)
DEFAULT_ICON = "circle-dot"  # workspace-statuses.ts:18
# workspace-status-defaults.ts:3-8: the icon a default status has until the person picks another
DEFAULT_ICONS = {
    "todo": "circle",
    "in-progress": "conductor-progress",
    "in-review": "conductor-review",
    "completed": "conductor-done",
}
DEFAULTS = (
    dict(id="todo", label="Todo", color="neutral", icon="circle"),
    dict(id="in-progress", label="In progress", color="blue", icon="conductor-progress"),
    dict(id="in-review", label="In review", color="violet", icon="conductor-review"),
    dict(id="completed", label="Done", color="emerald", icon="conductor-done"),
)


def icon_of(value: Any, status_id: str) -> str:
    """workspace-statuses.ts:136-139: a known icon id, else the status's default one."""
    if isinstance(value, str) and value in ICONS:
        return value
    return DEFAULT_ICONS.get(status_id, DEFAULT_ICON)


def _label(value: Any, fallback: str = "") -> str:
    text = re.sub(r"\s+", " ", value).strip() if isinstance(value, str) else ""
    return text[:MAX_LABEL] or fallback


def _slug(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-") or "status"


def statuses(settings: Any) -> list[dict[str, str]]:
    """The configured columns, repaired: unique ids, a label and a known color each."""
    raw = getattr(settings, "workspace_statuses", None)
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw if isinstance(raw, list) else []):
        if not isinstance(item, dict):
            continue
        label = _label(item.get("label"))
        ident = re.sub(r"[^a-z0-9_-]+", "-", str(item.get("id") or "").strip().lower()).strip("-")
        ident = ident or _slug(label)
        if not label or ident in seen:
            continue
        seen.add(ident)
        color = item.get("color") if item.get("color") in COLORS else COLORS[index % len(COLORS)]
        out.append(dict(id=ident, label=label, color=color, icon=icon_of(item.get("icon"), ident)))
    return out[:MAX_COLUMNS] or [dict(s) for s in DEFAULTS]


def lane_of(value: str | None, columns: list[dict[str, str]]) -> str:
    ids = [c["id"] for c in columns]
    if value in ids:
        return value  # type: ignore[return-value]
    return DEFAULT_ID if DEFAULT_ID in ids else ids[0]


def _save(daemon, columns: list[dict[str, str]]) -> list[dict[str, str]]:
    update_settings(daemon.paths, {"workspace_statuses": columns})
    daemon.publish(
        "settings.changed",
        SettingsChangedEvent(settings=read_settings(daemon.paths), changed=["workspace_statuses"]),
    )
    return columns


def change(daemon, action: str, p) -> list[dict[str, str]]:
    """column_add / column_rename / column_icon / column_remove / column_move. A removed column's cards go
    to the default column, the last column cannot be removed."""
    columns = statuses(read_settings(daemon.paths))
    ids = [c["id"] for c in columns]
    if action == "column_add":
        label = _label(p.label)
        if not label:
            raise RpcError(ErrorCode.INVALID_PARAMS, "Enter a status name.")
        if len(columns) >= MAX_COLUMNS:
            raise RpcError(ErrorCode.REFUSED, "The board has no room for another status.")
        if label.casefold() in {c["label"].casefold() for c in columns}:
            raise RpcError(ErrorCode.CONFLICT, "A status with that name already exists.")
        base = _slug(label)
        ident = base
        n = 2
        while ident in ids:
            ident, n = f"{base}-{n}", n + 1
        color = p.filters.get("color") if p.filters.get("color") in COLORS else None
        columns.append(
            dict(
                id=ident,
                label=label,
                color=color or COLORS[len(columns) % len(COLORS)],
                icon=icon_of(p.filters.get("icon"), ident),
            )
        )
        return _save(daemon, columns)
    if p.lane not in ids:
        raise RpcError(ErrorCode.NOT_FOUND, "Unknown status")
    index = ids.index(p.lane)
    if action == "column_icon":
        icon = p.filters.get("icon")
        if icon not in ICONS:
            raise RpcError(ErrorCode.INVALID_PARAMS, "Unknown status icon")
        columns[index]["icon"] = icon
        return _save(daemon, columns)
    if action == "column_rename":
        label = _label(p.label)
        if not label:
            raise RpcError(ErrorCode.INVALID_PARAMS, "Enter a status name.")
        if any(c["label"].casefold() == label.casefold() for c in columns if c["id"] != p.lane):
            raise RpcError(ErrorCode.CONFLICT, "A status with that name already exists.")
        columns[index]["label"] = label
        if p.filters.get("color") in COLORS:
            columns[index]["color"] = p.filters["color"]
        if p.filters.get("icon") in ICONS:
            columns[index]["icon"] = p.filters["icon"]
        return _save(daemon, columns)
    if action == "column_move":
        target = max(0, min(len(columns) - 1, int(p.position or 0)))
        columns.insert(target, columns.pop(index))
        return _save(daemon, columns)
    if action == "column_remove":
        if len(columns) == 1:
            raise RpcError(ErrorCode.REFUSED, "The board needs at least one status.")
        columns.pop(index)
        fallback = lane_of(None, columns)
        with daemon.store.tx() as c:
            c.execute("UPDATE worktrees SET lane=? WHERE lane=?", (fallback, p.lane))
        return _save(daemon, columns)
    raise RpcError(ErrorCode.INVALID_PARAMS, "Unknown board action")
