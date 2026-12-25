"""PepoApp with the fake client: loading, live updates, modal, palette, layout writes."""

from __future__ import annotations

import asyncio
from typing import Any

from pepo.contracts.models import LayoutState, LayoutValue
from pepo.contracts.rpc import dump
from pepo.contracts.status import AgentListStatus, AgentState
from pepo.tui.app import PepoApp
from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient, demo_data
from pepo.tui.screens.new_workspace import NewWorkspaceScreen
from pepo.tui.widgets.palette import PaletteScreen, search
from pepo.tui.widgets.sidebar import Sidebar, SidebarItem
from pepo.tui.widgets.statusbar import StatusBar
from pepo.tui.widgets.tabs import TabArea
from tests.waiting import patience


def make_app(**kw) -> tuple[PepoApp, FakeClient, FakeAttachFactory]:
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    attach = FakeAttachFactory()
    app = PepoApp(client=client, now=lambda: DEMO_NOW, attach=attach, **kw)
    return app, client, attach


async def settle(pilot, app: PepoApp) -> None:
    await asyncio.wait_for(app.loaded.wait(), 5)
    await pilot.pause()
    await pilot.pause()


def rows(app: PepoApp) -> list[SidebarItem]:
    return [c for c in app.query_one(Sidebar).list.children if isinstance(c, SidebarItem)]


def row_text(app: PepoApp) -> list[str]:
    return [i.render().plain.strip() for i in rows(app)]


async def test_loads_everything_and_subscribes():
    app, client, _ = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await settle(pilot, app)
        assert set(client.topics) >= {"agent.status", "needs_you.changed", "layout.changed"}
        keys = [i.spec.key for i in rows(app)]
        assert "prj:p-web" in keys and "prj:p-api" in keys
        assert keys.index("wt:wt-round") < keys.index("ag:a-round")
        text = "\n".join(row_text(app))
        assert "fix/rounding" in text and "flaky-cart" in text and "zod-v4" in text
        assert "! codex · needs" in text
        assert "claude · done" in text
        assert "claude · editing" in text
        bar = app.query_one(StatusBar)
        assert bar.needs == 2 and bar.daemon == "connected"
        # first worktree selected, its tabs shown
        assert app.state.layout_value.active_group == "wt-round"
        area = app.query_one(TabArea)
        assert [tb.title for tb in area.group.tabs] == ["claude · fix/rounding", "zsh"]


async def test_agent_status_event_updates_only_that_row():
    app, client, _ = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await settle(pilot, app)
        before = {i.spec.key: i for i in rows(app)}
        sig_before = {k: i.spec.sig for k, i in before.items()}
        a = next(x for x in client.agents if x.id == "a-zod")
        a = a.model_copy(
            update={
                "state": AgentState.WORKING,
                "list_status": AgentListStatus.WORKING,
                "last_text": "running tests",
            }
        )
        await client.emit("agent.status", {"agent": dump(a)})
        await pilot.pause()
        after = {i.spec.key: i for i in rows(app)}
        assert after.keys() == before.keys()
        changed = {k for k in after if after[k].spec.sig != sig_before[k]}
        assert changed == {"ag:a-zod", "wt:wt-zod"}
        assert all(after[k] is before[k] for k in after)  # same widgets, updated in place
        assert "claude · running tests" in after["ag:a-zod"].render().plain


async def test_needs_you_and_new_worktree_events():
    app, client, _ = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await settle(pilot, app)
        await client.emit("needs_you.changed", {"count": 0, "entries": []})
        await pilot.pause()
        assert app.query_one(StatusBar).needs == 0
        wt = {
            "id": "wt-new",
            "project_id": "p-api",
            "name": "auth",
            "path": "/w/auth",
            "branch": "auth",
            "created_at": DEMO_NOW,
        }
        await client.emit("worktree.changed", {"worktree": wt})
        await pilot.pause()
        assert "wt:wt-new" in [i.spec.key for i in rows(app)]
        await client.emit("worktree.changed", {"worktree": wt, "removed": True})
        await pilot.pause()
        assert "wt:wt-new" not in [i.spec.key for i in rows(app)]


