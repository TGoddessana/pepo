"""Fixtures for the e2e suite: a fresh pepo world per test, torn down even when the test fails."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest

from .harness import PepoE2E


@pytest.fixture
def make_world(tmp_path) -> Iterator[Callable[..., PepoE2E]]:
    worlds: list[PepoE2E] = []

    def make(name: str = "w", start: bool = True, **env: str) -> PepoE2E:
        w = PepoE2E(tmp_path / name, **env)
        worlds.append(w)
        if start:
            w.start_daemon()
        return w

    yield make
    for w in worlds:
        w.close()


@pytest.fixture
def world(make_world) -> PepoE2E:
    return make_world()
