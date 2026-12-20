import json
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from textual.app import App

from pepo.contracts.rpc import RpcError
from pepo.contracts.runtime import CallContext
from pepo.tui.screens import local as ui
from pepo.tui.theme import THEMES
from pepo.workspace import local, local_extra


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = tmp_path / "project"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "src").mkdir()
    (root / "src/main.py").touch()
    (root / "ignored").touch()
    (root / ".gitignore").write_text("ignored\n")
    (root / ".hidden").touch()
    (root / "readme").touch()
    subprocess.run(["git", "add", "readme"], cwd=root, check=True)
    return root


def runner(root):
    conn = SimpleNamespace(
        execute=lambda sql: SimpleNamespace(fetchall=lambda: [(root, "w", "main", "project")])
    )
    actions = getattr(runner, "actions", None) or SimpleNamespace(trash=[])
    daemon = SimpleNamespace(store=SimpleNamespace(conn=conn), service=lambda name: actions)
    cc = CallContext(daemon, client="tui")
    wt = SimpleNamespace(id="w", path=str(root))

    async def call(action, **data):
        return await local.execute(cc, wt, action, data)

    return call


async def test_tree(repo):
    call = runner(repo)
    result = await call("tree", expanded=["src"])
    assert [(r["path"], r["status"]) for r in result["rows"]] == [
        ("src", "*"),
        ("src/main.py", "??"),
        ("readme", "A"),
    ]
    result = await call("tree", hidden=True, ignored=True)
    assert {r["path"] for r in result["rows"]} == {
        "src",
        "ignored",
        "readme",
        ".gitignore",
        ".hidden",
    }
    assert (await call("tree", query="MAIN"))["rows"][0]["path"] == "src/main.py"
    assert not (await call("tree", changed=True, ignored=True, query="ignored"))["rows"]
    for i in range(315):
        (repo / f"data{i:03}").touch()
    assert (await call("tree"))["more"]
    assert (await call("tree", offset=300))["rows"][0]["path"] == "data299"


async def test_mutations(repo):
    call = runner(repo)
    await call("mkdir", path="new")
    await call("touch", path="new/b")
    with pytest.raises(RpcError):
        await call("touch", path="new/b")
    entry = (await call("tree", query="new/b"))["rows"][0]
    await call("touch", path="new/c")
    with pytest.raises(RpcError):
        await call("rename", **entry, name="c")
    await call("rename", **entry, name="renamed")
    assert (repo / "new/renamed").exists()
    folder = (await call("tree", query="new"))["rows"][0]
    with pytest.raises(RpcError):
        await call("delete", **folder)
    await call("delete", **folder, confirm=True)
    assert not (repo / "new").exists()
    with pytest.raises(RpcError):
        await local.execute(CallContext(None), None, "touch", {"path": "test"})


async def test_link_and_stale(repo):
    (repo / "link").symlink_to(repo.parent)
    call = runner(repo)
    for path in ("link/oops", "../oops", ".git/oops", "/oops", "./oops"):
        with pytest.raises(RpcError):
            await call("touch", path=path)
    with pytest.raises(RpcError):
        await call("open", path="link")
    row = (await call("tree", query="link"))["rows"][0]
    assert row["kind"] == "link"
    await call("delete", **row, confirm=True)
    row = (await call("tree", query="readme"))["rows"][0]
    (repo / "readme").rename(repo / "old")
    (repo / "readme").touch()
    with pytest.raises(RpcError):
        await call("delete", **row, confirm=True)
    assert (repo / "readme").exists()


def test_mac_parser(monkeypatch):
    answers = iter(
        [b"p4321\0cnode\0\nf4\0d0xab\0n*:8888\0\nf5\0d0xc\0n[::1]:8081\0", b"p4321\0\nn/tmp/test\0"]
    )
    monkeypatch.setattr(local, "_command", lambda *a, **k: next(answers))
    assert list(local._mac_listeners()) == [
        (4321, "node", "/tmp/test", "0xab", "*", 8888),
        (4321, "node", "/tmp/test", "0xc", "::1", 8081),
    ]


