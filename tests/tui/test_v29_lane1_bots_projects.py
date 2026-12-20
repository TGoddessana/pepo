"""v2.9 lane 1: one settings page per bot and per project (docs/08 section 11 scenes 14 and 15)."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from pepo.bots.core_testing import FakeChatService
from pepo.contracts.models import Bot, BotMember, Project
from pepo.contracts.rpc import ErrorCode, RpcError, dump
from pepo.contracts.testing import FakeDaemon
from pepo.tui.fake_bots import SCOUT
from pepo.tui.screens.forms import Choice
from pepo.tui.screens.new_workspace import NewWorkspaceScreen
from pepo.tui.settings import editor
from pepo.tui.settings.fields import ActionRow, CommitArea, CommitInput
from pepo.tui.settings.screen import SettingsScreen
from pepo.tui.settings.sections.bots import BotContext
from tests.tui.test_people import settle
from tests.tui.test_v29_lane1_sections import state_of, type_in, words
from tests.tui.v29_lane1_support import (  # noqa: F401
    isolated_env,
    make_app,
    make_client,
    open_section,
)

# ---------------------------------------------------------------------------------- bots


def bot_client(**fields: Any):
    """A fake client whose bot.update works like the daemon's: only the given fields change."""
    client = make_client()
    bots: dict[str, Bot] = {}
    for b in client.handlers["bot.list"]({})["bots"]:
        bots[b["id"]] = Bot.model_validate({**b, **fields} if b["id"] == SCOUT else b)

    async def update(p: dict[str, Any]) -> dict[str, Any]:
        bot = bots[p["bot"]]
        new = dump(bot)
        for key, value in p.items():
            if key == "bot":
                continue
            new[key] = {**new[key], **value} if key in ("look_around", "tidy_up") else value
        bots[bot.id] = Bot.model_validate(new)
        await client.emit("bot.changed", {"bot": dump(bots[bot.id])})
        return dump(bots[bot.id])

    async def pause(p: dict[str, Any]) -> dict[str, Any]:
        bots[p["bot"]] = bots[p["bot"]].model_copy(update={"paused": p["paused"]})
        await client.emit("bot.changed", {"bot": dump(bots[p["bot"]])})
        return dump(bots[p["bot"]])

    original_get = client.handlers["bot.get"]

    def get(p: dict[str, Any]) -> dict[str, Any]:
        out = original_get(p)
        out["bot"] = dump(bots[out["bot"]["id"]])
        return out

    client.handlers["bot.list"] = lambda p: {"bots": [dump(b) for b in bots.values()]}
    client.handlers["bot.get"] = get
    client.handlers["bot.update"] = update
    client.handlers["bot.pause"] = pause
    client.handlers["bot.delete"] = lambda p: {"ok": True}
    client.handlers["bot.look-around.run"] = lambda p: {"ok": True}
    client.handlers["bot.tidy-up.run"] = lambda p: {"ok": True}
    client.bots = bots  # type: ignore[attr-defined]
    return client


def sent(client: Any, method: str) -> list[dict[str, Any]]:
    return [p for m, p in client.calls if m == method]


