"""Helpers for CLI command modules."""

from __future__ import annotations

import json
import sys
from typing import Any

from pepo.client import DaemonNotRunning, SyncClient
from pepo.contracts.rpc import RpcError


def call(method: str, params: dict[str, Any] | None = None) -> Any:
    """One RPC call; exits with a readable message on errors (agents read this output)."""
    try:
        with SyncClient() as c:
            return c.call(method, params or {})
    except DaemonNotRunning:
        print(
            "pepo: the daemon is not running. Start it with `pepo daemon start`.", file=sys.stderr
        )
        raise SystemExit(3) from None
    except RpcError as e:
        print(f"pepo: {e.message}", file=sys.stderr)
        raise SystemExit(2) from None


def out(result: Any, as_json: bool = True) -> None:
    if as_json or not isinstance(result, str):
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(result)


def drop_none(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}
