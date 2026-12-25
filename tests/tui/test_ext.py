"""TUI extension points (pepo/tui/ext.py): what P2 lanes plug into."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from rich.text import Text
from textual.widgets import Static

from pepo.tui import ext
from pepo.tui.app import PepoApp
from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient, demo_data
from pepo.tui.widgets.panel import Panel
from pepo.tui.widgets.sidebar import RowSpec, Sidebar, SidebarItem
from pepo.tui.widgets.tabs import TabArea
from tests.tui.view_host import ViewApp
from tests.waiting import patience


class EchoView(Static):
    """Shows its target and every bot.changed event it hears."""

    def __init__(self, ctx: ext.ViewContext) -> None:
        super().__init__(f"echo {ctx.target}", id="echo")
        self.ctx = ctx
        self.heard: list[str] = []

    def on_mount(self) -> None:
        self._off = self.ctx.on_event(["bot.changed"], self._ev)

    def on_unmount(self) -> None:
        self._off()

    def _ev(self, topic: str, data: dict[str, Any]) -> None:
        self.heard.append(data["name"])
        self.update(f"echo {self.ctx.target} heard {','.join(self.heard)}")


class BotsSection:
    key = "bots"
    order = 0
    kinds = {"bot"}

    def __init__(self) -> None:
        self.names: list[str] = []

    async def load(self, client: Any) -> None:
        self.names = ["scout"]

    def apply_event(self, topic: str, data: dict[str, Any]) -> bool:
        if topic == "bot.changed":
            self.names.append(data["name"])
            return True
        return False

    def rows(self, now_ms: int) -> list[RowSpec]:
        out = [RowSpec("sec:bots", "section", lines=[(Text("BOTS"), Text(""))], selectable=False)]
        out += [RowSpec(f"bot:{n}", "bot", ref=n, lines=[(Text(n), Text(""))]) for n in self.names]
        return out

    def on_select(self, kind: str, ref: str) -> ext.OpenView | None:
        return ext.OpenView("bot-chat", ref, title=ref)


@pytest.fixture
def plugin():
    ext.reset_for_tests()
    ext.REGISTRY.loaded = True  # do not import real plugins in these tests
    ext.register_view("bot-chat", EchoView)
    ext.register_sidebar_section(BotsSection)
    ext.register_home(lambda ctx: Static("my home", id="my-home"))
    yield
    ext.reset_for_tests()


def texts(app: PepoApp) -> list[str]:
    items = [c for c in app.query_one(Sidebar).list.children if isinstance(c, SidebarItem)]
    return [i.render().plain.strip() for i in items]


async def test_section_rows_select_opens_view_tab_and_events_reach_it(plugin):
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = PepoApp(client=client, now=lambda: DEMO_NOW, attach=FakeAttachFactory())
    async with app.run_test(size=(200, 50)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        await pilot.pause()
        rows = texts(app)
        assert rows[0].startswith("Search") and rows[1] == "BOTS" and rows[2] == "scout"
        assert "bots arrive in P2" not in " ".join(rows)
        # home plugin replaced the placeholder
        assert app.query_one(Panel).query_one("#my-home", Static)

        await app.on_sidebar_selected(Sidebar.Selected("bot", "scout", ""))
        await pilot.pause()
        v = app.state.layout_value
        assert v.active_group == "bot-chat:scout"
        g = app.state.group()
        assert g is not None and g.tabs[0].kind == "bot-chat"
        echo = app.query_one(TabArea).query_one("#echo", EchoView)

        await client.emit("bot.changed", {"name": "nova"})
        await pilot.pause()
        assert echo.heard == ["nova"]
        assert "nova" in texts(app)
        # the view group survives a tab sync (it is not a worktree)
        app.state.sync_tabs()
        assert any(g.id == "bot-chat:scout" for g in app.state.layout_value.groups)


async def test_view_app_hosts_one_view_and_writes_layout(plugin):
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = ViewApp("bot-chat", "scout", client=client, layout_key="tmux:work")
    async with app.run_test(size=(100, 30)) as pilot:
        for _ in patience():
            await pilot.pause()
            if app.query("#echo"):
                break
        echo = app.query_one("#echo", EchoView)
        await app._on_event("bot.changed", 1, {"name": "nova"})
        assert echo.heard == ["nova"]
        await echo.ctx.open(ext.OpenView("bot-chat", "nova"))
        state = client.layouts["tmux:work"]
        assert state.value.active_group == "bot-chat:nova"


async def test_view_app_focuses_the_view(plugin):
    from textual.widgets import Input

    def focusable_view(ctx):
        from textual.containers import Vertical

        class V(Vertical):
            def compose(self):
                yield Static("x")
                yield Input(id="in")

        return V()

    ext.register_view("item", focusable_view)
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    app = ViewApp("item", "it_1", client=client, layout_key="main")
    async with app.run_test(size=(80, 20)) as pilot:
        for _ in patience():
            await pilot.pause()
            if app.focused is not None:
                break
        assert app.focused is not None and app.focused.id == "in"
