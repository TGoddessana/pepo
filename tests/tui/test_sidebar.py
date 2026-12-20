"""The sidebar's layout and mouse: nothing moves when a row is selected, fold marks, the "+" menus,
new chats, adding a project."""

from __future__ import annotations

import asyncio
from typing import Any

from pepo.tui import fake_bots
from pepo.tui.app import PepoApp
from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient, demo_data
from pepo.tui.screens.new_bot import NewBotScreen
from pepo.tui.screens.new_project import NewProjectScreen
from pepo.tui.screens.new_workspace import NewWorkspaceScreen
from pepo.tui.theme import TOKENS
from pepo.tui.widgets.add_menu import AddMenu
from pepo.tui.widgets.sidebar import Sidebar, SidebarItem

SIZE = (160, 45)
MINA = f"bot:{fake_bots.MINA}"


def make_app(bots_on: bool = True) -> tuple[PepoApp, FakeClient]:
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    fake_bots.install(client, now_ms=DEMO_NOW, bots_on=bots_on)
    return PepoApp(client=client, now=lambda: DEMO_NOW, attach=FakeAttachFactory()), client


async def ready(pilot: Any, app: PepoApp) -> None:
    await asyncio.wait_for(app.loaded.wait(), 5)
    await pilot.pause(0.2)


def items(app: PepoApp, spaces: bool = True) -> list[SidebarItem]:
    rows = [c for c in app.query_one(Sidebar).list.children if isinstance(c, SidebarItem)]
    return [c for c in rows if spaces or c.spec.kind != "space"]


def item(app: PepoApp, key: str) -> SidebarItem:
    return next(i for i in items(app) if i.spec.key == key)


def keys(app: PepoApp) -> list[str]:
    return [i.spec.key for i in items(app, spaces=False)]


async def click_add(pilot: Any, app: PepoApp, key: str) -> None:
    it = item(app, key)
    await pilot.click(it, offset=(it.region.width - 3, 0))
    await pilot.pause(0.1)


async def test_selecting_a_row_moves_nothing():
    """The focus bar took a column of the selected row only, so its text jumped one cell."""
    app, _ = make_app()
    async with app.run_test(size=SIZE) as pilot:
        await ready(pilot, app)
        sb = app.query_one(Sidebar)
        sb.list.focus()
        for it in items(app):
            if it.disabled:
                continue
            sb.list.index = None
            await pilot.pause()
            before = (it.render().plain, it.content_region)
            sb.list.index = items(app).index(it)
            await pilot.pause()
            assert it.has_class("-highlight")
            assert (it.render().plain, it.content_region) == before, it.spec.key


async def test_blank_rows_group_the_sidebar():
    """Two blank rows above a section, none under its label, one between bots and projects."""
    app, _ = make_app()
    async with app.run_test(size=SIZE) as pilot:
        await ready(pilot, app)
        sb = app.query_one(Sidebar)

        def lines() -> list[str]:
            x, y, w, h = sb.region
            strips = app.screen._compositor.render_strips()[y : y + h]
            return [s.crop(x, x + w).text.rstrip() for s in strips]

        def at(text: str) -> int:
            return next(i for i, ln in enumerate(lines()) if text in ln)

        drawn = lines()
        assert set(drawn[0].strip()) == {"▗", "▄", "▖"} and set(drawn[2].strip()) == {"▝", "▀", "▘"}
        assert "Search" in drawn[1] and drawn[1].rstrip(" ▌").endswith("^K")
        assert not set("".join(drawn)) & set("─│╭╮╰╯")
        for label in ("BOTS 3", "PROJECTS 2"):
            n = at(label)
            assert drawn[n - 2 : n] == ["", ""] and drawn[n - 3] and drawn[n + 1], label
        for key in [i.spec.key for i in items(app) if i.spec.kind in ("bot", "project")]:
            row = item(app, key).region.y - sb.region.y
            first = "BOTS 3" in drawn[row - 1] or "PROJECTS 2" in drawn[row - 1]
            assert first or (drawn[row - 1] == "" and drawn[row - 2]), key
        # one text edge: labels, project names and the worktrees' status marks
        name, wt = item(app, "prj:p-api"), item(app, "wt:wt-infra")
        text = name.render().plain
        assert text.index("acme/api") == len(wt.render().plain) - len(wt.render().plain.lstrip())
        await pilot.click(item(app, "nav:search"), offset=(5, 0))  # anywhere on the field
        await pilot.pause(0.1)
        assert type(app.screen).__name__ == "PaletteScreen"
        await pilot.press("escape")
        # a short window has no rows to spare
        tall = sum(i.outer_size.height + i.styles.margin.height for i in items(app))
        await pilot.resize_terminal(160, 24)
        await pilot.pause(0.2)
        assert sb.has_class("-compact")
        drawn = lines()
        assert drawn[0].strip(" ▌").startswith("Search") and "▄" not in "".join(drawn)
        assert drawn[at("BOTS 3") - 1] == "" and drawn[at("BOTS 3") - 2]
        short = sum(i.outer_size.height + i.styles.margin.height for i in items(app))
        assert short <= tall - 5


