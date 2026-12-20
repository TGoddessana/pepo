"""Bot item state both sides derive: snoozed, stale, and the Home panel's groups.

In contracts (v2.0) because the daemon (needs-you, stale checks) and the TUI (Home panel groups)
must agree on them. Pure functions over contracts.models.BotItem, no I/O.

Ported from stablyai/orca @ 19f0a42 (MIT, see THIRD_PARTY_NOTICES.md):
- stale, snooze:  tmp/orca/src/shared/bots/bot-items.ts:96-104,365-414
- groups:         tmp/orca/src/shared/bots/bot-item-groups.ts:40-57,89-101
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from pepo.contracts.models import BotItem
from pepo.contracts.status import (
    DAY_MS,
    ItemGroup,
    ItemLinkKind,
    ItemStatus,
    ItemWorkerState,
    is_open_item_status,
)

CLOSED = (ItemStatus.DONE, ItemStatus.CANCELED)


# ------------------------------------------------------------------------------- derived state


def is_snoozed(item: BotItem, now: int) -> bool:
    """orca: bot-items.ts:368-373. Snoozed is derived, never a status."""
    return (
        is_open_item_status(item.status)
        and item.snoozed_until is not None
        and item.snoozed_until > now
    )


def activity_at(item: BotItem, now: int) -> int:
    """orca: bot-items.ts:377-384."""
    if item.snoozed_until is not None and item.snoozed_until <= now:
        return max(item.last_activity_at, item.snoozed_until)
    return item.last_activity_at


def has_live_worker(item: BotItem) -> bool:
    """orca: bot-items.ts:96-104 (isLiveBotItemWorker / isBotItemLive)."""
    return any(
        ln.kind == ItemLinkKind.DISPATCH
        and ln.state in (ItemWorkerState.WORKING, ItemWorkerState.UNKNOWN)
        for ln in item.links
    )


def is_stale(item: BotItem, stale_days: int | None, now: int) -> bool:
    """orca: bot-items.ts:393-401. Planned, In progress or Waiting with no open work, untouched
    for the bot's stale days; never Needs you, never snoozed; None days: never."""
    return (
        stale_days is not None
        and not is_snoozed(item, now)
        and item.status in (ItemStatus.PLANNED, ItemStatus.WORKING, ItemStatus.WAITING)
        and now - activity_at(item, now) >= stale_days * DAY_MS
        and not has_live_worker(item)
    )


def stale_age_days(item: BotItem, stale_days: int | None, now: int) -> int | None:
    """orca: bot-items.ts:404-413."""
    if not is_stale(item, stale_days, now):
        return None
    return max(1, (now - activity_at(item, now)) // DAY_MS)


def group_of(item: BotItem, stale_days: int | None, now: int) -> ItemGroup:
    """orca: bot-item-groups.ts:89-101."""
    if item.status in CLOSED:
        return ItemGroup.CLOSED
    if is_snoozed(item, now):
        return ItemGroup.SNOOZED
    if is_stale(item, stale_days, now):
        return ItemGroup.STALE
    return ItemGroup(item.status.value)


def group_items(
    items: Iterable[BotItem], stale_days: Callable[[str], int | None], now: int
) -> dict[ItemGroup, list[BotItem]]:
    """Every group in display order; latest change first, Snoozed soonest back first."""
    out: dict[ItemGroup, list[BotItem]] = {g: [] for g in ItemGroup}
    for it in items:
        out[group_of(it, stale_days(it.owner_bot_id), now)].append(it)
    for g, rows in out.items():
        if g == ItemGroup.SNOOZED:
            rows.sort(key=lambda i: (i.snoozed_until or 0, i.number))
        else:
            rows.sort(key=lambda i: (-activity_at(i, now), -i.number))
    return out
