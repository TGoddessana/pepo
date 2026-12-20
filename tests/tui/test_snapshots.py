"""Snapshot tests (pytest-textual-snapshot) for the P1 screens of docs/05: the main work screen,
the new-workspace modal, the palette and the help screen, plus a narrow window. Fixed data (FakeClient + demo_data) and a fixed clock in UTC keep them stable.

Update after an intended change:  uv run pytest tests/tui/test_snapshots.py --snapshot-update
"""

from __future__ import annotations

import asyncio
import time

import pytest

from pepo.tui.app import PepoApp
from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient, demo_data
from pepo.tui.widgets.tabs import TabArea


@pytest.fixture(autouse=True)
def _utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def make() -> PepoApp:
    return PepoApp(
        client=FakeClient(demo_data(), now_ms=DEMO_NOW),
        now=lambda: DEMO_NOW,
        attach=FakeAttachFactory(),
    )


async def ready(pilot) -> None:
    app: PepoApp = pilot.app
    await asyncio.wait_for(app.loaded.wait(), 5)
    await pilot.pause(0.2)
    for area in app.query(TabArea):
        for view in area.views.values():
            view.term.flush_now()
    await pilot.pause()


def test_main_screen(snap_compare):
    """Sidebar with 2 projects, 4 worktrees, agents working / needs permission / done, a terminal
    tab, the right panel and 2 need you in the title and status bars."""
    assert snap_compare(make(), terminal_size=(160, 45), run_before=ready)


def test_main_screen_narrow(snap_compare):
    """100 cols: the right panel folds away (docs/05 narrow windows)."""
    assert snap_compare(make(), terminal_size=(100, 30), run_before=ready)


def test_new_workspace_modal(snap_compare):
    async def run_before(pilot):
        await ready(pilot)
        await pilot.press("ctrl+n")
        await pilot.pause()
        await pilot.press(*"fix/tax")
        await pilot.pause()

    assert snap_compare(make(), terminal_size=(160, 45), run_before=run_before)


def test_palette(snap_compare):
    async def run_before(pilot):
        await ready(pilot)
        await pilot.press("ctrl+k")
        await pilot.pause()
        await pilot.press(*"fix")
        await pilot.pause()

    assert snap_compare(make(), terminal_size=(160, 45), run_before=run_before)


def test_help_screen(snap_compare):
    async def run_before(pilot):
        await ready(pilot)
        await pilot.press("question_mark")
        await pilot.pause()

    assert snap_compare(make(), terminal_size=(160, 45), run_before=run_before)