async def test_the_plus_is_a_button_only_under_the_mouse_or_the_cursor():
    app, _ = make_app()
    async with app.run_test(size=SIZE) as pilot:
        await ready(pilot, app)
        sb = app.query_one(Sidebar)

        def look(key: str) -> str:
            return str(item(app, key).render().spans[-1].style)

        sb.list.index = items(app).index(item(app, "nav:home"))
        await pilot.pause()
        assert " on " not in look("sec:bots") and " on " not in look("prj:p-api")
        sb.list.index = items(app).index(item(app, "sec:bots"))
        await pilot.hover(item(app, "prj:p-api"), offset=(8, 0))
        await pilot.pause()
        assert TOKENS["button"] in look("sec:bots") and TOKENS["button"] in look("prj:p-api")
        it = item(app, "prj:p-api")
        await pilot.hover(it, offset=(it.region.width - 3, 0))
        await pilot.pause()
        assert TOKENS["focus-bar"] in look("prj:p-api")
        await pilot.hover(item(app, "nav:home"), offset=(8, 0))
        await pilot.pause()
        assert " on " not in look("prj:p-api")


async def test_the_fold_mark_folds_and_the_name_opens():
    app, _ = make_app()
    async with app.run_test(size=SIZE) as pilot:
        await ready(pilot, app)
        before = app.state.layout_value.active_group
        await pilot.click(item(app, MINA), offset=(1, 0))  # the mark: unfolds, opens nothing
        await pilot.pause(0.1)
        assert f"new-chat:{fake_bots.MINA}" in keys(app)
        assert app.state.layout_value.active_group == before
        for _ in range(2):  # the name opens the Home Chat and never folds the bot
            await pilot.click(item(app, MINA), offset=(12, 0))
            await pilot.pause(0.2)
            assert f"new-chat:{fake_bots.MINA}" in keys(app)
        assert (app.state.layout_value.active_group or "").startswith("bot-chat:")
        # keys: Space on the bot, then on the section headers
        app.query_one(Sidebar).list.focus()
        await pilot.press("space")
        await pilot.pause(0.1)
        assert f"new-chat:{fake_bots.MINA}" not in keys(app)
        assert item(app, MINA).is_open  # folded, its row stands for the open chat
        await pilot.click(item(app, "sec:bots"), offset=(6, 0))
        await pilot.click(item(app, "sec:projects"), offset=(1, 0))
        await pilot.pause(0.1)
        assert keys(app) == ["nav:search", "nav:home", "sec:bots", "sec:projects"]


async def test_bots_plus_menu():
    app, _ = make_app()
    async with app.run_test(size=SIZE) as pilot:
        await ready(pilot, app)
        await click_add(pilot, app, "sec:bots")
        assert isinstance(app.screen, AddMenu)
        assert [i.label for i in app.screen.items] == ["New bot", "New group"]
        await pilot.press("escape")
        assert not isinstance(app.screen, AddMenu)
        await click_add(pilot, app, "sec:bots")
        await pilot.click(offset=(100, 30))  # anywhere else closes it
        assert not isinstance(app.screen, AddMenu)
        await click_add(pilot, app, "sec:bots")
        await pilot.press("n")
        await pilot.pause(0.2)
        assert isinstance(app.screen, NewBotScreen)


