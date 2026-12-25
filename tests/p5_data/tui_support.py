"""The TUI on top of the real P5 data services: a FakeClient whose usage / sessions / accounts /
mcp / settings calls go to a FakeDaemon (real handlers, temp folders), and whose events come from
it. So a Pilot test presses a key and the same code runs as with a daemon."""

from __future__ import annotations

import asyncio
from typing import Any

from pepo.contracts.p5_data import P5_DATA_METHODS
from pepo.contracts.r2_data import R2_DATA_METHODS
from pepo.contracts.rpc import dump
from pepo.contracts.testing import FakeDaemon
from pepo.settings import read_settings, update_settings
from pepo.tui.app import PepoApp
from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient, demo_data
from pepo.tui.settings.fields import ActionRow
from pepo.tui.settings.screen import SettingsScreen, open_settings
from tests.tui.test_people import settle
from tests.waiting import patience


async def bridge(
    tmp_path, *, modules: tuple[str, ...] = ("accounts", "usage", "sessions", "mcp")
) -> tuple[FakeDaemon, FakeClient]:
    d = FakeDaemon.open(tmp_path)
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    # the demo's projects and worktrees exist in the daemon too
    for p in client.projects:
        d.store.conn.execute(
            "INSERT INTO projects(id,name,path,created_at) VALUES(?,?,?,1)", (p.id, p.name, p.path)
        )
    for w in client.worktrees:
        d.store.conn.execute(
            "INSERT INTO worktrees(id,project_id,name,path,branch,created_at) VALUES(?,?,?,?,?,1)",
            (w.id, w.project_id, w.name, w.path, w.branch),
        )
    update_settings(d.paths, {"onboarding": dump(client.settings)["onboarding"]})
    await d.setup_modules(*modules)

    def forward(method: str):
        async def handler(params: dict[str, Any]) -> Any:
            res = await d.invoke(method, params, client="tui")
            return res.model_dump(mode="json")

        return handler

    for method in (*P5_DATA_METHODS, *R2_DATA_METHODS):
        client.handlers[method] = forward(method)

    async def settings_update(params: dict[str, Any]) -> Any:
        params = dict(params)
        reset = params.pop("reset", None) or []
        update_settings(d.paths, params, reset=reset)
        settings = dump(read_settings(d.paths))
        await client.emit(
            "settings.changed", {"settings": settings, "changed": sorted({*params, *reset})}
        )
        return settings

    client.handlers["settings.get"] = lambda p: dump(read_settings(d.paths))
    client.handlers["settings.update"] = settings_update
    client.handlers.setdefault("terminal.close", lambda p: {"ok": True})

    def relay(topic: str, data: Any) -> None:
        asyncio.get_running_loop().create_task(client.emit(topic, data))

    d.add_listener(["*"], relay)
    return d, client


def make_app(client: FakeClient) -> PepoApp:
    return PepoApp(client=client, now=lambda: DEMO_NOW, attach=FakeAttachFactory())


async def open_section(app: PepoApp, pilot: Any, section: str) -> Any:
    await asyncio.wait_for(app.loaded.wait(), 5)
    open_settings(app, section)
    await settle(pilot, lambda: isinstance(app.screen, SettingsScreen) and app.screen.ctx.loaded)
    scr = app.screen
    await settle(pilot, lambda: scr._body(section) is not None and scr._body(section).is_attached)
    await pilot.pause(0.3)
    return scr._body(section)


def words(widget: Any) -> str:
    return str(widget.render())


async def press(pilot: Any, button: Any) -> None:
    button.focus()
    button.action_press()
    await pilot.pause(0.2)


async def quiet(pilot: Any, body: Any) -> None:
    """Wait until the section has finished drawing its list (a change and the event it causes
    each draw it once), so a press lands on a row that stays."""
    for _ in patience():
        await pilot.pause(0.1)
        busy = body._draw_lock.locked() or any(
            w.group in ("ac-load", "ac-draw", "mc-load", "mc-draw", "row-action") and w.is_running
            for w in body.workers
        )
        # a row that was just mounted composes its own parts a moment later
        busy = busy or any(not row.query(".a-state") for row in body.query(ActionRow))
        if not busy:
            await pilot.pause(0.1)
            if not body._draw_lock.locked():
                return
    raise AssertionError("the section never settled")
