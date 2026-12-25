import asyncio
import contextlib
from types import SimpleNamespace as NS

import pytest
from textual.app import App
from textual.widgets import TextArea
from textual.worker import WorkerCancelled

from pepo.contracts.rpc import RpcError
from pepo.contracts.testing import FakeDaemon
from pepo.git.runner import git
from pepo.tui.screens.source import SourceScreen, _range
from pepo.tui.theme import PEPO_DARK
from pepo.workspace import assist, source
from tests.waiting import patience


@pytest.fixture
async def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    path = tmp_path / "work"
    path.mkdir()

    async def run(*args):
        return (await git(*args, cwd=path)).stdout

    await run("init", "-b", "main")
    await run("config", "user.name", "Pepo")
    await run("config", "user.email", "pepo@example.test")
    (path / "x").write_text("".join(f"line {i}\n" for i in range(30)))
    await run("add", "x")
    await run("commit", "-m", "initial")
    daemon = FakeDaemon.open(tmp_path / "daemon")
    conn = daemon.store.conn
    conn.execute(
        "INSERT INTO projects(id,name,path,created_at) VALUES ('p','project',?,1)", (str(path),)
    )
    conn.execute(
        "INSERT INTO worktrees(id,project_id,name,path,branch,created_at) VALUES ('w','p','main',?,'main',1)",
        (str(path),),
    )
    conn.execute(
        "INSERT INTO agent_sessions(id,agent,mode,worktree_id,created_at) VALUES ('one','fake','chat','w',1)"
    )
    cc = NS(daemon=daemon)
    wt = NS(path=str(path), id="w", base="main")

    async def call(action, **data):
        return await source.execute(cc, wt, action, data)

    yield path, run, call
    conn.close()


async def test_hunks_and_notes(repo, monkeypatch):
    path, run, call = repo
    f = path / "x"
    f.write_text("new\n" + f.read_text().replace("line 29", "last"))
    row = (await call("status"))["files"][0]
    diff = await call("diff", **row)
    data = dict(row, fingerprint=diff["fingerprint"])
    n = await call("note_add", **data, body="Fix", side="new", start_line=1, end_line=2)
    await call("note_edit", **n, body="Updated")
    assert (await call("notes"))["notes"][0]["excerpt"] == "new\nline 0"
    messages = []

    async def send(cc, wt, agent, text):
        messages.append((agent, text))

    monkeypatch.setattr(assist, "send", send)
    with pytest.raises(RpcError):
        await call("send", agent_id="bad", ids=[n["id"]])
    await call("send", agent_id="one", ids=[n["id"]])
    assert "Updated" in messages[0][1] and not (await call("notes"))["notes"]
    n = await call("note_add", **data, body="File note")
    line = await call("note_add", **data, body="Why", side="new", start_line=31, end_line=31)
    await call("stage", **data, hunk=0)
    assert (await run("show", ":x")).startswith("new")
    assert "last" not in await run("show", ":x")
    # the file is still changed, so its note follows it; the diff under it is a new one
    notes = {x["id"]: x for x in (await call("notes"))["notes"]}
    assert not notes[n["id"]]["stale"] and notes[n["id"]]["fingerprint"] != diff["fingerprint"]
    assert not notes[line["id"]]["stale"] and not notes[line["id"]]["moved"]
    # the noted line is edited away: only now is the note stale and held back
    f.write_text(f.read_text().replace("last", "final"))
    assert {x["id"]: x["stale"] for x in (await call("notes"))["notes"]}[line["id"]]
    with pytest.raises(RpcError):
        await call("send", agent_id="one", ids=[line["id"]])
    f.write_text(f.read_text().replace("final", "last"))
    await call("note_delete", **n)
    await call("note_delete", **line)
    with pytest.raises(RpcError):
        await call("discard", **data, hunk=0, confirmed=True)
    staged = dict(path="x", scope="staged")
    await call(
        "unstage", **staged, hunk=0, fingerprint=(await call("diff", **staged))["fingerprint"]
    )
    await call("discard", **data, hunk=1, confirmed=True)
    assert "last" not in f.read_text() and f.read_text().startswith("new")


