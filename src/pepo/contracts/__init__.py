"""pepo contracts v1: the shared language of daemon, CLI and TUI. Only the integrator edits these;
lanes report change requests instead (docs/06 section 6)."""

from typing import Any

__all__ = ["CONTRACT_VERSION"]


def __getattr__(name: str) -> Any:
    # lazy, so `pepo.contracts.paths` / `.frames` stay pydantic-free for fast clients (hook, attach)
    if name == "CONTRACT_VERSION":
        from .rpc import CONTRACT_VERSION

        return CONTRACT_VERSION
    raise AttributeError(name)
