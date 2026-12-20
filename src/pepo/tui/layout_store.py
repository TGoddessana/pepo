"""The layout lives in the daemon (layout.get / layout.set with rev).

Writers read-modify-write with `if_rev`; on CONFLICT they reload and apply the change again.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from pepo.contracts.models import LayoutState, LayoutValue
from pepo.contracts.rpc import ErrorCode, RpcError, dump

RETRIES = 4


class LayoutConflict(Exception):
    pass


async def aget_layout(client: Any, key: str) -> LayoutState:
    return LayoutState.model_validate(await client.call("layout.get", {"key": key}))


async def aupdate_layout(
    client: Any,
    key: str,
    fn: Callable[[LayoutValue], LayoutValue | None | Awaitable[LayoutValue | None]],
    current: LayoutState | None = None,
) -> LayoutState:
    """Async read-modify-write over AsyncClient. Starts from `current` if given (no extra read)."""
    cur = current
    for _ in range(RETRIES):
        if cur is None:
            cur = await aget_layout(client, key)
        value = cur.value.model_copy(deep=True)
        r = fn(value)
        if hasattr(r, "__await__"):
            r = await r  # type: ignore[misc]
        new = r or value
        try:
            res = await client.call(
                "layout.set", {"key": key, "value": dump(new), "if_rev": cur.rev}
            )
            return LayoutState.model_validate(res)
        except RpcError as e:
            if e.code != ErrorCode.CONFLICT:
                raise
            cur = None
    raise LayoutConflict(key)