async def test_terminal_event_adds_a_tab_and_saves_layout():
    app, client, _ = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await settle(pilot, app)
        term = {
            "id": "t-new",
            "worktree_id": "wt-round",
            "title": "htop",
            "cwd": "/",
            "argv": ["htop"],
            "created_at": DEMO_NOW,
        }
        await client.emit("terminal.changed", {"terminal": term})
        await pilot.pause()
        area = app.query_one(TabArea)
        assert [tb.target for tb in area.group.tabs][-1] == "t-new"
        assert client.layouts["main"].rev >= 1  # persisted through layout.set
        stored = client.layouts["main"].value
        assert any(tb.target == "t-new" for g in stored.groups for tb in g.tabs)


async def test_select_worktree_and_agent_from_sidebar():
    app, client, attach = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await settle(pilot, app)
        lv = app.query_one(Sidebar).list
        keys = [i.spec.key for i in rows(app)]
        lv.index = keys.index("ag:a-flaky")
        lv.focus()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.pause()
        v = app.state.layout_value
        assert v.active_group == "wt-flaky"
        assert client.layouts["main"].value.active_group == "wt-flaky"
        assert "t-flaky" in attach.opened
        # the terminal got focus: keys go to the child, Ctrl+C included
        await pilot.press("x", "ctrl+c", "tab")
        await pilot.pause()
        assert b"".join(attach.opened["t-flaky"].sent) == b"x\x03\t"


async def test_prefix_keys_switch_tabs_and_send_literal_prefix():
    app, client, attach = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await settle(pilot, app)
        await app.open_terminal("t-round")
        await pilot.pause()
        g = app.state.group()
        assert g.active == "t-t-round"
        await pilot.press("ctrl+right_square_bracket", "n")
        await pilot.pause()
        assert app.state.group().active == "t-t-round-sh"
        await pilot.press("ctrl+right_square_bracket", "1")
        await pilot.pause()
        assert app.state.group().active == "t-t-round"
        await pilot.press("ctrl+right_square_bracket", "right_square_bracket")
        await pilot.pause()
        assert attach.opened["t-round"].sent[-1] == b"\x1d"


async def test_layout_changed_from_other_writer():
    app, client, _ = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await settle(pilot, app)
        v = app.state.layout_value.model_copy(deep=True)
        v.active_group = "wt-zod"
        ls = LayoutState(key="main", value=v, rev=50, updated_at=DEMO_NOW)
        await client.emit("layout.changed", {"layout": dump(ls)})
        await pilot.pause()
        assert app.state.layout.rev == 50
        assert app.query_one(TabArea).group.id == "wt-zod"
        # an older rev is ignored
        v2 = v.model_copy(deep=True)
        v2.active_group = "wt-round"
        await client.emit(
            "layout.changed",
            {"layout": dump(LayoutState(key="main", value=v2, rev=10, updated_at=DEMO_NOW))},
        )
        await pilot.pause()
        assert app.state.layout_value.active_group == "wt-zod"


async def test_layout_conflict_reloads_and_retries():
    app, client, _ = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await settle(pilot, app)
        # someone else wrote rev 7 meanwhile; our cached rev is stale
        other = LayoutValue(visible={"sidebar": True, "panel": False})
        client.layouts["main"] = LayoutState(key="main", value=other, rev=7, updated_at=0)
        await app.open_worktree("wt-zod")
        stored = client.layouts["main"]
        assert stored.rev == 8
        assert stored.value.active_group == "wt-zod"
        assert stored.value.visible["panel"] is False  # their change kept
        sets = [p for m, p in client.calls if m == "layout.set"]
        assert sets[-2]["if_rev"] != 7 and sets[-1]["if_rev"] == 7


async def test_new_workspace_modal_creates_and_launches():
    app, client, attach = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await settle(pilot, app)
        await pilot.press("ctrl+n")
        await pilot.pause()
        assert isinstance(app.screen, NewWorkspaceScreen)
        await pilot.press(*"auth-fix")
        await pilot.press("enter")
        await pilot.pause()
        await pilot.pause()
        assert not isinstance(app.screen, NewWorkspaceScreen)
        m = client.methods_called()
        assert m.index("worktree.create") < m.index("agent.launch")
        create = dict(client.calls)["worktree.create"]
        assert create == {"project_id": "p-web", "name": "auth-fix"}
        new_wt = next(w for w in client.worktrees if w.name == "auth-fix")
        assert app.state.layout_value.active_group == new_wt.id
        assert f"wt:{new_wt.id}" in [i.spec.key for i in rows(app)]


