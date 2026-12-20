"""Slack connector (P3 lane K): Socket Mode straight from the daemon. See connector.py."""

from __future__ import annotations

from typing import Any

from .connector import SlackConnector


def make(ctx: Any) -> SlackConnector:
    return SlackConnector(ctx)


__all__ = ["SlackConnector", "make"]
