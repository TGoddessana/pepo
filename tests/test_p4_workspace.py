import asyncio
from pathlib import Path

import pytest

from pepo.contracts import rpc
from pepo.contracts.testing import FakeDaemon, apply_migrations, connect, migration_files
from pepo.settings import update_settings
from pepo.tui.plugins.workspace import show
from pepo.tui.screens.board import BoardScreen
from pepo.tui.widgets.panel import Panel
from tests.git.helpers import isolate_git, make_repo, run
from tests.tui.test_snapshots import _utc as _utc
from tests.tui.test_snapshots import make, ready


@pytest.fixture
async def trees(tmp_path, monkeypatch):
    isolate_git(tmp_path, monkeypatch)
    d = FakeDaemon.open(tmp_path)
    await d.setup_modules("workspace")
    repo = make_repo(tmp_path / "sample", files={"a": "hello\n", ".gitignore": ".env\n"})
    project = await d.invoke("project.add", {"path": str(repo)})
    for name in ("first", "second"):
        await d.invoke("worktree.create", dict(project_id=project.id, name=name, run_setup=False))
    yield d, (await d.invoke("worktree.list")).worktrees
    await d.service("workspace").shutdown()
    d.store.conn.close()


async def test_cleanup_confirmation_race_and_partial(trees):
    d, (main, a, b) = trees
    update_settings(d.paths, {"cleanup_merged": True})
    rows = (await d.invoke("workspace.board", dict(action="scan")))["rows"]
    assert not any(r["suggested"] for r in rows)  # no commits of their own: not "merged"
    for wt in (a, b):  # work that landed in the base as a squash
        Path(wt.path, wt.name).write_text("done\n")
        run(Path(wt.path), "add", "-A")
        run(Path(wt.path), "commit", "-m", "work")
        run(Path(main.path), "merge", "--squash", wt.branch)
        run(Path(main.path), "commit", "-m", "squash " + wt.name)
    rows = (await d.invoke("workspace.board", dict(action="scan")))["rows"]
    assert {r["id"] for r in rows if r["suggested"]} == {a.id, b.id}
    assert "protected" in next(r for r in rows if r["id"] == main.id)["reasons"]
    params = dict(action="remove", confirmed={r["id"]: r["token"] for r in rows if "token" in r})
    with pytest.raises(rpc.RpcError):
        await d.invoke("workspace.board", params)
    (Path(a.path) / ".env").write_text("private")
    result = await d.invoke("workspace.board", params, client="tui")
    assert {r["id"]: r["ok"] for r in result["results"]} == {a.id: False, b.id: True}
    assert Path(a.path, ".env").exists() and not Path(b.path).exists()
    assert not run(Path(main.path), "branch", "--list", b.branch)
    assert not d.service("workspace").get_worktree(b.id)
    assert d.events_of("layout.changed")


async def test_cleanup_unpushed_dirty_and_pinned(trees):
    d, (_, a, b) = trees
    await d.invoke("workspace.board", dict(action="pin", worktree_id=a.id))
    Path(a.path, "b").touch()
    run(Path(b.path), "commit", "--allow-empty", "-m", "work")
    rows = (await d.invoke("workspace.board", dict(action="scan")))["rows"]
    reasons = {r["id"]: r["reasons"] for r in rows}
    assert {"dirty", "pinned"} <= set(reasons[a.id])
    assert "unpushed" in reasons[b.id]
    assert not any(r.get("token") for r in rows)