async def test_new_workspace_requires_a_name():
    app, client, _ = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await settle(pilot, app)
        await pilot.press("ctrl+n")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, NewWorkspaceScreen)
        assert "worktree.create" not in client.methods_called()
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, NewWorkspaceScreen)


async def test_palette_opens_a_workspace():
    app, client, _ = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await settle(pilot, app)
        await pilot.press("ctrl+k")
        await pilot.pause()
        assert isinstance(app.screen, PaletteScreen)
        await pilot.press(*"zod")
        await pilot.pause()
        assert app.screen.shown[0].key == "wt:wt-zod"
        await pilot.press("enter")
        await pilot.pause()
        await pilot.pause()
        assert app.state.layout_value.active_group == "wt-zod"


async def test_palette_click_picks_the_row_under_the_mouse():
    """The first click also focuses the list; the rows must not move under the mouse."""
    from textual.widgets import OptionList

    from pepo.tui.widgets.palette import collect

    app, _, _ = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await settle(pilot, app)
        items = [i for i in collect(app) if i.kind == "action"]
        for row, item in enumerate(items):
            picked = []
            screen = PaletteScreen(items)
            app.push_screen(screen, picked.append)
            await pilot.pause()
            await pilot.pause()
            area = screen.query_one(OptionList).content_region
            if row >= area.height:  # v2.9: "Settings: <section>" rows go past the list's height
                app.pop_screen()
                break
            await pilot.click(offset=(area.x + 5, area.y + row))
            await pilot.pause()
            assert [p.key for p in picked] == [item.key]


def test_palette_search_ranks_word_starts():
    from pepo.tui.widgets.palette import PaletteItem

    items = [
        PaletteItem(k, k, "action", lambda a: None)
        for k in ["docs-typo", "fix/rounding", "flaky-cart", "zod-v4"]
    ]
    assert [i.key for i in search(items, "fr")][0] == "fix/rounding"
    assert [i.key for i in search(items, "fc")][0] == "flaky-cart"
    assert search(items, "xyz") == []


async def test_offline_banner_and_retry(monkeypatch):
    import pepo.tui.app as appmod

    monkeypatch.setattr(appmod, "RETRY_S", 0.05)
    app, client, _ = make_app()
    client.fail_connect = True
    async with app.run_test(size=(160, 45)) as pilot:
        await pilot.pause(0.1)
        assert app.state.daemon == "offline"
        assert app.query_one("#offline").has_class("-shown")
        client.fail_connect = False
        await asyncio.wait_for(app.loaded.wait(), 5)
        await pilot.pause()
        assert app.state.daemon == "connected"
        assert not app.query_one("#offline").has_class("-shown")


async def test_reconnect_tells_views_to_reload(monkeypatch):
    import pepo.tui.app as appmod
    from pepo.tui.ext import RECONNECTED

    monkeypatch.setattr(appmod, "RETRY_S", 0.05)
    app, client, _ = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        seen: list[str] = []
        app.add_listener([RECONNECTED], lambda topic, data: seen.append(topic))
        app._on_drop()  # the daemon went away and is back
        for _ in patience():
            await pilot.pause(0.02)
            if seen:
                break
        assert seen == [RECONNECTED] and app.state.daemon == "connected"


async def test_narrow_widths_hide_panel_then_sidebar():
    app, client, _ = make_app()
    async with app.run_test(size=(120, 40)) as pilot:
        await settle(pilot, app)
        assert app.query_one("#panel").has_class("-hidden")
        assert not app.query_one("#sidebar").has_class("-hidden")
        await pilot.press("ctrl+l")  # overlay the panel at a narrow width
        await pilot.pause()
        assert not app.query_one("#panel").has_class("-hidden")
        await pilot.resize_terminal(70, 40)
        await pilot.pause()
        assert app.query_one("#sidebar").has_class("-hidden")


