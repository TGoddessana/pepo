"""Lane F: the new screens draw only the characters tui/glyphs.py allows, in both glyph modes."""

from __future__ import annotations

import asyncio

import pytest

from pepo.contracts.status import DispatchStatus, WorkerState
from pepo.tui.fake_client import DEMO_NOW
from pepo.tui.settings.screen import open_settings
from pepo.tui.widgets.worker_dock import WorkerDock
from tests.tui.glyphcheck import assert_glyph_safe, glyph_mode
from tests.tui.test_v28_f_dock import make, opened


@pytest.mark.parametrize("mode", ["unicode", "ascii"])
@pytest.mark.parametrize("size", [(80, 24), (120, 36)])
async def test_dock_prompts_strip_and_settings(mode, size):
    with glyph_mode(mode):
        app, client, crew = make()
        crew.prompt("dsp_login", "Bash", "ls\nrm x\ny")
        crew.close(crew.prompt("dsp_docs", "Write", "x").id, "person", "allow")
        crew.add(
            "round",
            terminal_id="t-round",
            auto_close_at=DEMO_NOW + 60_000,
            status=DispatchStatus.COMPLETED,
            worker_state=WorkerState.SUCCEEDED,
        )
        async with app.run_test(size=size) as pilot:
            dock = await opened(app, pilot)
            chat = app.query_one("#chat-view")
            assert_glyph_safe(app, widget=chat, ascii_mode=mode == "ascii")
            dock.query_one("#dock-approvals").focus()
            await pilot.pause(0.1)
            assert_glyph_safe(app, widget=app.query_one(WorkerDock), ascii_mode=mode == "ascii")
            open_settings(app, "orchestration")
            await asyncio.sleep(0)
            await pilot.pause(0.3)
            assert_glyph_safe(app, ascii_mode=mode == "ascii")