async def test_bot_page_rows_send_bot_update_with_only_what_changed():
    client = bot_client()
    app = make_app(client)
    async with app.run_test(size=(120, 90)) as pilot:
        scr, body = await open_section(app, pilot, f"bot-{SCOUT}")
        assert body.title == "scout"
        # Look around off, how often, weekdays
        body.query_one("#c-look_on", Choice).focus()
        await pilot.press("right")
        await settle(pilot, lambda: client.bots[SCOUT].look_around.on is False)
        assert sent(client, "bot.update") == [{"bot": SCOUT, "look_around": {"on": False}}]
        body.query_one("#c-look_every", Choice).focus()
        await pilot.press("right")
        await settle(pilot, lambda: client.bots[SCOUT].look_around.every == "every-2h")
        body.query_one("#c-look_weekdays", Choice).focus()
        await pilot.press("right")
        await settle(pilot, lambda: client.bots[SCOUT].look_around.weekdays_only is False)
        await type_in(pilot, body.query_one("#i-look_focus", CommitInput), "PRs waiting on me")
        assert client.bots[SCOUT].look_around.focus == "PRs waiting on me"
        # the model, the name, the stale days, Memory upkeep
        await type_in(pilot, body.query_one("#i-model", CommitInput), "opus")
        assert sent(client, "bot.update")[-1] == {"bot": SCOUT, "model": "opus"}
        await type_in(pilot, body.query_one("#i-name", CommitInput), "ranger")
        assert sent(client, "bot.update")[-1] == {"bot": SCOUT, "name": "ranger"}
        body.query_one("#c-stale_days", Choice).focus()
        await pilot.press("right")
        await settle(pilot, lambda: client.bots[SCOUT].stale_days == 7)
        await type_in(pilot, body.query_one("#i-tidy_at", CommitInput), "04:30")
        assert client.bots[SCOUT].tidy_up.at == "04:30"
        await type_in(pilot, body.query_one("#i-tidy_at", CommitInput), "25:99")
        assert "Type a time like 03:00" in words(
            next(r for r in body.query("SettingRow") if r.key == "tidy_at").query_one(".r-error")
        )
        assert client.bots[SCOUT].tidy_up.at == "04:30"
        # the page follows another window's change
        await client.emit(
            "bot.changed", {"bot": dump(client.bots[SCOUT].model_copy(update={"model": "haiku"}))}
        )
        await pilot.pause(0.1)
        assert body.query_one("#i-model", CommitInput).value == "haiku"


async def test_a_refused_bot_change_shows_why_and_puts_the_old_value_back():
    client = bot_client()

    def refuse(p: dict[str, Any]) -> Any:
        raise RpcError(ErrorCode.REFUSED, "only the owner can change a bot's permissions")

    client.handlers["bot.update"] = refuse
    app = make_app(client)
    async with app.run_test(size=(120, 90)) as pilot:
        scr, body = await open_section(app, pilot, f"bot-{SCOUT}")
        perm = body.query_one("#c-permission_mode", Choice)
        assert perm.value == "default"
        perm.focus()
        await pilot.press("right")
        row = next(r for r in body.query("SettingRow") if r.key == "permission_mode")
        await settle(pilot, lambda: "only the owner" in words(row.query_one(".r-error")))
        assert perm.value == "default"


async def test_raising_the_permission_shows_the_access_warning():
    client = bot_client()
    app = make_app(client)
    async with app.run_test(size=(120, 90)) as pilot:
        scr, body = await open_section(app, pilot, f"bot-{SCOUT}")
        assert words(body.query_one("#bp-warning")) == ""
        perm = body.query_one("#c-permission_mode", Choice)
        perm.focus()
        await pilot.press("right", "right")  # Ask -> Accept edits -> Full access
        await settle(pilot, lambda: client.bots[SCOUT].permission_mode == "bypassPermissions")
        assert sent(client, "bot.update")[-1] == {
            "bot": SCOUT,
            "permission_mode": "bypassPermissions",
        }
        await settle(
            pilot, lambda: "Acts without asking first" in words(body.query_one("#bp-warning"))
        )
        text = words(body.query_one("#bp-warning"))
        assert "They'll act as you on this computer." in text
        assert "scout runs with Full access: it never asks before edits or commands." in text
        assert "Add only people you'd trust at your keyboard." in text