def test_linux_parser(tmp_path):
    (tmp_path / "net").mkdir()
    (tmp_path / "net/tcp").write_text(
        f"head\n0: 0100007F:1F90 remote 0A 0 0 0 {os.getuid()} 0 56\n"
    )
    folder = tmp_path / "9900"
    (folder / "fd").mkdir(parents=True)
    (folder / "fd/4").symlink_to("socket:[56]")
    (folder / "comm").write_text("node\n")
    (folder / "stat").write_text("9900 (A B) " + "0 " * 19 + "111")
    (folder / "cwd").symlink_to(tmp_path)
    assert list(local._linux_listeners(tmp_path)) == [
        (9900, "node", str(tmp_path), "111/socket:[56]", "127.0.0.1", 8080)
    ]


@pytest.fixture
def listeners(repo, monkeypatch):
    items = [
        (88888, "node", str(repo / "src"), "abcd", "*", 8080),
        (99999, "other", str(repo) + "2", "z", "::", 8443),
    ]
    for attr in ("_linux_listeners", "_mac_listeners"):
        monkeypatch.setattr(local, attr, lambda: items)
    calls = []
    monkeypatch.setattr(local.os, "kill", lambda pid, sig: calls.append((pid, sig)))
    return items, calls


async def test_terminate(repo, listeners, monkeypatch):
    items, calls = listeners
    call = runner(repo)
    first, unknown = (await call("ports"))["rows"]
    assert first["project"] == "project" and first["worktree"] == "main"
    assert unknown["url"] == "https://[::1]:8443"
    with pytest.raises(RpcError):
        await call("terminate", **unknown, confirm=True)
    with pytest.raises(RpcError):
        await call("terminate", **first)
    items.pop(0)
    with pytest.raises(RpcError):
        await call("terminate", **first, confirm=True)
    assert not calls
    items.append((88888, "node", str(repo / "src"), "abcd", "*", 8080))

    def denied(*args):
        raise PermissionError("denied")

    monkeypatch.setattr(local.os, "kill", denied)
    with pytest.raises(RpcError, match="denied"):
        await call("terminate", **first, confirm=True)


class Host(App):
    def __init__(self, repo):
        super().__init__()
        for th in THEMES:
            self.register_theme(th)
        self.theme = THEMES[0].name
        self.client = SimpleNamespace(call=self.request)
        self.run_local = runner(repo)

    async def request(self, method, params):
        assert method == "workspace.local"
        return await self.run_local(params["action"], **params["data"])


async def test_ports_pilot(repo, listeners, monkeypatch):
    urls = []

    async def opener(app, url):
        urls.append(url)

    monkeypatch.setattr(ui, "open_in_browser", opener)
    app = Host(repo)
    async with app.run_test(size=(42, 16)) as pilot:
        await app.push_screen(ui.PortsScreen("w"))
        await pilot.pause()
        assert app.screen.current["pid"] == 88888
        await pilot.press("enter", "c")
        assert urls == [app.clipboard] == ["http://127.0.0.1:8080"]
        await pilot.press("x", "escape")
        assert not listeners[1]
        await pilot.press("x", "y", "e", "s", "enter")
        assert listeners[1] == [(88888, local.signal.SIGTERM)]


async def test_explorer_pilot(repo, monkeypatch):
    paths = []
    monkeypatch.setattr(ui.editor, "open_file", lambda app, path: paths.append(path))
    app = Host(repo)
    async with app.run_test(size=(48, 18)) as pilot:
        tree = ui.ExplorerScreen("w")
        await app.push_screen(tree)
        await pilot.pause()
        assert tree.options.size.height > 1
        await pilot.press("right", "down", "c")
        assert app.clipboard == "src/main.py"
        await pilot.press("enter", "a")
        assert paths == [Path(app.clipboard)] == [repo / "src/main.py"]
        await pilot.press("slash", "r", "e", "a", "d", "enter")
        assert tree.current["path"] == "readme"
        await pilot.press("escape", "h", "i", "r")
        assert len(tree.rows) == 6
        await pilot.press("escape")
        await app.push_screen(ui.ExplorerScreen("two"))
        await pilot.pause()
        assert len(app.screen.rows) == 2
        await pilot.press("escape")
        await app.push_screen(ui.ExplorerScreen("w"))
        await pilot.pause()
        assert len(app.screen.rows) == 6
        await pilot.press("end", "n", "z", "enter")
        assert (repo / "z").exists()
        await pilot.press("x", "escape")
        assert (repo / "z").exists()
        await pilot.press("x", "y", "e", "s", "enter")
        assert not (repo / "z").exists()