async def test_overlapping_sidebar_syncs_do_not_duplicate_rows():
    """Hands-on check: clicking a bot (layout save) while an event redraws the sidebar ran two
    sync() calls at once; clear, clear, extend, extend showed every row twice."""
    app, _client, _attach = make_app()
    async with app.run_test(size=(200, 50)) as pilot:
        await settle(pilot, app)
        sb = app.query_one(Sidebar)
        before = row_text(app)
        sb.collapsed.add(next(iter(app.state.projects)))  # change the row keys: full rebuild
        await asyncio.gather(*(sb.sync(app.state, app.now()) for _ in range(4)))
        await pilot.pause()
        after = row_text(app)
        assert len(after) < len(before)
        keys = [i.spec.key for i in rows(app)]
        assert len(keys) == len(set(keys)), keys


async def test_panel_tab_strip_stays_one_line():
    """The panel's 5 tabs need 51 cells in 36: the strip scrolls whole tabs, keeps the active one
    in view and shows ‹ / › markers that select the next hidden tab."""
    from pepo.tui.widgets.panel import Panel
    from pepo.tui.widgets.tabs import TabStrip

    app, _, _ = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await settle(pilot, app)
        panel = app.query_one(Panel)
        strip = panel.query_one("#panel-tabs", TabStrip)
        # every tab, registered plugin tabs too (v2.3: Connectors, People ...)
        for tab in [tid for tid, _, _ in panel.tabs]:
            panel.select(tab)
            await pilot.pause()
            plain = strip.render().plain
            assert strip.size.height == 1 and "\n" not in plain
            assert any(tid == tab for *_, tid in strip._spans)
        assert strip.render().plain.startswith("‹ ")
        panel.select("home")
        await pilot.pause()
        assert strip.render().plain.rstrip().endswith("›")
        _, marker_x, _, next_hidden = strip._spans[-1]
        assert next_hidden != "home"
        await pilot.click("#panel-tabs", offset=(1 + marker_x, 0))
        await pilot.pause()
        assert panel.active == next_hidden


# ------------------------------------------------------------------ hands-on check 2026-12-11


async def test_quit_leaves_no_reconnect_behind(tmp_path):
    """Ctrl+Q printed `coroutine 'PepoApp._connect' was never awaited`: the connection, left
    open, closed after the app had stopped and its drop handler started a reconnect worker on a
    stopped app. Quitting now closes the connection; a late drop schedules nothing."""
    import gc
    import warnings

    from pepo.client import AsyncClient
    from pepo.daemon.testing import running_daemon

    started: list[Any] = []
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        async with running_daemon(tmp_path, modules=["store"]) as (_daemon, sock):
            client = AsyncClient(socket_path=sock)
            app = PepoApp(client=client, start_daemon=False, attach=FakeAttachFactory())
            async with app.run_test(size=(160, 45)) as pilot:
                await settle(pilot, app)
                await pilot.press("ctrl+q")
                await pilot.pause()
            # the app closed its connection: closing it is not a drop
            assert client._on_close is None
            app.run_worker = lambda work, *a, **kw: started.append(work)  # type: ignore[method-assign]
            # the daemon goes away after the app; a drop reported this late does nothing either
        await asyncio.sleep(0.1)
        app._on_drop()
        gc.collect()
    assert started == [] and not app.connected
    never = [w for w in caught if "never awaited" in str(w.message)]
    assert never == []


async def test_event_refresh_gives_the_focus_back_to_the_shown_tab():
    """Hands-on check: the focus left a Claude terminal by itself during agent events. When an
    event-driven refresh drops the focused view, Textual moves the focus to the previous widget
    (the sidebar list); the app gives it back to the tab that is shown."""
    from pepo.tui.widgets.terminal import TerminalWidget

    app, client, _ = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await settle(pilot, app)
        area = app.query_one(TabArea)
        area.focus_active()
        await pilot.pause()
        assert isinstance(app.focused, TerminalWidget)
        assert area.active_view().terminal_id == "t-round"
        t = next(x for x in client.terminals if x.id == "t-round")
        gone = dump(t.model_copy(update={"status": "exited"}))
        await client.emit("terminal.changed", {"terminal": gone})
        for _ in range(10):
            await pilot.pause(0.03)
        assert isinstance(app.focused, TerminalWidget), app.focused
        assert area.in_active_view(app.focused)
        assert area.active_view().terminal_id != "t-round"  # the zsh tab is shown now


