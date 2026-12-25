"""Add project: the folder browser. Reading folders (pepo.tui.folders) and the window's keys, mouse
and states, on real folders and git repositories under a made-up home."""

from __future__ import annotations

import asyncio
import os
import subprocess
import unicodedata
from pathlib import Path
from typing import Any

import pytest
from textual.app import App

import pepo.tui
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.git import main_checkout
from pepo.tui import folders, glyphs
from pepo.tui.screens.new_project import FolderList, NewProjectScreen
from pepo.tui.theme import THEMES
from tests.tui.glyphcheck import assert_glyph_safe, drawn_lines, glyph_mode
from tests.waiting import patience

WIDE, NARROW = (142, 41), (80, 24)


def git(*args: str, cwd: Path) -> None:
    ident = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", *ident, *args], cwd=cwd, check=True, capture_output=True)


def make_repo(path: Path, branch: str = "main", remote: str = "") -> Path:
    path.mkdir(parents=True)
    git("init", "-q", "-b", branch, cwd=path)
    if remote:
        git("remote", "add", "origin", remote, cwd=path)
    return path


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    h = Path(os.path.realpath(tmp_path)) / "home"
    code = h / "code"
    make_repo(code / "api-server", "develop", "git@github.com:acme/api-server.git")
    (code / "api-server" / "cmd").mkdir()
    make_repo(code / "my-app", remote="https://me:s3cret@github.com/acme/my-app.git")
    (code / "my-app" / "src" / "ui").mkdir(parents=True)
    (code / "my-app" / "README.md").write_text("hi")
    make_repo(code / "my-app-two")
    make_repo(code / "archive" / "old-blog")
    (code / "templates").mkdir()
    (code / ".cache").mkdir()
    (code / "todo.txt").write_text("")
    monkeypatch.setenv("HOME", str(h))
    return h


class Host(App[None]):
    CSS_PATH = str(Path(pepo.tui.__file__).parent / "theme.tcss")

    def __init__(self, paths: list[str], fail: bool = False) -> None:
        super().__init__()
        glyphs.install_ascii_filter(self)
        for th in THEMES:
            self.register_theme(th)
        self.theme = THEMES[0].name
        self.paths, self.fail = paths, fail
        self.sent: list[str] = []
        self.result: Any = "open"

    def on_mount(self) -> None:
        async def submit(path: str) -> str:
            self.sent.append(path)
            if self.fail:
                raise RpcError(ErrorCode.INVALID_PARAMS, f"not a git repository: {path}")
            return "p-1"

        def done(result: str | None) -> None:
            self.result = result

        self.push_screen(NewProjectScreen(submit, self.paths), done)

    @property
    def win(self) -> NewProjectScreen:
        assert isinstance(self.screen, NewProjectScreen)
        return self.screen

    def rows(self) -> list[str]:
        return [f.name for f in self.win.rows.values()]

    def picked(self) -> str | None:
        f = self.win.picked()
        return f.name if f else None

    def error(self) -> str:
        return str(self.win.query_one("#np-error").render())


async def settle(pilot: Any, app: Host) -> None:
    for _ in patience():
        await pilot.pause(0.02)
        if not isinstance(app.screen, NewProjectScreen) or not app.screen.reading:
            break
    await pilot.pause(0.02)


async def type_text(pilot: Any, app: Host, text: str) -> None:
    app.win.field.value = text
    app.win.field.cursor_position = len(text)
    await pilot.pause()
    await settle(pilot, app)


# ---------------------------------------------------------------------------------- folders


async def test_repo_facts_come_from_the_files_and_agree_with_git(home):
    app = home / "code" / "my-app"
    repo = folders.repo_at(str(app))
    assert repo and (repo.root, repo.branch, repo.linked) == (str(app), "main", False)
    assert repo.remote == "github.com/acme/my-app"  # the token in the url is not shown
    api = folders.repo_at(str(home / "code" / "api-server"))
    assert api and (api.branch, api.remote) == ("develop", "github.com/acme/api-server")
    assert folders.repo_at(str(home / "code" / "templates")) is None

    git("commit", "-q", "--allow-empty", "-m", "x", cwd=app)
    wt = home / "wt"
    git("worktree", "add", "-q", "-b", "fix/it", str(wt), cwd=app)
    linked = folders.repo_at(str(wt))
    assert linked and linked.linked and linked.branch == "fix/it"
    assert linked.remote == "github.com/acme/my-app"
    assert linked.root == await main_checkout(wt) == str(app)
    git("checkout", "-q", "--detach", cwd=app)
    head = folders.repo_at(str(app))
    assert head and len(head.branch) == 7