@pytest.mark.skipif(local.sys.platform != "darwin", reason="Darwin lsof")
def test_isolated_listener(tmp_path, monkeypatch):
    """Use only this test process in its temp dir, never enumerate the user's sockets."""
    import socket

    monkeypatch.chdir(tmp_path)
    command = local._command

    def scoped(*argv, **kwargs):
        if "-iTCP" in argv:
            argv = (argv[0], "-p", str(os.getpid()), *argv[1:])
        else:
            assert argv[argv.index("-p") + 1] == str(os.getpid())
        return command(*argv, **kwargs)

    monkeypatch.setattr(local, "_command", scoped)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        rows = local._ports([(tmp_path, "w", "main", "p")], "w", "ports", {})["rows"]
        tested = next(r for r in rows if r["port"] == sock.getsockname()[1])
        assert tested["identity"] and tested["worktree_id"] == "w"


async def test_subfolder_pilot(repo):
    app = Host(repo)
    async with app.run_test(size=(46, 14)) as pilot:
        await app.push_screen(ui.ExplorerScreen("w"))
        await pilot.press("n", "x", "enter")
        assert (repo / "src/x").exists()
        await pilot.press("m", "y", "enter")
        assert (repo / "src/y").exists()
        await pilot.press("left", "d", "a", "enter")
        assert (repo / "src/a").is_dir()


# ---------------------------------------------------------------- P4 gaps (docs/09)


def test_port_owner_from_the_command_line(repo, tmp_path, monkeypatch):
    """A server started from elsewhere with a workspace path in its arguments still belongs
    to that workspace; the working directory wins when it matches."""
    nested = repo / "packages" / "web"
    nested.mkdir(parents=True)
    roots = sorted(
        [(repo, "w", "main", "project"), (nested, "n", "web", "project")],
        key=lambda r: len(r[0].parts),
        reverse=True,
    )
    find = local_extra.attribute_command
    assert find(f"node {repo}/server.js --port 3000", roots)[0] == "w"
    assert find(f"node {nested}/server.js", roots)[0] == "n"  # the deepest workspace
    assert find(f"vite --root={repo}", roots)[0] == "w"
    assert find(f"python -m http.server --directory '{repo}'", roots)[0] == "w"
    assert find(f"node {repo}-other/server.js", roots) is None  # a longer name is not a match
    assert find(f"node /srv{repo}/x.js", roots) is None  # nor a path that only ends like it
    assert find("node server.js", roots) is None
    items = [
        (4001, "node", "/somewhere/else", "a", "127.0.0.1", 3000),
        (4002, "python", str(repo), "b", "127.0.0.1", 8000),
        (4003, "ruby", None, "c", "127.0.0.1", 4567),
    ]
    for attr in ("_linux_listeners", "_mac_listeners"):
        monkeypatch.setattr(local, attr, lambda: items)
    asked = []

    def commands(pids):
        asked.append(sorted(pids))
        return {4001: f"node {nested}/dev.js", 4003: "ruby app.rb"}

    monkeypatch.setattr(local_extra, "command_lines", commands)
    rows = {r["pid"]: r for r in local._ports(roots, "w", "ports", {})["rows"]}
    assert asked == [[4001, 4003]]  # only the processes the working directory did not place
    assert (rows[4001]["worktree_id"], rows[4001]["via"]) == ("n", "command")
    assert (rows[4002]["worktree_id"], rows[4002]["via"]) == ("w", "cwd")
    assert (rows[4003]["worktree_id"], rows[4003]["via"]) == ("", "")


