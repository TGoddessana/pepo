"""Domain module for the store: layout.get / layout.set.

The store itself is opened by the daemon before any domain setup (DaemonContext.store), so this
module has no setup. The app uses one layout row, key "main".
"""

from __future__ import annotations

import json
import logging

from pepo.contracts.ids import now_ms
from pepo.contracts.models import LayoutState, LayoutValue
from pepo.contracts.rpc import (
    ErrorCode,
    LayoutChangedEvent,
    LayoutKey,
    LayoutSetParams,
    RpcError,
)
from pepo.contracts.runtime import CallContext, DaemonContext, Store, rpc_method

log = logging.getLogger("pepo.store")


def read_layout(store: Store, key: str) -> LayoutState:
    row = store.conn.execute(
        "SELECT key, value, rev, updated_at FROM layout WHERE key=?", (key,)
    ).fetchone()
    if row is None:
        # Nothing stored yet: a default value at rev 0, so `layout.set(if_rev=0)` creates it.
        return LayoutState(key=key, value=LayoutValue(), rev=0, updated_at=0)
    return LayoutState(
        key=row["key"],
        value=LayoutValue.model_validate(json.loads(row["value"])),
        rev=row["rev"],
        updated_at=row["updated_at"],
    )


def write_layout(store: Store, key: str, value: LayoutValue, if_rev: int | None) -> LayoutState:
    """Optimistic concurrency: with if_rev, refuse (CONFLICT) when the stored rev differs."""
    with store.tx() as conn:
        row = conn.execute("SELECT rev FROM layout WHERE key=?", (key,)).fetchone()
        current = row["rev"] if row else 0
        if if_rev is not None and if_rev != current:
            raise RpcError(
                ErrorCode.CONFLICT,
                f"layout {key!r} changed (rev {current}, expected {if_rev})",
                {"key": key, "rev": current},
            )
        rev = current + 1
        at = now_ms()
        conn.execute(
            "INSERT INTO layout(key, value, rev, updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, rev=excluded.rev, "
            "updated_at=excluded.updated_at",
            (key, value.model_dump_json(), rev, at),
        )
    return LayoutState(key=key, value=value, rev=rev, updated_at=at)


@rpc_method("layout.get")
async def layout_get(cc: CallContext, p: LayoutKey) -> LayoutState:
    return read_layout(cc.daemon.store, p.key)


@rpc_method("layout.set")
async def layout_set(cc: CallContext, p: LayoutSetParams) -> LayoutState:
    daemon: DaemonContext = cc.daemon
    state = write_layout(daemon.store, p.key, p.value, p.if_rev)
    daemon.publish("layout.changed", LayoutChangedEvent(layout=state))
    return state