async def test_focus_the_user_moved_stays_where_it_is():
    """The guard never takes back focus the user moved: Ctrl+] s puts it on the sidebar, and an
    event right after leaves it there."""
    app, client, _ = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await settle(pilot, app)
        app.query_one(TabArea).focus_active()
        await pilot.pause()
        await pilot.press("ctrl+right_square_bracket", "s")
        await pilot.pause()
        sb = app.query_one(Sidebar)
        assert app.focused is sb.list
        a = next(x for x in client.agents if x.id == "a-round")
        await client.emit("agent.status", {"agent": dump(a.model_copy(update={"last_text": "x"}))})
        for _ in range(10):
            await pilot.pause(0.03)
        assert app.focused is sb.list


async def test_a_hidden_tab_cannot_take_the_focus():
    """A view in a hidden tab that focuses itself (a chat view focuses its permission card when a
    request comes in) took the keys away from the shown tab: Textual lets a widget under a
    `display: none` parent take focus. The app puts the focus back."""
    from textual.containers import Vertical
    from textual.widgets import Input

    from pepo.tui import ext
    from pepo.tui.widgets.terminal import TerminalWidget

    class Probe(Vertical):
        def compose(self):
            yield Input(id="probe-input")

    app, _client, _ = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await settle(pilot, app)
        old = ext.REGISTRY.views.get("diff")
        ext.register_view("diff", lambda ctx: Probe())
        try:
            await app.open_view(ext.OpenView("diff", "d1", title="diff", group="wt-round"))
            await pilot.pause()
            await app.select_tab("1")  # back to the claude terminal; the probe tab is hidden
            await pilot.pause()
            assert isinstance(app.focused, TerminalWidget)
            app.query_one("#probe-input", Input).focus()
            for _ in range(5):
                await pilot.pause(0.03)
            assert isinstance(app.focused, TerminalWidget), app.focused
        finally:
            if old is None:
                ext.REGISTRY.views.pop("diff", None)
            else:
                ext.REGISTRY.views["diff"] = old


async def test_empty_workspace_says_no_terminal_once():
    """'No terminal open in this workspace.' showed twice: on the tab strip line and in the
    center. Only the center says it, with its hint line."""
    from textual.widgets import Static

    app, _client, _ = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await settle(pilot, app)
        await app.open_worktree("wt-infra")  # no terminals
        await pilot.pause()
        area = app.query_one(TabArea)
        assert area.switcher.current == "tabs-empty"
        assert area.strip.render().plain.strip() == ""
        center = str(app.query_one("#tabs-empty", Static).render())
        assert center.count("No terminal open in this workspace.") == 1


async def test_events_after_quit_draw_nothing():
    """Hands-on check: Ctrl+Q printed NoMatches '#tab-strip' (TabArea.show_group) because daemon
    events kept arriving while the app tore its widgets down. Events after quit are ignored."""
    app, _client, _ = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await settle(pilot, app)
        app.exit()
    await app._on_event("layout.changed", 99, {"layout": {"key": "main", "value": {}, "rev": 99}})


async def test_hints_follow_the_terminal_again_after_a_dialog_closes():
    """With a terminal focused every plain key goes to it, so the footer shows the prefix keys.
    Closing a dialog gives the focus back without a focus event; the footer must not stay on
    the app's own hints ("? help" would type a ? into the agent)."""
    from pepo.tui.i18n import t
    from pepo.tui.widgets.terminal import TerminalWidget

    app, _, _ = make_app()
    async with app.run_test(size=(160, 45)) as pilot:
        await settle(pilot, app)
        bar = app.query_one(StatusBar)
        app.query_one(TabArea).focus_active()
        await pilot.pause()
        assert isinstance(app.focused, TerminalWidget)
        at_terminal = list(bar.hints)
        assert t("keys.prefix") in [word for _, word in at_terminal]
        app.action_new_workspace()
        await pilot.pause()
        assert isinstance(app.screen, NewWorkspaceScreen)
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.focused, TerminalWidget)
        assert bar.hints == at_terminal