def test_command_lines_are_read_per_platform(tmp_path, monkeypatch):
    (tmp_path / "77").mkdir()
    (tmp_path / "77" / "cmdline").write_bytes(b"node\0/work/a b/server.js\0--port\x003000\0")
    (tmp_path / "78").mkdir()
    (tmp_path / "78" / "cmdline").write_bytes(b"")
    monkeypatch.setattr(local_extra.sys, "platform", "linux")
    assert local_extra.command_lines([77, 78, 79], tmp_path) == {
        77: "node /work/a b/server.js --port 3000"
    }
    monkeypatch.setattr(local_extra.sys, "platform", "darwin")
    seen = []

    def ps(argv, **kwargs):
        seen.append(argv)
        return SimpleNamespace(
            stdout=b"   77 node /work/server.js --port 3000\n 4242 /bin/zsh -l\n"
        )

    monkeypatch.setattr(local_extra.subprocess, "run", ps)
    assert local_extra.command_lines([4242, 77]) == {
        77: "node /work/server.js --port 3000",
        4242: "/bin/zsh -l",
    }
    assert seen[0][:5] == ["ps", "-ww", "-o", "pid=,command=", "-p"] and seen[0][5] == "77,4242"
    assert local_extra.command_lines([]) == {}


async def test_search_inside_files(repo):
    call = runner(repo)
    (repo / "src/main.py").write_text("def total(items):\n    return sum(items)  # Total\n")
    (repo / "readme").write_text("Totals are computed in src/main.py\n")
    (repo / ".hidden").write_text("total secret\n")
    (repo / "ignored").write_text("total ignored\n")
    (repo / "bin.dat").write_bytes(b"total\0\xff")
    found = await call("search", query="total")
    assert [(m["path"], m["line"]) for m in found["matches"]] == [
        ("readme", 1),
        ("src/main.py", 1),
        ("src/main.py", 2),
    ]
    assert found["files"] == 2 and not found["truncated"]
    assert (
        found["matches"][2]["text"] == "    return sum(items)  # Total"
        and found["matches"][2]["column"] == 26
    )
    assert [m["line"] for m in (await call("search", query="Total", case=True))["matches"]] == [
        1,
        2,
    ]
    assert [m["path"] for m in (await call("search", query="total", word=True))["matches"]] == [
        "src/main.py",
        "src/main.py",
    ]
    regex = await call("search", query="^def [a-z]+\\(", regex=True)  # POSIX extended
    assert [(m["path"], m["line"]) for m in regex["matches"]] == [("src/main.py", 1)]
    assert (await call("search", query="a.b"))["matches"] == []  # a plain query is literal
    hidden = await call("search", query="total", hidden=True)
    assert ".hidden" in {m["path"] for m in hidden["matches"]}
    ignored = await call("search", query="total", ignored=True)
    assert "ignored" in {m["path"] for m in ignored["matches"]}
    assert (await call("search", query="  "))["matches"] == []
    with pytest.raises(RpcError):
        await call("search", query="a\nb")
    (repo / "many").write_text("needle\n" * (local_extra.MATCH_LIMIT + 20))
    many = await call("search", query="needle")
    assert len(many["matches"]) == local_extra.MATCH_LIMIT and many["truncated"]
    # an agent may read like this too; it is not a mutation
    reader = CallContext(
        SimpleNamespace(service=lambda name: SimpleNamespace(trash=[])), client="cli"
    )
    wt = SimpleNamespace(id="w", path=str(repo))
    assert (await local.execute(reader, wt, "search", {"query": "def total"}))["files"] == 1
    # what changes files is for a person in the app; the CLI says so in the usual words
    for action in ("trash", "restore", "delete", "rename", "terminate"):
        with pytest.raises(RpcError, match="Confirm this action in pepo"):
            await local.execute(reader, wt, action, {"path": "src/main.py", "confirm": True})
    stranger = CallContext(reader.daemon, client="cli", caller="terminal:t1")
    with pytest.raises(RpcError, match="Only the local user"):
        await local.execute(stranger, wt, "trash", {"path": "src/main.py", "confirm": True})


