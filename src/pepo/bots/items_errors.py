"""Refused item writes, by orca's codes (tmp/orca/src/shared/bots/bot-items.ts:36-47), and how they
reach the wire: RpcError with `data.item_error` = the orca code, so the CLI and the TUI can tell
`item_changed` from `item_closed` without parsing words."""

from __future__ import annotations

from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import ItemErrorCode

_RPC_CODE = {
    ItemErrorCode.NOT_FOUND: ErrorCode.NOT_FOUND,
    ItemErrorCode.ITEM_CHANGED: ErrorCode.CONFLICT,
    ItemErrorCode.ITEM_CLOSED: ErrorCode.REFUSED,
    ItemErrorCode.NOT_OWNER: ErrorCode.REFUSED,
    ItemErrorCode.INVALID_ARGUMENT: ErrorCode.INVALID_PARAMS,
    ItemErrorCode.ITEM_HAS_OPEN_WORK: ErrorCode.BAD_STATE,
    ItemErrorCode.BAD_TRANSITION: ErrorCode.BAD_STATE,
}


class ItemError(RpcError):
    """An RpcError carrying the orca item code; raise it from anywhere in the items code."""

    def __init__(self, code: ItemErrorCode, message: str):
        super().__init__(_RPC_CODE[code], message, {"item_error": code.value})
        self.item_code = code


def invalid(message: str) -> ItemError:
    return ItemError(ItemErrorCode.INVALID_ARGUMENT, message)