async def test_bot_page_buttons_soul_memory_look_pause_people_and_delete(monkeypatch):
    members = [
        BotMember(kind="slack", id="U1", name="Ana"),
        BotMember(kind="slack", id="U2", name="Bo"),
    ]
    client = bot_client(members=members)
    ran: list[list[str]] = []
    monkeypatch.setenv("EDITOR", "ed")
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.setattr(editor, "RUN", lambda argv: ran.append(argv) or 0)
    app = make_app(client)
    monkeypatch.setattr(app, "suspend", lambda: contextlib.nullcontext())
    async with app.run_test(size=(120, 90)) as pilot:
        scr, body = await open_section(app, pilot, f"bot-{SCOUT}")
        home = Path(os.environ["PEPO_HOME"]) / "bots" / "scout"
        body.query_one("#bp-soul", ActionRow).button("soul").action_press()
        body.query_one("#bp-memory", ActionRow).button("memory").action_press()
        await settle(pilot, lambda: len(ran) == 2)
        assert ran == [["ed", str(home / "SOUL.md")], ["ed", str(home / "MEMORY.md")]]
        body.query_one("#bp-look", ActionRow).button("look").action_press()
        body.query_one("#bp-tidy", ActionRow).button("tidy").action_press()
        await settle(pilot, lambda: sent(client, "bot.tidy-up.run"))
        assert sent(client, "bot.look-around.run") == [{"bot": SCOUT}]
        # people: listed, and Keep only me asks twice
        assert "Ana, Bo" in words(body.query_one("#bp-people"))
        only = body.query_one("#bp-only-me", ActionRow)
        only.button("only_me").action_press()
        await settle(pilot, lambda: "Ana, Bo can no longer ask" in state_of(only))
        assert client.bots[SCOUT].members
        only.button("only_me").action_press()
        await settle(pilot, lambda: not client.bots[SCOUT].members)
        assert sent(client, "bot.update")[-1] == {"bot": SCOUT, "members": []}
        await settle(pilot, lambda: "Only you can ask" in words(body.query_one("#bp-people")))
        # pause and resume
        pause = body.query_one("#bp-pause", ActionRow)
        pause.button("pause").action_press()
        await settle(pilot, lambda: client.bots[SCOUT].paused)
        await settle(pilot, lambda: pause.title == "Resume bot")
        # delete: the first press only asks
        gone = body.query_one("#bp-delete", ActionRow)
        gone.button("delete").action_press()
        await settle(pilot, lambda: "Press Delete again" in state_of(gone))
        assert not sent(client, "bot.delete")
        gone.button("delete").action_press()
        await settle(pilot, lambda: sent(client, "bot.delete"))
        assert sent(client, "bot.delete") == [{"bot": SCOUT, "purge": False}]


async def test_a_bots_page_comes_and_goes_with_the_bot():
    client = bot_client()
    app = make_app(client)
    async with app.run_test(size=(120, 60)) as pilot:
        scr, body = await open_section(app, pilot, f"bot-{SCOUT}")
        from tests.tui.v29_lane1_support import list_ids

        assert "bot-bot-herald" in list_ids(scr)
        await client.emit("bot.changed", {"bot": dump(client.bots["bot-herald"]), "removed": True})
        await settle(pilot, lambda: "bot-bot-herald" not in list_ids(scr))


async def test_bots_set_up_page_lists_connectors_and_has_no_new_home_chat_switch():
    client = make_client()
    app = make_app(client)
    async with app.run_test(size=(120, 60)) as pilot:
        scr, body = await open_section(app, pilot, "bots")
        await settle(pilot, lambda: "scout" in words(body.query_one("#bs-list")))
        text = words(body.query_one("#bs-list"))
        assert "Telegram" in text or "GitHub" in text
        assert not [r for r in body.query("SettingRow") if "Home Chat" in r.title]
        body.query_one("#bs-connect", ActionRow).button("connect").action_press()
        from pepo.tui.screens.connect import ConnectScreen

        await settle(pilot, lambda: isinstance(app.screen, ConnectScreen))


# ---------------------------------------------------------------------------------- scene 15


class Bridge:
    """The page's client, answered by a real bot service (what the CLI talks to)."""

    def __init__(self, daemon: FakeDaemon) -> None:
        self.daemon = daemon

    async def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        res = await self.daemon.invoke(method, params or {}, client="tui")
        return dump(res)


async def test_scene_15_look_around_off_and_a_new_model_land_where_the_cli_puts_them(tmp_path):
    d = FakeDaemon.open(tmp_path)
    d.register_service("chat", FakeChatService(d))
    await d.setup_modules("bots")
    page = await d.invoke("bot.create", {"name": "scout"})
    cli = await d.invoke("bot.create", {"name": "twin"})
    ctx = BotContext(SimpleNamespace(client=Bridge(d)), page)
    await ctx.update({"look_on": False})
    await ctx.update({"model": "opus"})
    await ctx.update({"name": "Ranger"})
    # what `pepo bot look set --off`, `pepo bot set --model` and `--name` send
    await d.invoke("bot.update", {"bot": cli.id, "look_around": {"on": False}})
    await d.invoke("bot.update", {"bot": cli.id, "model": "opus"})
    a, b = d.service("bots").get_bot(page.id), d.service("bots").get_bot(cli.id)
    assert a.look_around == b.look_around and a.look_around.on is False
    assert a.model == b.model == "opus" and a.name == "Ranger"
    row = d.store.conn.execute(
        "SELECT model, look_around FROM bots WHERE id=?", (page.id,)
    ).fetchone()
    assert row["model"] == "opus" and '"on":false' in row["look_around"].replace(" ", "")
    import json

    folder = d.paths.bot_home(page.folder)
    assert json.loads((folder / "bot.json").read_text())["name"] == "Ranger"
    assert (
        ctx.bot.name == "Ranger" and ctx.settings.look_on is False and ctx.settings.model == "opus"
    )