async def test_a_submodule_is_its_own_repository(home):
    app, lib = home / "code" / "my-app", home / "code" / "my-app-two"
    git("commit", "-q", "--allow-empty", "-m", "x", cwd=lib)
    git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "lib", cwd=app)
    repo = folders.repo_at(str(app / "lib"))
    assert repo and not repo.linked and repo.root == await main_checkout(app / "lib")


def test_listing_marks_the_repository_around_a_folder(home):
    code = folders.listing(str(home / "code"))
    assert code.inside_of is None and "my-app" in [f.name for f in code.folders]
    src = folders.listing(str(home / "code" / "my-app" / "src"))
    assert src.inside_of and src.inside_of.path == str(home / "code" / "my-app")
    assert folders.listing(str(home / "nope")).error == "missing"
    # dotfiles kept in ~: a repository at ~ only, not around everything in it
    git("init", "-q", cwd=home)
    assert folders.listing(str(home)).inside_of
    assert folders.listing(str(home / "code")).inside_of is None


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("ap", None),
        ("~", ("{home}", "")),
        ("~/code/my", ("{home}/code", "my")),
        ("~/code/", ("{home}/code", "")),
        ("/", ("/", "")),
        ("/us", ("/", "us")),
        ("src/ui", ("/base/src", "ui")),
        ("../x", ("/", "x")),
        ("..", None),
        ("'/a b/c'", ("/a b", "c")),
        ("/a\\ b/c", ("/a b", "c")),
        ("/a/..", ("/", "")),
    ],
)
def test_typed_paths(home, text, want):
    got = folders.typed(text, "/base")
    assert got == (want and (want[0].format(home=home), want[1]))


def test_names_are_composed_and_printable():
    name = unicodedata.normalize("NFD", "한글") + "\n\udcff"
    assert folders.shown(name) == "한글??"


# ---------------------------------------------------------------------------------- the window


async def test_starts_next_to_the_last_project_and_adds_the_picked_repository(home):
    app = Host([str(home / "gone" / "x"), str(home / "code" / "my-app")])
    async with app.run_test(size=WIDE) as pilot:
        await settle(pilot, app)
        assert app.rows() == ["api-server", "my-app", "my-app-two", "archive", "templates"]
        assert app.picked() == "api-server"
        await pilot.pause(0.4)
        text = "\n".join(drawn_lines(app))
        for part in ("GIT REPOSITORIES 3", "FOLDERS 2", "~ › code", "added", "develop"):
            assert part in text
        assert "github.com/acme/api-server" in text and "cmd/" in text  # the right side
        await pilot.press("down")
        assert app.picked() == "my-app" and "Open project" in "\n".join(drawn_lines(app))
        await pilot.press("up", "enter")
        await settle(pilot, app)
        assert app.sent == [str(home / "code" / "api-server")] and app.result == "p-1"


async def test_without_projects_it_starts_at_home(home):
    app = Host([])
    async with app.run_test(size=WIDE) as pilot:
        await settle(pilot, app)
        assert app.rows() == ["code"] and app.win.path == str(home)
        await pilot.press("enter")  # a plain folder opens
        await settle(pilot, app)
        assert app.win.path == str(home / "code") and app.sent == []


async def test_walking_with_the_keys(home):
    app = Host([str(home / "code" / "my-app")])
    async with app.run_test(size=WIDE) as pilot:
        await settle(pilot, app)
        await pilot.press("down", "right")  # into a repository: Enter would add it
        await settle(pilot, app)
        assert app.win.path == str(home / "code" / "my-app")
        assert app.rows() == ["my-app", "src"] and app.picked() == "my-app"
        await pilot.press("down", "right")
        await settle(pilot, app)
        assert app.rows() == ["my-app", "ui"] and app.picked() == "ui"  # not the repo around it
        await pilot.press("left")
        await settle(pilot, app)
        assert app.picked() == "src"  # where you came from
        await pilot.press("backspace")
        await settle(pilot, app)
        assert app.win.path == str(home / "code") and app.picked() == "my-app"


async def test_typing_filters_and_esc_clears_then_closes(home):
    app = Host([str(home / "code" / "my-app")])
    async with app.run_test(size=WIDE) as pilot:
        await settle(pilot, app)
        await pilot.press("a", "p", "p")
        await settle(pilot, app)
        assert app.rows() == ["my-app", "my-app-two"]
        await pilot.press("z")
        await settle(pilot, app)
        assert app.rows() == [] and "No matches for 'appz'" in "\n".join(drawn_lines(app))
        assert not app.win.query_one("#np-enter").display
        await pilot.press("enter")
        assert app.sent == []
        await type_text(pilot, app, ".")
        assert app.rows() == [".cache"]
        await pilot.press("escape")
        await settle(pilot, app)
        assert len(app.rows()) == 5
        await pilot.press("escape")
        await pilot.pause()
        assert app.result is None