async def test_literal_paths_rename_branch_and_commit(repo, monkeypatch):
    path, run, call = repo
    await run("switch", "-c", "feature")
    await run("mv", "x", "new file")
    row = (await call("status"))["files"][0]
    assert row["old_path"] == "x"
    await call("unstage", **row)
    (path / "*").write_text("literal")
    star = dict(path="*", scope="unstaged")
    assert "literal" in (await call("diff", **star))["patch"]
    with pytest.raises(RpcError):
        await call("discard", **star)
    await call("discard", **star, confirmed=True)
    assert (path / "new file").exists()
    paths = [f["path"] for f in (await call("status"))["files"]]
    await call("stage", all=True, paths=paths)
    monkeypatch.setattr(source, "read_settings", lambda p: NS(commit_prompt="Korean"))

    async def generate(cc, wt, prompt, operation="commit"):
        assert "Korean" in prompt and "new file" in prompt
        return "draft"

    monkeypatch.setattr(assist, "generate", generate)
    draft = await call("generate")
    assert draft["message"] == "draft"
    (path / "new file").write_text("unstaged")
    await call("commit", message="edited", tree=draft["tree"])
    assert (await run("log", "-1", "--format=%s")).strip() == "edited"
    view = await call("status", base="main")
    branch = view["files"][-1]
    assert (
        branch["scope"] == "branch"
        and "rename" in (await call("diff", **branch, base="main"))["patch"]
    )
    await call("discard", all=True, paths=["new file"], confirmed=True)
    assert not (await call("status"))["files"]


async def test_remote_and_conflict(repo):
    path, run, call = repo
    remote = path.parent / "bare"
    await run("init", "--bare", str(remote))
    await run("remote", "add", "origin", str(remote))
    await call("publish")
    await call("fetch")
    assert (await call("status"))["upstream"] == "origin/main"
    await run("switch", "-c", "other")
    (path / "x").write_text("other")
    await run("commit", "-am", "other")
    await run("switch", "main")
    (path / "x").write_text("main")
    await run("commit", "-am", "main")
    assert (await call("status"))["ahead"] == 1
    await call("push")
    await call("pull")
    assert not (await git("merge", "other", cwd=path, check=False)).ok
    row = (await call("status"))["files"][0]
    assert row["scope"] == "conflict"
    (path / "x").write_text("resolved")
    await call("resolve", **row)
    assert (await call("status"))["files"][0]["scope"] == "staged"


async def test_screen(repo, monkeypatch):
    path, run, call = repo
    (path / "x").write_text("replacement\n")

    cancelled = asyncio.Event()

    class Demo(App):
        def __init__(self):
            super().__init__()
            self.register_theme(PEPO_DARK)
            self.theme = "pepo-dark"
            self.client = self

        async def on_mount(self):
            await self.push_screen(SourceScreen("w"))

        async def call(self, name, params):
            if params["action"] == "cancel":
                cancelled.set()
                return {}
            return await call(params["action"], **params["data"])

    app = Demo()
    async with app.run_test(size=(110, 30)) as pilot:

        async def dialog():
            """A dialog is open and takes keys. Keys sent before that go to the screen below, and
            the command then waits for an answer that never comes."""
            for _ in patience():
                await pilot.pause(0.05)
                if not isinstance(app.screen, SourceScreen) and app.focused is not None:
                    return
            raise AssertionError("no dialog opened")

        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        area = app.screen.query_one(TextArea)
        for _ in patience():
            if "+replacement" in area.text:
                break
            await pilot.pause(0.05)
        assert "+replacement" in area.text
        line = area.text.splitlines().index("+replacement")
        assert _range(area.text, [(line, 0)] * 2)["start_line"] == 1
        await pilot.click("#file")
        await dialog()
        await pilot.press("h", "i", "ctrl+s")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert (await call("notes"))["notes"][0]["body"] == "hi"
        await pilot.press("ctrl+s")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "replacement" in await run("diff", "--cached")
        await pilot.resize_terminal(66, 23)
        await pilot.press("ctrl+j")
        await pilot.pause()
        assert area.text.splitlines()[area.cursor_location[0]].startswith("@@")
        (path / "outside").write_text("other process")
        for _ in patience():
            with contextlib.suppress(WorkerCancelled):  # the screen's own 4 s poll replaced it
                await app.screen._poll().wait()
            await pilot.pause()
            if "outside" in {f["path"] for f in app.screen.files}:
                break
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert {f["path"] for f in app.screen.files} == {"outside", "x"}
        await pilot.press("ctrl+f")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.screen.current["path"] == "outside"
        await pilot.click("#discard")
        await dialog()
        await pilot.press("enter")
        assert (path / "outside").exists()

        await app.workers.wait_for_complete()

        started = asyncio.Event()

        async def fake(cc, wt, prompt, operation="commit"):
            started.set()
            if not cancelled.is_set():
                await cancelled.wait()
                raise ValueError("cancelled")
            return "draft"

        monkeypatch.setattr(assist, "generate", fake)
        await pilot.press("ctrl+g")
        await asyncio.wait_for(started.wait(), 30)
        await pilot.press("escape")
        await asyncio.wait_for(cancelled.wait(), 30)
        await app.workers.wait_for_complete()
        assert (await run("log", "-1", "--format=%s")).strip() == "initial"
        await pilot.press("ctrl+g")
        await dialog()
        assert app.screen.query_one(TextArea).text == "draft"
        await pilot.press("end", "!", "ctrl+s")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert (await run("log", "-1", "--format=%s")).strip() == "draft!"