# ---------------------------------------------------------------------------------- projects


def hooks_calls(client: Any) -> list[dict[str, Any]]:
    return [p for m, p in client.calls if m == "project.update"]


def project_client():
    client = make_client()
    projects = {p.id: p for p in client.projects}

    async def update(p: dict[str, Any]) -> dict[str, Any]:
        proj = projects[p["project_id"]]
        new = dump(proj)
        for key, value in p.items():
            if key == "project_id":
                continue
            if key in ("display_name", "worktree_dir", "default_base"):
                value = value.strip() or None
            new[key] = value
        projects[proj.id] = Project.model_validate(new)
        client.projects = list(projects.values())
        await client.emit("project.changed", {"project": dump(projects[proj.id])})
        return dump(projects[proj.id])

    client.handlers["project.update"] = update
    client.handlers["project.list"] = lambda p: {"projects": [dump(x) for x in projects.values()]}
    client.projects_by_id = projects  # type: ignore[attr-defined]
    return client


async def test_project_page_saves_scripts_policy_base_and_location(tmp_path):
    client = project_client()
    pid = client.projects[0].id
    app = make_app(client)
    async with app.run_test(size=(120, 90)) as pilot:
        scr, body = await open_section(app, pilot, f"project-{pid}")
        await type_in(pilot, body.query_one("#i-display_name", CommitInput), "Web")
        assert hooks_calls(client)[-1] == {"project_id": pid, "display_name": "Web"}
        # the sidebar shows the display name now
        await settle(pilot, lambda: client.projects_by_id[pid].display_name == "Web")
        # a setup script: Ctrl+S saves; with no pepo.yaml to run beside it, it runs on its own
        area = body.query_one("#i-setup_script", CommitArea)
        area.focus()
        area.text = "pnpm install"
        await pilot.press("ctrl+s")
        await settle(pilot, lambda: client.projects_by_id[pid].hook_settings)
        hs = client.projects_by_id[pid].hook_settings
        assert hs["setup_script"] == "pnpm install" and hs["command_source"] == "local-only"
        assert hs["setup_run_policy"] == "run-by-default"
        # When to run: only that key changes inside the hook settings
        body.query_one("#c-setup_run_policy", Choice).focus()
        await pilot.press("left")
        await settle(
            pilot, lambda: client.projects_by_id[pid].hook_settings["setup_run_policy"] == "ask"
        )
        assert client.projects_by_id[pid].hook_settings["setup_script"] == "pnpm install"
        await type_in(pilot, body.query_one("#i-default_base", CommitInput), "origin/develop")
        assert client.projects_by_id[pid].default_base == "origin/develop"
        await type_in(pilot, body.query_one("#i-worktree_dir", CommitInput), ".trees")
        assert client.projects_by_id[pid].worktree_dir == ".trees"
        await type_in(pilot, body.query_one("#i-worktree_dir", CommitInput), "")
        assert client.projects_by_id[pid].worktree_dir is None


async def test_the_sidebar_and_page_show_the_display_name():
    from pepo.tui.widgets.sidebar import Sidebar, SidebarItem

    client = project_client()
    pid = client.projects[0].id
    client.projects_by_id[pid] = client.projects_by_id[pid].model_copy(
        update={"display_name": "Web"}
    )
    client.projects = list(client.projects_by_id.values())
    app = make_app(client)
    async with app.run_test(size=(140, 40)) as pilot:
        scr, body = await open_section(app, pilot, f"project-{pid}")
        assert body.title == "Web"
        scr.dismiss(None)
        await settle(pilot, lambda: not isinstance(app.screen, SettingsScreen))
        row = next(
            c
            for c in app.query_one(Sidebar).list.children
            if isinstance(c, SidebarItem) and c.spec.key == f"prj:{pid}"
        )
        assert "Web" in row.spec.lines[0][0].plain and "acme" not in row.spec.lines[0][0].plain


