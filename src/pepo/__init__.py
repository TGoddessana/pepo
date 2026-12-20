"""pepo: a terminal-first coding-agent orchestrator. Inspired by stablyai/orca (MIT)."""

from __future__ import annotations

__all__ = ["__version__"]


def _read_version() -> str:
    # The one place the version is written is pyproject.toml; an installed pepo reads it from its
    # own metadata. A source tree that was never installed (PYTHONPATH=src) has no metadata.
    try:
        from importlib.metadata import PackageNotFoundError, version
    except ImportError:  # pragma: no cover
        return "0.0.0+unknown"
    try:
        return version("pepo")
    except PackageNotFoundError:
        return "0.0.0+source"


def __getattr__(name: str) -> str:
    # lazy: `pepo status --needs-count` runs every few seconds and must not pay for importlib.metadata
    if name == "__version__":
        value = _read_version()
        globals()["__version__"] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