async def test_changed_index_and_discard_guards(repo):
    path, run, call = repo
    (path / "x").write_text("first")
    await call("stage", path="x", scope="unstaged")
    tree = (await run("write-tree")).strip()
    (path / "x").write_text("second")
    row = dict(path="x", scope="unstaged")
    diff = await call("diff", **row)
    (path / "x").write_text("third")
    with pytest.raises(RpcError):
        await call("discard", **row, confirmed=True, fingerprint=diff["fingerprint"])
    await call("stage", **row)
    with pytest.raises(RpcError, match="Staged content"):
        await call("commit", tree=tree, message="old draft")
    await call("unstage", all=True, paths=["x"])
    (path / "extra").write_text("new")
    with pytest.raises(RpcError):
        await call("discard", all=True, paths=["x"], confirmed=True)
    assert (path / "x").read_text() == "third"
    assert (path / "extra").exists()


async def test_unborn_binary_large_and_detached(repo):
    path, run, call = repo
    await run("switch", "--orphan", "new")
    name = "한 글[*].bin"
    (path / name).write_bytes(b"\x00\xff")
    (path / "big").write_text("more\n" * 40000)
    files = (await call("status"))["files"]
    assert {f["path"] for f in files} == {"big", name}
    assert "Binary files" in (await call("diff", path=name, scope="unstaged"))["patch"]
    large = await call("diff", path="big", scope="unstaged")
    assert large["truncated"] and source.LIMIT // 2 <= len(large["patch"]) <= source.LIMIT
    assert large["pages"] == 2 and large["patch"].endswith("\n")
    rest = await call("diff", path="big", scope="unstaged", page=1)
    assert rest["page"] == 1 and rest["hunk_base"] == 1 and rest["patch"].startswith("+more")
    assert (large["patch"] + rest["patch"]).count("+more\n") == 40000
    selection = dict(all=True, paths=[f["path"] for f in files])
    await call("stage", **selection)
    assert all(f["scope"] == "staged" for f in (await call("status"))["files"])
    await call("unstage", **selection)
    assert (await call("status"))["files"] == files
    await run("switch", "--detach", "main")
    assert (await call("status"))["branch"] == "(detached)"


async def test_large_patch_still_fingerprints_the_unseen_tail(repo):
    path, run, call = repo
    file = path / "large.txt"
    file.write_bytes(b"z" * (source.CAPTURE_BYTES + 1))
    args = dict(path=file.name, scope="unstaged")
    before = await call("diff", **args)
    with file.open("ab") as stream:
        stream.write(b"extra")
    after = await call("diff", **args)
    assert after["truncated"] and len(after["patch"]) == source.LIMIT
    assert before["fingerprint"] != after["fingerprint"]
    with pytest.raises(RpcError):
        await call("discard", **args, confirmed=True, fingerprint=before["fingerprint"])
    assert file.exists()