async def test_generation_and_independent_checkout(trees, tmp_path):
    d, (_, a, b) = trees
    program = tmp_path / "agent"
    program.write_text("""#!/bin/sh
test "$6" = tiny || exit 2
grep -q '^+staged' || exit 3
echo 'Write staged'
""")
    program.chmod(0o700)
    update_settings(
        d.paths,
        dict(
            source_agent="claude", agent_cmd_overrides={"claude": str(program)}, source_model="tiny"
        ),
    )
    Path(a.path, "a").write_text("staged\n")

    async def call(wt, action, **data):
        return await d.invoke(
            "workspace.source", dict(action=action, worktree_id=wt.id, data=data), client="tui"
        )

    await call(a, "stage", path="a", scope="unstaged")
    assert d.events_of("workspace.updated")[-1]["worktree_id"] == a.id
    gen, other = await asyncio.gather(call(a, "generate"), call(b, "status"))
    assert not other["files"] and gen["message"] == "Write staged"
    await call(a, "commit", message="Edited", tree=gen["tree"])
    assert run(Path(a.path), "log", "-1", "--format=%s") == "Edited"
    Path(a.path, "a").write_text("more")
    await call(a, "stage", path="a", scope="unstaged")
    program.write_text("#!/bin/sh\ntouch ready\nsleep 15\n")
    job = asyncio.create_task(call(a, "generate"))
    async with asyncio.timeout(5):
        while not Path(a.path, "ready").exists():
            await asyncio.sleep(0.02)
    assert not (await call(b, "cancel"))["cancelled"]
    assert (await call(a, "cancel"))["cancelled"]
    with pytest.raises(rpc.RpcError) as error:
        await job
    assert error.value.code == rpc.ErrorCode.GENERATION_CANCELLED
    assert run(Path(a.path), "show", ":a") == "more"


def test_migration_007_preserves_project_and_worktree(tmp_path):
    db = connect(tmp_path / "db")
    for f in migration_files():
        if int(f.name[:3]) <= 7:
            db.executescript(f.read_text())
    db.execute("INSERT OR REPLACE INTO meta VALUES('schema_version','7')")
    db.execute("INSERT INTO projects(id,path,name,created_at) VALUES('p','/p','test',1)")
    db.execute(
        "INSERT INTO worktrees(id,project_id,path,name,branch,created_at) VALUES('w','p','/w','wt','x',1)"
    )
    db.executescript("""
        UPDATE projects SET display_name='작업',worktree_dir='/tmp/test' WHERE id='p';
        INSERT INTO bots(id,name,folder,created_at,updated_at) VALUES('b','Scout','/bot',1,2);
        INSERT INTO chat_sessions(id,cwd,created_at,updated_at) VALUES('c','/w',1,2);
        INSERT INTO bot_chats(id,bot_id,chat_session_id,kind,created_at) VALUES('bc','b','c','home',1);
        INSERT INTO chat_events(chat_id,seq,kind,data,at) VALUES('c',1,'user','{"text":"안녕"}',1);
        INSERT INTO automations(id,name,prompt,bot_id,bot,dtstart,timezone,created_at,updated_at)
          VALUES('schedule','Weekly','Review','b','{"bot_id":"b"}',1,'Asia/Seoul',1,2);
        INSERT INTO layout(key,value,updated_at) VALUES('main','{"selected_worktree":"w"}',1);
    """)
    tables = (
        "projects",
        "bots",
        "chat_sessions",
        "bot_chats",
        "chat_events",
        "automations",
        "layout",
    )

    def snapshot():
        return {name: [dict(row) for row in db.execute(f"SELECT * FROM {name}")] for name in tables}

    before = snapshot()
    assert apply_migrations(db) >= 9
    after = snapshot()
    # 009 adds one optional column to projects; every value that was there is unchanged
    assert after["projects"][0].pop("cleanup_policy") is None
    assert after == before
    assert tuple(
        db.execute("SELECT linked_issue,linked_linear,archived_at FROM worktrees").fetchone()
    ) == (None, None, None)
    assert db.execute("SELECT count(*) FROM cleanup_dismissals").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM cleanup_runs").fetchone()[0] == 0
    assert tuple(db.execute("SELECT name,lane,pinned FROM worktrees").fetchone()) == (
        "wt",
        "in-progress",
        0,
    )
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    db.close()


