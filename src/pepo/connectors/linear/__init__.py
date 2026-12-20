"""Linear connector (P3 lane M): polls GraphQL with the owner's API key, comments as the owner.
The hub imports this package and calls make(ctx) (contracts/connectors.py Connector)."""

from __future__ import annotations

from pepo.contracts.connectors import ConnectorContext

from .connector import LinearConnector


def make(ctx: ConnectorContext) -> LinearConnector:
    return LinearConnector(ctx)


__all__ = ["LinearConnector", "make"]