async def test_new_workspace_asks_about_setup_only_when_the_project_says_ask(tmp_path):
    client = project_client()
    p = client.projects[0]
    repo = tmp_path / "checkout"
    repo.mkdir()
    (repo / "pepo.yaml").write_text("scripts:\n  setup: |\n    echo hi\n")
    asking = p.model_copy(update={"path": str(repo), "hook_settings": {"setup_run_policy": "ask"}})
    quiet = p.model_copy(update={"id": "p-quiet", "name": "quiet", "path": str(repo)})
    app = make_app(client)
    async with app.run_test(size=(120, 50)) as pilot:
        await app.loaded.wait()
        submitted: list[Any] = []

        async def submit(req):
            submitted.append(req)
            return "wt"

        app.push_screen(NewWorkspaceScreen([asking, quiet], submit, asking.id))
        await pilot.pause(0.2)
        scr = app.screen
        assert scr.query_one("#nw-setup").display
        scr.query_one("#nw-name").value = "x"
        scr.query_one("#nw-setup").value = "skip"
        await scr.action_create()
        assert submitted[0].run_setup is False
        await pilot.pause(0.1)
        app.push_screen(NewWorkspaceScreen([asking, quiet], submit, quiet.id))
        await pilot.pause(0.2)
        assert not app.screen.query_one("#nw-setup").display
        app.screen.query_one("#nw-name").value = "y"
        await app.screen.action_create()
        assert submitted[1].run_setup is None  # the project's policy (run by default) decides


async def test_skip_by_default_creates_without_setup_and_ask_run_by_default_run(tmp_path):
    client = project_client()
    app = make_app(client)
    pid = client.projects[0].id
    async with app.run_test(size=(120, 50)):
        await app.loaded.wait()
        from pepo.tui.screens.new_workspace import NewWorkspace

        def create_params(project_hooks, run_setup):
            client.calls.clear()
            client.projects_by_id[pid] = client.projects_by_id[pid].model_copy(
                update={"hook_settings": project_hooks}
            )
            app.state.projects[pid] = client.projects_by_id[pid]
            return NewWorkspace(pid, "n", None, None, None, None, run_setup)

        for hooks, run, want in (
            ({"setup_run_policy": "skip-by-default"}, None, False),
            ({"setup_run_policy": "run-by-default"}, None, None),
            ({"setup_run_policy": "ask"}, True, True),  # v2.9: sent, the daemon would skip "ask"
            ({"setup_run_policy": "ask"}, False, False),
        ):
            await app.create_workspace(create_params(hooks, run))
            made = [p for m, p in client.calls if m == "worktree.create"][0]
            assert made.get("run_setup") == want, (hooks, run, made)


async def test_scene_14_a_setup_script_saved_on_the_page_runs_in_the_next_new_worktree(
    tmp_path, monkeypatch
):
    from pepo.tui.settings.sections.projects import ProjectContext
    from tests.git.helpers import isolate_git, make_repo

    isolate_git(tmp_path, monkeypatch)
    d = FakeDaemon.open(tmp_path)
    await d.setup_modules("workspace")
    try:
        project = await d.invoke("project.add", {"path": str(make_repo(tmp_path / "web"))})
        ctx = ProjectContext(SimpleNamespace(client=Bridge(d)), project)
        await ctx.update({"setup_script": "echo ran > from-settings.txt"})
        saved = d.service("workspace").get_project(project.id)
        assert saved.hook_settings["setup_script"] == "echo ran > from-settings.txt"
        wt = await d.invoke("worktree.create", {"project_id": project.id, "name": "feature"})
        state = await d.service("workspace").wait_setup(wt["id"])
        assert state["status"] == "ok" and state["file"] == "local settings"
        assert (Path(wt["path"]) / "from-settings.txt").read_text().strip() == "ran"
    finally:
        await d.service("workspace").shutdown()