def demo():
    app = make()
    call = app.client.call
    row = dict(
        id="work",
        project="pepo",
        path="/work",
        name="review",
        branch="feature",
        lane="in-progress",
        pinned=False,
        agents=[dict(agent="Claude", list_status="working")],
        tasks=[dict(title="Tests", status="dispatched")],
        pr=dict(number=32, state="OPEN", checks="pending"),
        suggested=True,
        merged=True,
        reasons=[],
        ignored=False,
        token="abc",
    )

    async def handle(method, params=None):
        if method == "workspace.board":
            if params["action"] == "move":
                row["lane"] = params["lane"]
            return {"rows": [row]}
        if method == "workspace.source":
            if params["action"] == "diff":
                return dict(
                    patch="@@ -10,2 +10,2 @@\n context\n-old\n+replacement\n",
                    fingerprint="abc",
                    truncated=False,
                )
            return dict(
                branch="feature",
                upstream="origin/feature",
                ahead=2,
                behind=0,
                files=[dict(scope="unstaged", status="M", path="app.py", old_path="")],
                default_base="main",
                notes=[],
            )
        if method == "workspace.local":
            if params["action"] == "ports":
                return {
                    "rows": [
                        dict(
                            port=8000,
                            host="localhost",
                            pid=42,
                            process="python",
                            project="pepo",
                            worktree="review",
                            worktree_id=params["worktree_id"],
                        )
                    ]
                }
            return {
                "root": "/work",
                "rows": [dict(path="app.py", depth=0, status="M", kind="file")],
            }
        if method == "workspace.review":
            return dict(
                branch="feature",
                targets=[],
                pr=dict(
                    number=32,
                    title="Update app",
                    state="OPEN",
                    url="https://github.com/example/repo/pull/32",
                    headRefName="feature",
                    baseRefName="main",
                    checks="pending",
                    mergeable="MERGEABLE",
                    isDraft=False,
                    rows=[
                        dict(
                            name="build",
                            workflow="CI",
                            result="queued",
                            url="https://github.com/example/repo/actions/runs/32/job/42",
                        )
                    ],
                ),
            )
        return await call(method, params)

    app.client.call = handle
    return app


async def test_board_and_panel():
    app = demo()
    async with app.run_test(size=(120, 32)) as pilot:
        await ready(pilot)
        panel = app.query_one(Panel)
        panel.select("source-control")
        await pilot.pause()
        assert "feature" in str(panel.query_one("#preview-source-control").render())
        show(app, "board")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, BoardScreen) and screen.chosen()
        await pilot.press("right")
        assert screen.chosen()["lane"] == "in-review"
        await pilot.press("slash", "z")
        assert screen.options.option_count == 0
        await pilot.press("escape", "escape")
        show(app, "cleanup")
        await pilot.pause()
        await pilot.press("space", "x")
        assert app.screen.reviewing
        await pilot.press("escape")
        assert not app.screen.reviewing


@pytest.mark.parametrize("name", ["source-control", "review"])
async def test_a_page_covers_the_whole_window(name):
    """Source Control and the pull request page are pages, not dialogs: at any width nothing
    of the sidebar or the right panel shows beside them (a 98% wide box over a see-through
    backdrop left their last characters at the edges)."""
    from pepo.tui.screens.review import ReviewScreen
    from pepo.tui.screens.source import SourceScreen

    for size in ((150, 34), (78, 20), (101, 27)):
        app = demo()
        async with app.run_test(size=size) as pilot:
            await ready(pilot)
            show(app, name)
            await pilot.pause(0.2)
            assert isinstance(app.screen, SourceScreen | ReviewScreen)
            box = app.screen.query_one(type(app.screen).__name__ + " > Vertical").region
            assert (box.x, box.y, box.width, box.height) == (0, 0, *size)


@pytest.mark.parametrize(
    "name", ["board", "cleanup", "source-control", "ports", "explorer", "review", "checks"]
)
def test_p4_snapshot(snap_compare, name):
    async def open_screen(pilot):
        await ready(pilot)
        show(pilot.app, name)
        await pilot.pause(0.2)

    assert snap_compare(demo(), terminal_size=(78, 20), run_before=open_screen)


