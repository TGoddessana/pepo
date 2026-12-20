"""GitHub connector (P3 lane M): polls with the owner's `gh api`, answers as the owner.
The hub imports this package and calls make(ctx) (contracts/connectors.py Connector)."""

from __future__ import annotations

from pepo.contracts.connectors import ConnectorContext

from .connector import GitHubConnector


def make(ctx: ConnectorContext) -> GitHubConnector:
    return GitHubConnector(ctx)


__all__ = ["GitHubConnector", "make"]