async def test_trash_and_undo(repo, tmp_path, monkeypatch):
    runner.actions = SimpleNamespace(trash=[])
    try:
        call = runner(repo)
        trash = tmp_path / "trash"
        assert os.environ["PEPO_TRASH"] == str(trash)  # tests never touch the real trash
        (repo / "src/main.py").write_text("keep me\n")
        rows = {r["path"]: r for r in (await call("tree", expanded=["src"]))["rows"]}
        with pytest.raises(RpcError):
            await call("trash", **rows["src/main.py"])  # needs the confirmation
        with pytest.raises(RpcError):
            await call("trash", path="src/main.py", identity="stale", confirm=True)
        with pytest.raises(RpcError):
            await call("trash", path=".git", identity="x", confirm=True)
        done = await call("trash", **rows["src/main.py"], confirm=True)
        assert done["path"] == "src/main.py" and not (repo / "src/main.py").exists()
        assert (trash / "main.py").read_text() == "keep me\n"
        # a folder, and a second file of the same name: both kept apart in the trash
        (repo / "src/main.py").write_text("second\n")
        rows = {r["path"]: r for r in (await call("tree", expanded=["src"]))["rows"]}
        await call("trash", **rows["src/main.py"], confirm=True)
        with pytest.raises(RpcError, match="Entry changed"):
            await call("trash", **rows["src"], confirm=True)  # the folder changed since
        rows = {r["path"]: r for r in (await call("tree"))["rows"]}
        await call("trash", **rows["src"], confirm=True)
        assert sorted(p.name for p in trash.iterdir()) == ["main 2.py", "main.py", "src"]
        assert [r["path"] for r in (await call("trashed"))["rows"]] == [
            "src",
            "src/main.py",
            "src/main.py",
        ]
        # undo walks back, newest first, and never overwrites what took the place
        assert (await call("restore"))["path"] == "src"
        assert (repo / "src").is_dir()
        (repo / "src/main.py").write_text("newer\n")
        with pytest.raises(RpcError, match="Something else"):
            await call("restore")
        (repo / "src/main.py").unlink()
        assert (await call("restore"))["path"] == "src/main.py"
        assert (repo / "src/main.py").read_text() == "second\n"
        first = (await call("trashed"))["rows"][0]["token"]
        (repo / "src/main.py").unlink()
        await call("restore", token=first)
        assert (repo / "src/main.py").read_text() == "keep me\n"
        with pytest.raises(RpcError, match="Nothing to undo"):
            await call("restore")
        # a link goes to the trash as a link; its target stays
        (repo / "link").symlink_to(repo / "readme")
        rows = {r["path"]: r for r in (await call("tree"))["rows"]}
        await call("trash", **rows["link"], confirm=True)
        assert (repo / "readme").exists() and (trash / "link").is_symlink()
        # another workspace does not see this one's undo list
        other = SimpleNamespace(id="other", path=str(repo))
        cc = CallContext(SimpleNamespace(service=lambda name: runner.actions), client="tui")
        assert (await local.execute(cc, other, "trashed", {}))["rows"] == []
    finally:
        del runner.actions


def test_linux_trash_writes_its_info_file(tmp_path, monkeypatch):
    monkeypatch.delenv("PEPO_TRASH")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(local_extra.sys, "platform", "linux")
    files, info = local_extra.trash_root()
    assert (files, info) == (tmp_path / "data/Trash/files", tmp_path / "data/Trash/info")
    root = tmp_path / "ws"
    root.mkdir()
    (root / "note.txt").write_text("x")
    stack = []
    identity = local._identity((root / "note.txt").lstat())
    local_extra.trash(
        root,
        dict(path="note.txt", identity=identity),
        stack,
        "w",
        local._directory,
        local._identity,
    )
    note = (info / "note.txt.trashinfo").read_text()
    assert (
        note.startswith("[Trash Info]\nPath=" + str(root / "note.txt")) and "DeletionDate=" in note
    )
    local_extra.restore(root, {}, stack, "w")
    assert (root / "note.txt").exists() and not (info / "note.txt.trashinfo").exists()
    monkeypatch.setattr(local_extra.sys, "platform", "darwin")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert local_extra.trash_root() == (tmp_path / ".Trash", None)