async def test_projects_plus_menu_and_the_plus_of_one_project():
    app, _ = make_app()
    async with app.run_test(size=SIZE) as pilot:
        await ready(pilot, app)
        await click_add(pilot, app, "sec:projects")
        assert isinstance(app.screen, AddMenu)
        await pilot.press("enter")  # the first entry
        await pilot.pause(0.1)
        assert isinstance(app.screen, NewWorkspaceScreen)
        await pilot.press("escape")
        await click_add(pilot, app, "prj:p-api")
        assert isinstance(app.screen, NewWorkspaceScreen)
        assert app.screen.project_id == "p-api"
        await pilot.press("escape")
        # the + key: the project the cursor is in
        sb = app.query_one(Sidebar)
        sb.list.index = items(app).index(item(app, "wt:wt-zod"))
        sb.list.focus()
        await pilot.press("plus")
        await pilot.pause(0.1)
        assert isinstance(app.screen, NewWorkspaceScreen)
        assert app.screen.project_id == "p-web"


async def test_new_chat_row_opens_one_empty_chat():
    app, client = make_app()
    async with app.run_test(size=SIZE) as pilot:
        await ready(pilot, app)
        await pilot.click(item(app, MINA), offset=(1, 0))
        await pilot.pause(0.1)
        opened = []
        for _ in range(2):  # a second click opens the same chat while it has no message
            await pilot.click(item(app, f"new-chat:{fake_bots.MINA}"), offset=(14, 0))
            await pilot.pause(0.3)
            opened.append(app.state.layout_value.active_group)
        assert opened[0] == opened[1] and opened[0].startswith("bot-chat:")
        calls = [p for m, p in client.calls if m == "bot.chat.open"]
        assert calls == [{"bot": fake_bots.MINA, "kind": "chat"}]
        assert app.state.group().tabs[0].title == "mina · New chat"


async def test_empty_sidebar_offers_the_first_bot_and_project():
    app, client = make_app(bots_on=False)
    client.projects.clear()
    client.worktrees.clear()
    async with app.run_test(size=SIZE) as pilot:
        await ready(pilot, app)
        assert keys(app) == [
            "nav:search",
            "nav:home",
            "sec:bots",
            "new:bot",
            "sec:projects",
            "new:project",
        ]
        assert item(app, "nav:home").is_open  # the board fills the center: nothing else is open
        await click_add(pilot, app, "sec:bots")
        assert [i.enabled for i in app.screen.items] == [True, False]  # a group needs two bots
        await pilot.press("g")
        assert isinstance(app.screen, AddMenu)


async def test_add_project(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    app, client = make_app()
    project = {"id": "p-new", "name": "my-app", "path": str(tmp_path), "created_at": DEMO_NOW}

    def add(p: dict[str, Any]) -> dict[str, Any]:
        assert p["path"] == str(tmp_path)
        return project

    client.handlers["project.add"] = add
    base = client.handlers.get("worktree.list")
    wt = {
        "id": "wt-new",
        "project_id": "p-new",
        "name": "main",
        "path": str(tmp_path),
        "branch": "main",
        "created_at": DEMO_NOW,
    }
    async with app.run_test(size=SIZE) as pilot:
        await ready(pilot, app)
        client.handlers["worktree.list"] = lambda p: {
            "worktrees": [*(base(p)["worktrees"] if base else []), wt]
        }
        await click_add(pilot, app, "sec:projects")
        await pilot.press("p")
        await pilot.pause(0.1)
        screen = app.screen
        assert isinstance(screen, NewProjectScreen)
        field = screen.query_one("#np-path")
        field.value = f"'{tmp_path}'"
        await pilot.press("enter")
        await pilot.pause(0.3)
        assert not isinstance(app.screen, NewProjectScreen)
        assert "prj:p-new" in keys(app) and app.state.layout_value.active_group == "wt-new"
