"""Shared helpers for the lane 1 settings tests: a temp PEPO_HOME and friends, the app with a
fake client, and a way into one section."""

from __future__ import annotations

import asyncio
import stat
from pathlib import Path
from typing import Any

import pytest
from textual.widgets import OptionList

from pepo.tui import fake_bots
from pepo.tui.app import PepoApp
from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient, demo_data
from pepo.tui.settings.screen import SettingsScreen, open_settings
from tests.tui.test_people import settle


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """Nothing here may touch the user's PEPO_HOME, ~/.agents, ~/.claude or their gh."""
    for name, folder in (
        ("PEPO_HOME", "pepo-home"),
        ("PEPO_WORKSPACES", "workspaces"),
        ("PEPO_SKILLS_HOME", "skills"),
        ("PEPO_AGENT_HOME", "agent-home"),
    ):
        monkeypatch.setenv(name, str(tmp_path / folder))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PEPO_NO_NOTIFY", "1")
    monkeypatch.setenv("PEPO_GH_BIN", str(fake_gh(tmp_path, "signed-in")))
    monkeypatch.setenv("SHELL", "/bin/zsh")
    (tmp_path / "pepo-home").mkdir()


def fake_gh(root: Path, mode: str) -> Path:
    """A `gh` that only answers `auth status`: signed-in, signed-out."""
    path = root / f"gh-{mode}"
    if mode == "signed-in":
        body = (
            'echo "github.com"; echo "  ✓ Logged in to github.com account octo (keyring)"; exit 0'
        )
    else:
        body = 'echo "You are not logged into any GitHub hosts. Run gh auth login to authenticate." >&2; exit 1'
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def make_client(bots: bool = True) -> FakeClient:
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    if bots:
        fake_bots.install(client, now_ms=DEMO_NOW)
    client.handlers.setdefault("terminal.close", lambda p: {"ok": True})
    return client


def make_app(client: FakeClient) -> PepoApp:
    return PepoApp(client=client, now=lambda: DEMO_NOW, attach=FakeAttachFactory())


async def open_section(app: PepoApp, pilot: Any, section: str, entry: str | None = None):
    """Open the settings page on a section; returns (screen, body)."""
    await asyncio.wait_for(app.loaded.wait(), 5)
    open_settings(app, section, entry)
    await settle(pilot, lambda: isinstance(app.screen, SettingsScreen) and app.screen.ctx.loaded)
    scr = app.screen
    assert isinstance(scr, SettingsScreen)
    await settle(pilot, lambda: scr._body(section) is not None and scr._body(section).is_attached)
    await pilot.pause(0.2)
    body = scr._body(section)
    assert body is not None
    return scr, body


def updates(client: FakeClient) -> list[dict[str, Any]]:
    return [p for m, p in client.calls if m == "settings.update"]


def list_ids(scr: SettingsScreen) -> list[str | None]:
    lst = scr.query_one("#st-list", OptionList)
    return [lst.get_option_at_index(i).id for i in range(lst.option_count)]