async def test_a_typed_or_dropped_path(home):
    app = Host([])
    async with app.run_test(size=WIDE) as pilot:
        await settle(pilot, app)
        await type_text(pilot, app, "~/nope/x")
        assert app.error() == "No folder at ~/nope" and app.rows() == []
        await type_text(pilot, app, "~/code/my-app")
        assert app.error() == "" and app.picked() == "my-app"  # the exact name, not my-app-two
        await type_text(pilot, app, "~/code/")
        await pilot.press("escape")  # back to where you were
        await settle(pilot, app)
        assert app.rows() == ["code"]
        # Enter right after the paste, before the folder is read
        app.win.field.value = f"'{home}/code/my-app-two'"
        await pilot.press("enter")
        await settle(pilot, app)
        await pilot.pause(0.1)
        assert app.sent == [str(home / "code" / "my-app-two")]


async def test_a_folder_without_a_repository_says_what_to_do(home):
    app = Host([str(home / "code" / "my-app")])
    async with app.run_test(size=WIDE) as pilot:
        await settle(pilot, app)
        app.win.go(str(home / "code" / "templates"))
        await settle(pilot, app)
        await pilot.pause(0.3)
        text = "\n".join(drawn_lines(app))
        assert "git init" in text and "Not a git repository" in text
        assert not app.win.query_one("#np-enter").display


async def test_a_folder_that_cannot_be_read_leaves_you_where_you_are(home):
    locked = home / "code" / "templates"
    locked.chmod(0)
    if os.access(locked, os.R_OK):
        pytest.skip("running as root")
    app = Host([str(home / "code" / "my-app")])
    try:
        async with app.run_test(size=WIDE) as pilot:
            await settle(pilot, app)
            await pilot.press("up", "enter")  # up from the first row wraps to the last
            await settle(pilot, app)
            assert app.error() == "No permission to read ~/code/templates"
            assert app.win.path == str(home / "code") and len(app.rows()) == 5
    finally:
        locked.chmod(0o755)


async def test_a_refused_project_shows_why_and_can_be_retried(home):
    app = Host([str(home / "code" / "my-app")], fail=True)
    async with app.run_test(size=WIDE) as pilot:
        await settle(pilot, app)
        await pilot.press("enter")
        await pilot.pause(0.1)
        assert "Failed: not a git repository" in app.error()
        await pilot.press("enter")
        await pilot.pause(0.1)
        assert len(app.sent) == 2


async def test_mouse(home):
    app = Host([str(home / "code" / "my-app")])
    async with app.run_test(size=WIDE) as pilot:
        await settle(pilot, app)
        lst = app.win.query_one(FolderList)
        archive = 1 + 3 + 1 + 1  # label, three repositories, blank, label
        await pilot.click(lst, offset=(3, archive))
        await pilot.pause()
        assert app.picked() == "archive" and app.win.path == str(home / "code")
        await pilot.click(lst, offset=(3, archive))
        await settle(pilot, app)
        assert app.win.path == str(home / "code" / "archive")
        await pilot.click("#np-crumbs", offset=(0, 0))  # "~"
        await settle(pilot, app)
        assert app.win.path == str(home)
        await pilot.click("#np-enter")
        await settle(pilot, app)
        await pilot.click("#np-up")
        await settle(pilot, app)
        assert app.win.path == str(home) and app.win.field.has_focus
        await pilot.click("#np-cancel")
        await pilot.pause()
        assert app.result is None


@pytest.mark.parametrize("ascii_mode", [False, True])
@pytest.mark.parametrize("size", [WIDE, NARROW])
async def test_draws_only_allowed_characters_and_fits(home, size, ascii_mode):
    with glyph_mode("ascii" if ascii_mode else "unicode"):
        app = Host([str(home / "code" / "my-app")])
        async with app.run_test(size=size) as pilot:
            await settle(pilot, app)
            await asyncio.sleep(0.2)
            await pilot.pause(0.1)
            window = app.win.children[0]
            assert_glyph_safe(app, widget=window, ascii_mode=ascii_mode)
            assert app.win.query_one("#np-detail").display is (size == WIDE)
            assert "Add project Enter" in "\n".join(drawn_lines(app))
            enter = app.win.query_one("#np-enter").region
            assert window.region.contains_region(enter)


async def test_late_folder_probe_after_pane_closed(home):
    app = Host([])
    async with app.run_test(size=WIDE) as pilot:
        await settle(pilot, app)
        screen = app.win
        await screen.query_one("#np-detail").remove()
        screen._look(str(home))
        await app.workers.wait_for_complete()
        assert str(home) in screen.insides
