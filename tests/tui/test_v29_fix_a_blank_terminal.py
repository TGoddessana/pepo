"""Fix A5: New workspace with "none (shell only)" opens a plain terminal in the new worktree."""

from __future__ import annotations

import asyncio

from pepo.tui.fake_client import DEMO_NOW, FakeClient, demo_data
from pepo.tui.screens.new_workspace import NewWorkspace
from tests.tui.test_v29_settings_frame import app_of


async def test_blank_workspace_gets_a_default_shell_terminal_and_its_tab():
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = app_of(client)
    async with app.run_test(size=(160, 50)):
        await asyncio.wait_for(app.loaded.wait(), 5)
        project = app.state.sorted_projects()[0]
        wt_id = await app.create_workspace(
            NewWorkspace(project.id, "blank1", None, None, None, None)
        )
        await app.open_worktree(wt_id)
        calls = [p for m, p in client.calls if m == "terminal.create"]
        assert calls == [{"worktree_id": wt_id}]  # no argv: the shell setting applies
        assert "agent.launch" not in client.methods_called()
        terms = app.state.terminals_of(wt_id)
        assert len(terms) == 1
        group = next(g for g in app.state.layout_value.groups if g.id == wt_id)
        assert [t.target for t in group.tabs] == [terms[0].id]
        assert group.active == group.tabs[0].id
