"""P4 gaps in Source Control and Diff (docs/09): pull modes, paused operations, the local base
branch, images and encodings, hunks of a large patch, notes that follow their lines, masking.
Real git in temp repositories with a local bare remote; nothing leaves the temp folder."""

import struct
from types import SimpleNamespace as NS

import pytest

from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.testing import FakeDaemon
from pepo.git.runner import GitError, git
from pepo.settings import update_settings
from pepo.workspace import encoding, source, sync
from pepo.workspace.masking import mask, mask_data
from pepo.workspace.rpc import WorkspaceActions


@pytest.fixture
async def world(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    remote = tmp_path / "remote.git"
    await git("init", "--bare", "-b", "main", str(remote), cwd=tmp_path)

    async def clone(name):
        path = tmp_path / name
        await git("clone", str(remote), str(path), cwd=tmp_path)
        await git("config", "user.name", "Pepo", cwd=path)
        await git("config", "user.email", "pepo@example.test", cwd=path)
        return path

    seed = await clone("seed")
    (seed / "x").write_text("".join(f"line {i}\n" for i in range(30)))
    await git("add", "x", cwd=seed)
    await git("commit", "-m", "initial", cwd=seed)
    await git("push", "origin", "HEAD:main", cwd=seed)
    path = await clone("work")
    daemon = FakeDaemon.open(tmp_path / "daemon")
    daemon.register_service("workspace_actions", WorkspaceActions())
    conn = daemon.store.conn
    conn.execute(
        "INSERT INTO projects(id,name,path,created_at) VALUES ('p','project',?,1)", (str(path),)
    )
    conn.execute(
        "INSERT INTO worktrees(id,project_id,name,path,branch,created_at)"
        " VALUES ('w','p','main',?,'main',1)",
        (str(path),),
    )
    cc = NS(daemon=daemon, is_person=True)
    wt = NS(path=str(path), id="w", base="origin/main", project_id="p")

    async def call(action, **data):
        return await source.execute(cc, wt, action, data)

    async def run(*args, cwd=path):
        return (await git(*args, cwd=cwd)).stdout

    async def upstream(text, name="x"):
        """Someone else pushes a commit to the remote."""
        await git("fetch", "origin", cwd=seed)
        await git("reset", "--hard", "origin/main", cwd=seed)
        (seed / name).write_text(text)
        await git("add", name, cwd=seed)
        await git("commit", "-m", f"remote {name}", cwd=seed)
        await git("push", "origin", "HEAD:main", cwd=seed)

    yield NS(path=path, seed=seed, call=call, run=run, upstream=upstream, cc=cc, wt=wt, d=daemon)
    conn.close()


async def test_pull_modes_fast_forward_sync_and_force(world):
    w = world
    await w.upstream("remote\n", "other")
    assert "other" in (await w.call("fast_forward"))["message"] or (w.path / "other").exists()
    # diverge: a local commit and a remote one, no pull strategy configured
    (w.path / "mine").write_text("mine\n")
    await w.run("add", "mine")
    await w.run("commit", "-m", "local")
    await w.upstream("remote 2\n", "other")
    with pytest.raises(GitError):
        await w.call("fast_forward")  # never more than a fast-forward
    with pytest.raises(RpcError):
        await w.call("pull", mode="octopus")
    pulled = await w.call("pull")  # git refuses, pepo retries as a merge like orca
    assert not pulled.get("conflict")
    assert (w.path / "other").read_text() == "remote 2\n"
    assert len((await w.run("log", "-1", "--format=%P")).split()) == 2
    await w.call("sync")  # nothing to pull, pushes the merge
    assert (await w.run("rev-parse", "HEAD")) == (await w.run("rev-parse", "origin/main"))
    # rewrite history: a plain push is refused, force needs the confirmation and the lease
    await w.run("commit", "--amend", "-m", "merge, reworded")
    with pytest.raises(GitError):
        await w.call("push")
    with pytest.raises(RpcError):
        await w.call("force_push")
    await w.call("force_push", confirmed=True)
    assert (await w.run("rev-parse", "HEAD")) == (await w.run("rev-parse", "origin/main"))
    # the lease: the remote moved since our last fetch, so force is refused too
    await w.upstream("remote 3\n", "other")
    await w.run("commit", "--amend", "-m", "again")
    with pytest.raises(GitError):
        await w.call("force_push", confirmed=True)
    assert await w.call("pull", mode="rebase")


async def test_conflict_stops_in_a_state_and_continue_or_abort(world):
    w = world
    (w.path / "x").write_text("local\n")
    await w.run("commit", "-am", "local change")
    await w.upstream("remote\n")
    result = await w.call("pull", mode="merge")
    assert result["conflict"] and result["operation"] == "merge"
    view = await w.call("status")
    assert view["operation"] == "merge" and view["conflicts"] == 1 and not view["operation_ready"]
    # pulling or rebasing under a paused operation would move HEAD mid-way
    for action in ("pull", "rebase_base", "sync"):
        with pytest.raises(RpcError, match="merge in progress"):
            await w.call(action)
    with pytest.raises(RpcError, match="Resolve"):
        await w.call("op_continue")
    with pytest.raises(RpcError):
        await w.call("op_abort", operation="merge")  # needs the confirmation
    with pytest.raises(RpcError, match="changed"):
        await w.call("op_abort", operation="rebase", confirmed=True)
    await w.call("op_abort", operation="merge", confirmed=True)
    assert (await w.call("status"))["operation"] == "" and (w.path / "x").read_text() == "local\n"
    # again, this time resolved and continued without an editor
    await w.call("pull", mode="merge")
    (w.path / "x").write_text("both\n")
    row = next(f for f in (await w.call("status"))["files"] if f["scope"] == "conflict")
    await w.call("resolve", **row)
    assert (await w.call("status"))["operation_ready"]
    await w.call("op_continue")
    view = await w.call("status")
    assert view["operation"] == "" and view["ahead"] == 2
    with pytest.raises(RpcError, match="Nothing"):
        await w.call("op_continue")


async def test_rebase_from_base_cherry_pick_and_revert(world):
    w = world
    await w.run("switch", "-c", "topic")
    (w.path / "x").write_text("topic\n")
    await w.run("commit", "-am", "topic change")
    (w.path / "y").write_text("second\n")
    await w.run("add", "y")
    await w.run("commit", "-m", "topic second")
    await w.upstream("remote\n")
    (w.path / "dirty").write_text("untracked is fine\n")
    (w.path / "y").write_text("uncommitted\n")
    with pytest.raises(RpcError, match="Commit or stash"):
        await w.call("rebase_base")
    await w.run("checkout", "y")
    result = await w.call("rebase_base")  # fetches origin/main first, then stops on x
    assert result["conflict"] and result["operation"] == "rebase"
    view = await w.call("status")
    assert (view["operation_step"], view["operation_steps"], view["operation_branch"]) == (
        1,
        2,
        "topic",
    )
    (w.path / "x").write_text("merged\n")
    await w.call("resolve", **next(f for f in view["files"] if f["scope"] == "conflict"))
    await w.call("op_continue")
    assert (await w.call("status"))["operation"] == ""
    assert (await w.run("log", "--format=%s", "-3")).split("\n")[:3] == [
        "topic second",
        "topic change",
        "remote x",
    ]
    # cherry-pick and revert pause the same way and can be aborted from pepo
    await w.run("switch", "-c", "side", "origin/main")
    (w.path / "x").write_text("side\n")
    await w.run("commit", "-am", "side change")
    picked = await git("cherry-pick", "topic~1", cwd=w.path, check=False)
    assert not picked.ok and (await w.call("status"))["operation"] == "cherry-pick"
    await w.call("op_abort", operation="cherry-pick", confirmed=True)
    await w.run("switch", "topic")
    (w.path / "x").write_text("later\n")
    await w.run("commit", "-am", "later")
    reverted = await git("revert", "--no-edit", "HEAD~2", cwd=w.path, check=False)
    assert not reverted.ok and (await w.call("status"))["operation"] == "revert"
    (w.path / "x").write_text("after revert\n")
    row = next(f for f in (await w.call("status"))["files"] if f["scope"] == "conflict")
    await w.call("resolve", **row)
    await w.call("op_continue")
    assert (await w.run("log", "-1", "--format=%s")).startswith("Revert")


async def test_local_base_follows_its_remote_only_by_fast_forward(world, tmp_path):
    w = world
    repo = str(w.path)
    await w.run("switch", "-c", "topic")
    await w.upstream("remote\n", "new")
    before = await w.run("rev-parse", "main")
    # not checked out anywhere: the ref moves, nothing else is touched
    result = await sync.refresh_local_base(repo, "origin/main")
    assert result["status"] == "updated" and result["behind"] == 1 and not result["owner"]
    assert (await w.run("rev-parse", "main")) == (await w.run("rev-parse", "origin/main")) != before
    assert (await sync.refresh_local_base(repo, "origin/main"))["status"] == "nothing_to_do"
    # checked out in another worktree: only that checkout moves it, files included
    other = tmp_path / "other"
    await w.run("worktree", "add", str(other), "main")
    await w.upstream("remote 2\n", "new")
    result = await sync.refresh_local_base(repo, "origin/main")
    assert result["status"] == "updated" and result["owner"]
    assert (other / "new").read_text() == "remote 2\n"
    # local commits the remote lacks: left alone
    (other / "local").write_text("x")
    await git("add", "local", cwd=other)
    await git("commit", "-m", "local only", cwd=other)
    await w.upstream("remote 3\n", "new")
    result = await sync.refresh_local_base(repo, "origin/main")
    assert result["status"] == "skipped_not_fast_forward"
    assert (await git("log", "-1", "--format=%s", cwd=other)).stdout.strip() == "local only"
    assert (await sync.refresh_local_base(repo, "no-such-remote/x"))["status"] == "nothing_to_do"
    # a branch held by a rebase is never moved under it
    await git("reset", "--hard", "HEAD~1", cwd=other)
    (other / "new").write_text("conflicting\n")
    await git("commit", "-am", "conflict", cwd=other)
    stopped = await git("rebase", "origin/main", cwd=other, check=False)
    assert not stopped.ok
    assert (await sync.refresh_local_base(repo, "origin/main"))["status"] == "nothing_to_do"
    # the Sync menu's row is the same call
    assert (await w.call("refresh_base"))["status"] == "nothing_to_do"


async def test_new_workspace_refreshes_the_local_base_when_asked(tmp_path, monkeypatch):
    from tests.git.helpers import isolate_git, make_repo, run

    isolate_git(tmp_path, monkeypatch)
    origin = make_repo(tmp_path / "origin", files={"a": "one\n"})
    clone = tmp_path / "clone"
    run(tmp_path, "clone", str(origin), str(clone))
    run(clone, "switch", "-c", "elsewhere")
    d = FakeDaemon.open(tmp_path)
    await d.setup_modules("workspace")
    try:
        project = await d.invoke("project.add", {"path": str(clone)})
        (origin / "a").write_text("two\n")
        run(origin, "commit", "-am", "second")
        params = dict(project_id=project.id, name="one", base="origin/main", run_setup=False)
        made = await d.invoke("worktree.create", params)
        assert "base_refresh" not in made  # off by default, as in orca
        update_settings(d.paths, {"refresh_local_base": True})
        made = await d.invoke("worktree.create", {**params, "name": "two"})
        assert made["base_refresh"]["status"] == "updated"
        assert run(clone, "show", "main:a") == "two"
        # the new workspace starts from the refreshed base
        assert run(clone, "show", f"{made['branch']}:a") == "two"
    finally:
        await d.service("workspace").shutdown()
        d.store.conn.close()


def png(width, height):
    return (
        (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", width, height))
        + b"\x08\x06\x00\x00\x00"
        + b"\x00" * 32
    )


async def test_images_show_their_facts(world):
    w = world
    (w.path / "logo.png").write_bytes(png(64, 48))
    await w.run("add", "logo.png")
    await w.run("commit", "-m", "logo")
    (w.path / "logo.png").write_bytes(png(128, 96) + b"more")
    row = dict(path="logo.png", scope="unstaged")
    diff = await w.call("diff", **row)
    assert diff["binary"]["kind"] == "image" and not diff["hunks"]
    assert (diff["binary"]["old"]["width"], diff["binary"]["old"]["height"]) == (64, 48)
    assert (diff["binary"]["new"]["width"], diff["binary"]["new"]["format"]) == (128, "PNG")
    (w.path / "new.gif").write_bytes(b"GIF89a" + struct.pack("<HH", 10, 20) + b"\x00" * 20)
    added = await w.call("diff", path="new.gif", scope="unstaged")
    assert added["binary"]["old"] is None and added["binary"]["new"]["height"] == 20
    (w.path / "blob.bin").write_bytes(bytes(range(256)) * 4)
    blob = await w.call("diff", path="blob.bin", scope="unstaged")
    assert blob["binary"] == {"kind": "binary", "old": None, "new": {"bytes": 1024}}
    # a file note still attaches to a picture
    note = await w.call("note_add", **row, fingerprint=diff["fingerprint"], body="Too large")
    assert (await w.call("notes"))["notes"][0]["id"] == note["id"]


def test_image_headers():
    jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\0" * 12 + b"\xff\xc0\x00\x11\x08"
    jpeg += struct.pack(">HH", 30, 40) + b"\0" * 12
    assert encoding.image_info(jpeg) == dict(format="JPEG", bytes=len(jpeg), width=40, height=30)
    webp = b"RIFF" + b"\0\0\0\0" + b"WEBPVP8X" + b"\0" * 8 + (99).to_bytes(3, "little")
    webp += (49).to_bytes(3, "little")
    assert (encoding.image_info(webp)["width"], encoding.image_info(webp)["height"]) == (100, 50)
    bmp = b"BM" + b"\0" * 16 + struct.pack("<ii", 7, -9) + b"\0" * 8
    assert (encoding.image_info(bmp)["width"], encoding.image_info(bmp)["height"]) == (7, 9)
    assert encoding.image_info(b"%PDF-1.7 ...")["format"] == "PDF"
    assert encoding.image_info(b"plain text") is None and encoding.image_info(None) is None


async def test_other_encodings_get_a_readable_diff_and_notes(world):
    w = world
    name = "메모.txt"
    (w.path / name).write_bytes("첫 줄\n둘째 줄\n".encode("cp949"))
    (w.path / "wide.txt").write_bytes("alpha\nbeta\n".encode("utf-16"))
    await w.run("add", ".")
    await w.run("commit", "-m", "legacy text")
    (w.path / name).write_bytes("첫 줄\n둘째 줄 고침\n".encode("cp949"))
    (w.path / "wide.txt").write_bytes("alpha\ngamma\n".encode("utf-16"))
    row = dict(path=name, scope="unstaged")
    auto = await w.call("diff", **row)
    assert auto["decoded"] and auto["encoding"] == "cp949" and not auto["hunks"]
    assert "-둘째 줄\n+둘째 줄 고침" in auto["patch"] and "cp949" in auto["encodings"]
    wide = await w.call("diff", path="wide.txt", scope="unstaged")  # git calls this one binary
    assert wide["encoding"] == "utf-16" and "-beta\n+gamma" in wide["patch"]
    # the person's choice wins over the guess, and an unknown name is refused
    forced = await w.call("diff", **row, encoding="latin-1")
    assert forced["encoding"] == "latin-1" and "둘째" not in forced["patch"]
    with pytest.raises(RpcError):
        await w.call("diff", **row, encoding="klingon")
    assert auto["fingerprint"] == forced["fingerprint"]  # one file state, however it is read
    # a line note on the decoded view keeps the decoded text
    note = dict(row, fingerprint=auto["fingerprint"], side="new", start_line=2, end_line=2)
    await w.call("note_add", **note, body="맞춤법", encoding="cp949")
    assert (await w.call("notes"))["notes"][0]["excerpt"] == "둘째 줄 고침"
    # staged and branch scopes read their own blobs
    await w.run("add", name)
    staged = await w.call("diff", path=name, scope="staged")
    assert staged["encoding"] == "cp949" and "+둘째 줄 고침" in staged["patch"]
    assert encoding.detect(b"plain") == "utf-8" and encoding.detect(b"\0\1\2\3" * 9) == ""
    assert encoding.detect("日本語のテキスト\n".encode("shift_jis") * 4) in ("cp949", "shift_jis")


async def test_hunks_of_a_paged_and_a_capped_patch(world, monkeypatch):
    w = world
    lines = [f"line {i}\n" for i in range(30000)]
    (w.path / "big").write_text("".join(lines))
    await w.run("add", "big")
    await w.run("commit", "-m", "big")
    lines[5] = "first change\n"
    lines[29990] = "last change\n"
    (w.path / "big").write_text("".join(lines))
    monkeypatch.setattr(source, "LIMIT", 200)  # the screen's page: far smaller than the patch
    row = dict(path="big", scope="unstaged")
    first = await w.call("diff", **row)
    assert first["pages"] > 1 and first["truncated"] and first["hunks"] and not first["capped"]
    last = await w.call("diff", **row, page=first["pages"] - 1)
    assert last["hunk_base"] >= 1 and "last change" in last["patch"]
    with pytest.raises(RpcError):
        await w.call("diff", **row, page=first["pages"])
    # the second hunk only shows on a later page; it can still be staged on its own
    await w.call("stage", **row, hunk=1, fingerprint=first["fingerprint"])
    assert "last change" in await w.run("diff", "--cached")
    assert "first change" not in await w.run("diff", "--cached")
    with pytest.raises(RpcError):
        await w.call("stage", **row, hunk=0, fingerprint=first["fingerprint"])  # diff moved on
    # the daemon keeps only a prefix of this patch: the hunk is cut from git's full output
    monkeypatch.setattr(source, "CAPTURE_BYTES", 100)
    capped = await w.call("diff", **row)
    assert capped["capped"] and capped["truncated"]
    await w.call("discard", **row, hunk=0, fingerprint=capped["fingerprint"], confirmed=True)
    assert "first change" not in (w.path / "big").read_text()
    staged = dict(path="big", scope="staged")
    await w.call(
        "unstage", **staged, hunk=0, fingerprint=(await w.call("diff", **staged))["fingerprint"]
    )
    assert not await w.run("diff", "--cached")
    with pytest.raises(RpcError):
        await w.call(
            "stage", **row, hunk=7, fingerprint=(await w.call("diff", **row))["fingerprint"]
        )


async def test_notes_follow_lines_that_moved(world):
    w = world
    f = w.path / "x"
    text = f.read_text().replace("line 20\n", "changed 20\n")
    f.write_text(text)
    row = (await w.call("status"))["files"][0]
    diff = await w.call("diff", **row)
    data = dict(row, fingerprint=diff["fingerprint"])
    note = await w.call("note_add", **data, body="Check", side="new", start_line=21, end_line=22)
    assert (await w.call("notes"))["notes"][0]["excerpt"] == "changed 20\nline 21"
    # four lines appear above: the note's text is now at 25-26 and the note goes with it
    f.write_text("a\nb\nc\nd\n" + text)
    moved = (await w.call("notes"))["notes"][0]
    assert (moved["stale"], moved["moved"], moved["start_line"], moved["end_line"]) == (
        False,
        True,
        25,
        26,
    )
    assert not (await w.call("notes"))["notes"][0]["moved"]  # the new anchor was saved
    sent = []

    async def send(cc, wt, agent, message):
        sent.append(message)

    from pepo.workspace import assist

    w.d.store.conn.execute(
        "INSERT INTO agent_sessions(id,agent,mode,worktree_id,created_at) VALUES ('one','fake','chat','w',1)"
    )
    orig = assist.send
    assist.send = send
    try:
        await w.call("send", agent_id="one", ids=[note["id"]])
    finally:
        assist.send = orig
    assert "x (unstaged  new 25-26)" in sent[0] and "changed 20" in sent[0]
    # the same text twice: the copy nearest to where the note was wins
    note = await w.call(
        "note_add",
        **dict(row, fingerprint=(await w.call("diff", **row))["fingerprint"]),
        body="Dup",
        side="new",
        start_line=25,
        end_line=25,
    )
    f.write_text(f.read_text() + "changed 20\n")
    assert (await w.call("notes"))["notes"][0]["start_line"] == 25
    # the text itself is edited: nothing to follow, so the note is stale and held back
    f.write_text(f.read_text().replace("changed 20\n", "rewritten\n"))
    stale = (await w.call("notes"))["notes"][0]
    assert stale["stale"] and stale["start_line"] == 25
    with pytest.raises(RpcError):
        await w.call("send", agent_id="one", ids=[note["id"]])
    assert source.relocate("", dict(side="file", excerpt="", start_line=0, end_line=0)) == (0, 0)


def test_secrets_are_masked_everywhere_a_message_leaves():
    samples = {
        "fatal: unable to access 'https://user:hunter2@github.com/o/r.git/'": "hunter2",
        "remote: https://ghp_abcdefghijklmnopqrstuvwxyz0123@github.com/o/r": "ghp_abcdefghij",
        "ssh://deploy:s3cretpw@host/repo failed": "s3cretpw",
        "Authorization: Bearer abcdefghijklmnopqrstuvwxyz": "abcdefghijklmnop",
        "error: ANTHROPIC_API_KEY=sk-ant-api03-AAAABBBBCCCCDDDD is invalid": "AAAABBBB",
        "OPENAI_API_KEY: sk-proj-abcdefghijklmnopqrstuvwxyz": "abcdefghijkl",
        "aws AKIAIOSFODNN7EXAMPLE denied": "AKIAIOSFODNN7EXAMPLE",
        "ran tool --token=topsecretvalue --verbose": "topsecretvalue",
        "password = 'p@ss word'": "p@ss",
        "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijk bad": "eyJzdWIi",
        "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAB3Nza\n-----END OPENSSH PRIVATE KEY-----": "AAAAB3",
        "lin_api_" + "Q7w8E9r0T1" * 4: "Q7w8E9r0T1",
    }
    for text, secret in samples.items():
        assert secret not in mask(text), text
    # what is not a secret stays readable
    kept = "git@github.com:owner/repo.git rejected: 3 tokens: none (fetch first) at src/a.py:12"
    assert mask(kept) == kept
    assert mask("author: Maya, authors=2, keys: 4") == "author: Maya, authors=2, keys: 4"
    nested = mask_data({"stderr": "https://x:pw12345@h/", "list": ["token=abc123def"], "n": 3})
    assert nested == {"stderr": "https://***@h/", "list": ["token=***"], "n": 3}


async def test_git_failures_reach_the_client_masked(world):
    w = world
    actions = w.d.service("workspace_actions")
    w.d.register_service(
        "workspace",
        NS(
            get_worktree=lambda wid: NS(
                id="w", path=str(w.path), archived_at=None, project_id="p", base="origin/main"
            ),
            get_project=lambda pid: NS(path=str(w.path), default_base=None),
        ),
    )
    cc = NS(daemon=w.d, is_owner=True, is_person=True, conn_id="c")
    # git names the ref it could not find: a secret typed there must not come back as it is
    request = NS(
        worktree_id="w", action="rebase_base", data={"base": "origin/token=abc123secretvalue"}
    )
    with pytest.raises(RpcError) as error:
        await actions.call(cc, request, "source", source.execute)
    assert error.value.code == ErrorCode.WORKSPACE_FAILED
    assert "abc123secretvalue" not in error.value.message and "token=***" in error.value.message
    # and git's own stripping of URL credentials is not undone on the way
    await w.run("remote", "set-url", "origin", "https://bob:hunter2secret@127.0.0.1:9/none.git")
    with pytest.raises(RpcError) as error:
        await actions.call(
            cc, NS(worktree_id="w", action="fetch", data={}), "source", source.execute
        )
    assert "hunter2secret" not in error.value.message


# ---------------------------------------------------------------- the screen


def host(world):
    from textual.app import App

    from pepo.tui.ext import RECONNECTED
    from pepo.tui.theme import PEPO_DARK

    class Demo(App):
        def __init__(self):
            super().__init__()
            self.register_theme(PEPO_DARK)
            self.theme = "pepo-dark"
            self.client = self
            self.listeners = []
            self.down = False
            self.calls = []

        def add_listener(self, topics, cb):
            self.listeners.append((topics, cb))
            return lambda: self.listeners.remove((topics, cb))

        def reconnect(self):
            self.down = False
            for topics, cb in list(self.listeners):
                if RECONNECTED in topics:
                    cb(RECONNECTED, {})

        async def call(self, name, params):
            if self.down:
                raise ConnectionError("daemon connection lost")
            self.calls.append(params["action"])
            return await world.call(params["action"], **params["data"])

    return Demo()


async def quiet(pilot, app):
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


async def choose(pilot, app, text):
    """Pick the row of an open option dialog whose label contains `text`."""
    from textual.widgets import OptionList

    await pilot.pause(0.05)
    options = app.screen.query_one(OptionList)
    labels = [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)]
    options.highlighted = next(i for i, label in enumerate(labels) if text in label)
    await pilot.press("enter")
    await pilot.pause(0.05)
    return labels


async def test_source_screen_operations_pages_encodings_and_reconnect(world, monkeypatch):
    from textual.widgets import Static, TextArea

    from pepo.tui.screens.source import SourceScreen

    w = world
    (w.path / "x").write_text("local\n")
    await w.run("commit", "-am", "local change")
    await w.upstream("remote\n")
    (w.path / "logo.png").write_bytes(png(8, 4))
    (w.path / "legacy.txt").write_bytes("가나다\n".encode("cp949"))
    app = host(w)
    async with app.run_test(size=(120, 34)) as pilot:
        screen = SourceScreen("w")
        await app.push_screen(screen)
        await quiet(pilot, app)
        # Sync > Pull stops on the conflict and the screen says what is paused
        await pilot.click("#sync")
        labels = await choose(pilot, app, "Pull")
        assert labels[:6] == ["Fetch", "Pull", "Fast-forward", "Sync", "Push", "Force Push"]
        assert "Rebase from Base (origin/main)" in labels and "Update local origin/main" in labels
        await quiet(pilot, app)
        heading = str(screen.query_one("#branch", Static).render())
        assert "merge in progress · 1 conflict(s)" in heading
        assert "Stopped on conflicts (merge)" in str(screen.query_one("#feedback", Static).render())
        # now the menu leads with the paused operation; aborting asks first
        await pilot.click("#sync")
        labels = await choose(pilot, app, "Abort merge")
        assert labels[:2] == ["Continue merge", "Abort merge"]
        await choose(pilot, app, "Confirm")
        await quiet(pilot, app)
        assert "in progress" not in str(screen.query_one("#branch", Static).render())
        assert (await w.call("status"))["operation"] == ""
        # a picture: its facts instead of "Binary files differ"
        index = next(i for i, f in enumerate(screen.files) if f["path"] == "logo.png")
        screen.query_one("#files").highlighted = index
        await quiet(pilot, app)
        text = screen.query_one(TextArea).text
        assert "Image   logo.png" in text and "PNG    8 x 4" in text and "not present" in text
        # text in another encoding reads, and the person can pick another one
        screen.query_one("#files").highlighted = next(
            i for i, f in enumerate(screen.files) if f["path"] == "legacy.txt"
        )
        await quiet(pilot, app)
        assert "+가나다" in screen.query_one(TextArea).text
        assert "Decoded as cp949" in str(screen.query_one("#feedback", Static).render())
        await pilot.click("#menu")
        await choose(pilot, app, "Encoding")
        names = await choose(pilot, app, "latin-1")
        assert names[0] == "auto" and "utf-16le" in names
        await quiet(pilot, app)
        assert screen.encoding == "latin-1" and "가나다" not in screen.query_one(TextArea).text
        # the daemon goes away and comes back: the same screen, the same file, fresh data
        current = screen.current["path"]
        app.down = True
        await screen._poll().wait()
        await quiet(pilot, app)
        assert app.screen is screen
        (w.path / "new-while-away").write_text("x\n")
        app.reconnect()
        await quiet(pilot, app)
        assert app.screen is screen and screen.current["path"] == current
        assert "new-while-away" in {f["path"] for f in screen.files}


async def test_source_screen_pages_a_large_patch_and_stages_a_late_hunk(world, monkeypatch):
    from textual.widgets import Static, TextArea

    from pepo.tui.screens.source import SourceScreen

    w = world
    lines = [f"line {i}\n" for i in range(400)]
    (w.path / "big").write_text("".join(lines))
    await w.run("add", "big")
    await w.run("commit", "-m", "big")
    lines[3] = "first change\n"
    lines[390] = "last change\n"
    (w.path / "big").write_text("".join(lines))
    monkeypatch.setattr(source, "LIMIT", 200)
    app = host(w)
    async with app.run_test(size=(120, 34)) as pilot:
        screen = SourceScreen("w")
        await app.push_screen(screen)
        await quiet(pilot, app)
        pages = screen.preview["pages"]
        assert pages > 1
        assert f"Page 1 of {pages}" in str(screen.query_one("#feedback", Static).render())
        assert "last change" not in screen.query_one(TextArea).text
        for _ in range(pages - 1):
            await pilot.press("ctrl+d")
            await quiet(pilot, app)
        area = screen.query_one(TextArea)
        assert screen.page == pages - 1 and "+last change" in area.text
        assert f"Page {pages} of {pages}" in str(screen.query_one("#feedback", Static).render())
        await pilot.press("ctrl+d")  # no page after the last
        await quiet(pilot, app)
        assert screen.page == pages - 1
        # the hunk under the cursor on page 2 is the patch's second hunk
        area.focus()
        area.move_cursor((area.text.split("\n").index("+last change"), 0))
        await pilot.press("ctrl+h")
        await choose(pilot, app, "Stage")
        await quiet(pilot, app)
        staged = await w.run("diff", "--cached")
        assert "last change" in staged and "first change" not in staged
        await pilot.press("ctrl+u")
        await quiet(pilot, app)
        assert screen.page == pages - 2
