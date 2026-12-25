"""Waiting for a condition by the clock, not by a number of tries.

A loop that gives up after 40 short pauses passes on a laptop and fails on a busy CI runner. Use
`for _ in patience():` around "pause, check, break": it goes on until the time is up, and costs
nothing extra where the condition comes true early."""

from __future__ import annotations

import time
from collections.abc import Iterator

PATIENCE_S = 30.0


def patience(seconds: float = PATIENCE_S) -> Iterator[int]:
    """0, 1, 2, ... until `seconds` have passed (always at least once)."""
    end = time.monotonic() + seconds
    n = 0
    while True:
        yield n
        n += 1
        if time.monotonic() > end:
            return