async def test_git_preferences_and_external_changes(trees):
    d, (main, a, _) = trees
    update_settings(d.paths, dict(branch_prefix="custom", branch_prefix_custom="team//qa/"))
    new = await d.invoke(
        "worktree.create", dict(project_id=main.project_id, name="sample", run_setup=False)
    )
    assert new["branch"] == "team/qa/sample"

    def call(action, **data):
        return d.invoke(
            "workspace.source", dict(worktree_id=a.id, action=action, data=data), client="tui"
        )

    path = Path(a.path, "a")
    path.write_text("one")
    await call("stage", scope="unstaged", path="a")
    path.write_text("two")
    assert [f["scope"] for f in (await call("status"))["files"]] == ["unstaged", "staged"]
    update_settings(d.paths, dict(source_order="staged-first"))
    assert [f["scope"] for f in (await call("status"))["files"]] == ["staged", "unstaged"]
    selection = dict(all=True, paths=["a"])
    proof = await call("discard_preview", **selection)
    path.write_text("three")
    with pytest.raises(rpc.RpcError):
        await call("discard", **selection, **proof, confirmed=True)
    assert path.read_text() == "three"
    with pytest.raises(rpc.RpcError):
        await d.invoke(
            "workspace.source", dict(worktree_id=a.id, action="status"), caller="terminal:other"
        )


async def test_git_and_cleanup_settings_screen():
    from tests.tui.test_v29_settings_frame import open_page

    app = demo()
    async with app.run_test(size=(90, 30)) as pilot:
        await ready(pilot)
        page = await open_page(app, pilot, "act:settings:git")
        page.query_one("#c-source_order").focus()
        await pilot.press("right")
        await pilot.pause()
        assert app.client.settings.source_order == "staged-first"
        await page.open_section("workspace-cleanup", reading=True)
        await pilot.pause()
        page.query_one("#c-cleanup_merged").focus()
        await pilot.press("left")
        await pilot.pause()
        assert app.client.settings.cleanup_merged


async def test_cleanup_refuses_unknown_github_and_replaced_tree(trees, tmp_path, monkeypatch):
    d, (main, a, b) = trees
    monkeypatch.setenv("PEPO_GH_BIN", str(tmp_path / "missing-gh"))
    run(Path(main.path), "remote", "add", "origin", "https://github.com/pepo-test/example.git")
    rows = (await d.invoke("workspace.board", dict(action="scan")))["rows"]
    assert all(
        "unavailable" in r["reasons"] and "token" not in r for r in rows if r["id"] != main.id
    )
    run(Path(main.path), "remote", "remove", "origin")
    old = Path(a.path)
    old.rename(tmp_path / "saved")
    make_repo(old, files={"important": "keep"})
    run(old, "switch", "-c", a.branch)
    rows = (await d.invoke("workspace.board", dict(action="scan")))["rows"]
    assert "protected" in next(r["reasons"] for r in rows if r["id"] == a.id)
    assert next(r["token"] for r in rows if r["id"] == b.id)
    with pytest.raises(rpc.RpcError):
        await d.invoke("workspace.source", dict(worktree_id=a.id, action="status"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    with pytest.raises(rpc.RpcError) as exc:
        await d.invoke("workspace.source", dict(worktree_id=b.id, action="status"))
    assert exc.value.code == rpc.ErrorCode.UNAVAILABLE


async def test_workspace_theme_switches_and_narrow_navigation():
    from pepo.tui.theme import PEPO_DARK, PEPO_LIGHT

    app = demo()
    async with app.run_test(size=(62, 20)) as pilot:
        await ready(pilot)
        base = app.screen
        for theme in (app.theme, PEPO_LIGHT.name, PEPO_DARK.name):
            app.theme = theme
            for tool in (
                "board",
                "cleanup",
                "source-control",
                "review",
                "checks",
                "explorer",
                "ports",
            ):
                show(app, tool)
                await pilot.pause()
                assert app.screen is not base and app.theme == theme
                await pilot.press("escape")
                await pilot.pause()
                assert app.screen is base
