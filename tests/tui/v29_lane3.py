"""Helpers for the lane 3 tests (appearance, notifications, skills, onboarding, checklist):
a FakeClient that also answers the calls those pages make, with a real skills library on temp
folders, so what Install does is the real thing and nothing leaves the temp dir."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from pepo.contracts.paths import PepoPaths
from pepo.contracts.rpc import (
    ErrorCode,
    OnboardingChecklist,
    OnboardingState,
    RpcError,
    Settings,
    dump,
)
from pepo.daemon.testing import temp_paths
from pepo.skills import library
from pepo.tui.app import PepoApp
from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient, demo_data
from tests.waiting import patience

__all__ = [
    "settle",
    "ready",
    "add_project_window_is_up",
    "fresh_settings",
    "make_app",
    "equip",
    "press_text",
    "page_title",
]


async def settle(pilot: Any, check: Any) -> None:
    """Wait for `check()` (tests/waiting.py: the suite runs on busy machines, three lanes at a time)."""
    for _ in patience():
        await pilot.pause(0.05)
        if check():
            return
    raise AssertionError("not reached")


AGENTS = [
    {
        "id": "claude",
        "name": "Claude Code",
        "command": "claude",
        "path": "/usr/bin/claude",
        "version": "2.1.346",
        "chat": True,
        "disabled": False,
    },
    {
        "id": "codex",
        "name": "Codex",
        "command": "codex",
        "path": None,
        "version": None,
        "chat": False,
        "disabled": False,
    },
]


def fresh_settings(**kw: Any) -> Settings:
    """A first start: onboarding never seen."""
    kw.setdefault("onboarding", None)
    return Settings(**kw)


def closed_settings(*, hidden: bool = False, step: int = 4, **kw: Any) -> Settings:
    """Onboarding closed long ago (a real one: it went through the pages)."""
    return Settings(
        onboarding=OnboardingState(
            closed_at=1,
            outcome="completed",
            last_completed_step=step,
            checklist=OnboardingChecklist(sidebar_hidden=hidden),
        ),
        **kw,
    )


def equip(client: FakeClient, tmp_path: Path, agents: list[dict] | None = None) -> PepoPaths:
    """Handlers for agent.detect, skills.*, notify.test, project.update, connectors.list."""
    paths = temp_paths(tmp_path / "lane3")
    paths.skills_home.mkdir(parents=True, exist_ok=True)
    paths.agent_home.mkdir(parents=True, exist_ok=True)
    client.paths = paths  # type: ignore[attr-defined]
    client.notified = 0  # type: ignore[attr-defined]
    client.gh_login_calls = []  # type: ignore[attr-defined]
    found = AGENTS if agents is None else agents

    def skills_list(p: dict) -> dict:
        return {"skills": [dump(s) for s in library.list_skills(paths)]}

    def skills_install(p: dict) -> dict:
        if getattr(client, "refuse_install", None):
            raise RpcError(ErrorCode.REFUSED, client.refuse_install)  # type: ignore[attr-defined]
        done = library.install(
            paths, p.get("names"), p.get("agents") or ["claude"], bool(p.get("replace"))
        )
        return {"installed": done}

    def notify_test(p: dict) -> dict:
        client.notified += 1  # type: ignore[attr-defined]
        return {"ok": True}

    def project_update(p: dict) -> dict:
        proj = next(x for x in client.projects if x.id == p["project_id"])
        if p.get("hook_settings") is not None:
            proj.hook_settings = p["hook_settings"]
        return dump(proj)

    client.handlers.update(
        {
            "agent.detect": lambda p: {"agents": found},
            "skills.list": skills_list,
            "skills.install": skills_install,
            "notify.test": notify_test,
            "project.update": project_update,
            "connectors.list": lambda p: {"connectors": [], "statuses": []},
        }
    )
    return paths


def make_app(client: FakeClient) -> PepoApp:
    return PepoApp(client=client, now=lambda: DEMO_NOW, attach=FakeAttachFactory())


def new_client(settings: Settings | None = None) -> FakeClient:
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    if settings is not None:
        client.settings = settings
    return client


async def loaded(app: PepoApp) -> None:
    await asyncio.wait_for(app.loaded.wait(), 15)


async def ready(app: PepoApp, pilot: Any) -> None:
    """The app loaded and the shell has read settings, skills and checked gh."""
    await loaded(app)
    await settle(
        pilot,
        lambda: (
            app.shell.settings is not None
            and app.shell.checklist.gh != "checking"
            and (not hasattr(app.client, "paths") or bool(app.shell.skills))
        ),
    )
    await pilot.pause(0.1)


def page_title(screen: Any) -> str:
    from textual.widgets import Static

    return str(screen.query_one("#ob-title", Static).render())


async def press_text(pilot: Any, text: str) -> None:
    await pilot.press(*text)


async def add_project_window_is_up(app: PepoApp, pilot: Any) -> None:
    """The Add project window is on screen and has built its parts (it starts a worker that looks
    for them; a test that ends before that would tear the window down under the worker)."""
    from pepo.tui.screens.new_project import NewProjectScreen

    await settle(pilot, lambda: isinstance(app.screen, NewProjectScreen))
    await settle(pilot, lambda: app.screen.query("#np-detail"))
    await pilot.pause(0.2)
