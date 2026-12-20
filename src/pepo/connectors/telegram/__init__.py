"""Telegram connector (P3 lane L): getUpdates long-poll in, sendMessage out.

The hub imports this package on demand and calls `make(ctx)` (contracts.connectors.Connector).
Ported from tmp/orca/src/main/telegram (MIT, see THIRD_PARTY_NOTICES.md).
"""

from __future__ import annotations

from pepo.contracts.connectors import ConnectorContext

from .connector import TelegramConnector


def make(ctx: ConnectorContext) -> TelegramConnector:
    return TelegramConnector(ctx)


__all__ = ["TelegramConnector", "make"]