async def test_explorer_search_and_trash_pilot(repo, monkeypatch):
    opened = []
    monkeypatch.setattr(
        ui.editor, "open_file", lambda app, path, line=None: opened.append((path, line))
    )
    runner.actions = SimpleNamespace(trash=[])
    (repo / "src/main.py").write_text("one\ntwo needle\n")
    (repo / "readme").write_text("Needle here\n")
    app = Host(repo)
    try:
        async with app.run_test(size=(70, 20)) as pilot:
            tree = ui.ExplorerScreen("w")
            await app.push_screen(tree)
            await pilot.pause()
            await pilot.press("s", "n", "e", "e", "d", "l", "e", "enter")
            await pilot.pause()
            assert [(r["path"], r["line"]) for r in tree.rows] == [
                ("readme", 1),
                ("src/main.py", 2),
            ]
            assert "2 line(s) in 2 file(s)" in str(tree.info.render())
            assert "Search in files   needle" in str(tree.heading.render())
            await pilot.press("down", "enter")
            assert opened == [(repo / "src/main.py", 2)]
            await pilot.press("C")  # match case: only the lower-case one is left
            await pilot.pause()
            assert [r["path"] for r in tree.rows] == ["src/main.py"]
            await pilot.press("escape")
            await pilot.pause()
            assert app.screen is tree and tree.search is None and tree.rows[0]["kind"] == "dir"
            # x: to the trash, u: back again, X: for good
            await pilot.press("end", "x", "y", "e", "s", "enter")
            await pilot.pause()
            assert not (repo / "readme").exists() and "u brings it back" in str(tree.info.render())
            await pilot.press("u")
            await pilot.pause()
            assert (repo / "readme").read_text() == "Needle here\n"
            assert tree.current["path"] == "readme"
            await pilot.press("X", "y", "e", "s", "enter")
            await pilot.pause()
            assert not (repo / "readme").exists()
            await pilot.press("u")
            await pilot.pause()
            assert "Nothing to undo" in str(tree.info.render())
    finally:
        del runner.actions


async def test_ports_row_says_when_the_command_named_it(repo, listeners):
    items, _ = listeners
    items[:] = [(4001, "node", str(repo), "a", "127.0.0.1", 3000)]
    app = Host(repo)
    async with app.run_test(size=(80, 16)) as pilot:
        screen = ui.PortsScreen("w")
        await app.push_screen(screen)
        await pilot.pause()
        assert "(by command)" not in str(screen.options.get_option_at_index(0).prompt)
        screen.rows[0]["via"] = "command"
        assert "(by command)" in screen.label(screen.rows[0]).plain


async def test_the_undo_list_survives_a_daemon_restart(repo, tmp_path):
    """v2.14: the list is a file under PEPO_HOME, so a new daemon still knows what was deleted."""
    from pepo.workspace.local_extra import UNDO_LIMIT, UndoStack

    saved = tmp_path / "pepo-home" / "trash-undo.json"
    runner.actions = SimpleNamespace(trash=UndoStack(saved))
    try:
        call = runner(repo)
        (repo / "src/main.py").write_text("keep me\n")
        (repo / "notes.txt").write_text("notes\n")
        rows = {r["path"]: r for r in (await call("tree", expanded=["src"]))["rows"]}
        await call("trash", **rows["src/main.py"], confirm=True)
        await call("trash", **rows["notes.txt"], confirm=True)
        assert stat.S_IMODE(saved.stat().st_mode) == 0o600
        # the daemon restarts: a new list is read from the file
        runner.actions = SimpleNamespace(trash=UndoStack(saved))
        call = runner(repo)
        assert [r["path"] for r in (await call("trashed"))["rows"]] == ["notes.txt", "src/main.py"]
        assert (await call("restore"))["path"] == "notes.txt"
        assert (repo / "notes.txt").read_text() == "notes\n"
        # the trash was emptied by hand meanwhile: that entry is gone from the next daemon's list
        (tmp_path / "trash" / "main.py").unlink()
        again = UndoStack(saved)
        assert list(again) == []
        # an unreadable or foreign file is an empty list, never an error
        saved.write_text("{not json")
        assert list(UndoStack(saved)) == []
        saved.write_text(json.dumps([{"token": "x"}] * (UNDO_LIMIT + 5)))
        assert list(UndoStack(saved)) == []
    finally:
        runner.actions = None
