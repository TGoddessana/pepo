"""Add project: a folder browser (orca: RemoteFileBrowser.tsx) -> project.add, what
`pepo project add` does. Git repositories come first; Enter adds one, or opens a plain folder.
Typing filters the folder, a path goes there. orca's "Add project" menu also clones and creates
projects; those stay in the CLI."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable

from rich.style import Style
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.timer import Timer
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from pepo.tui import folders, glyphs
from pepo.tui.folders import Folder, Inside, Listing
from pepo.tui.i18n import t
from pepo.tui.theme import TOKENS
from pepo.tui.widgets.rows import two_sided

from .forms import FormButton

Submit = Callable[[str], Awaitable[str]]  # folder -> the project id

SIDE_BY_SIDE = 96  # narrower windows show the list only
DETAIL_DELAY = 0.12  # passing over a folder with the arrows does not read it


class PathInput(Input):
    """The filter field. The keys it has no use for walk the folders: Left and Backspace when it is
    empty, Right at its end."""

    class Walk(Message):
        def __init__(self, into: bool) -> None:
            self.into = into
            super().__init__()

    def action_cursor_left(self, select: bool = False) -> None:
        if self.value or select:
            super().action_cursor_left(select)
        else:
            self.post_message(self.Walk(into=False))

    def action_cursor_right(self, select: bool = False) -> None:
        if self.cursor_position < len(self.value) or select:
            super().action_cursor_right(select)
        else:
            self.post_message(self.Walk(into=True))

    def action_delete_left(self) -> None:
        if self.value:
            super().action_delete_left()
        else:
            self.post_message(self.Walk(into=False))


class FolderList(OptionList, can_focus=False):
    """Driven from the field. A click picks a row, a click on the picked row is Enter."""

    again = False

    def on_click(self, event: events.Click) -> None:  # runs before OptionList's own
        self.again = event.style.meta.get("option") == self.highlighted


class Crumbs(Static):
    """~ › code › web: a click goes there."""

    def show(self, path: str) -> None:
        home = os.path.expanduser("~")
        chain = [path]
        while chain[0] not in (home, "/"):
            chain.insert(0, os.path.dirname(chain[0]))
        names = [
            folders.short(p) if p == home else folders.shown(os.path.basename(p)) or "/"
            for p in chain
        ]
        # too long: the first ones give way, never the folder you are in
        room = max(10, self.size.width)
        cut = 0
        while (
            cut < len(names) - 1 and Text(" > ".join(names[cut:])).cell_len + 6 * bool(cut) > room
        ):
            cut += 1
        out = Text()
        if cut:
            out.append(f"... {glyphs.g(glyphs.NEXT)} ", TOKENS["section-label"])
        for i in range(cut, len(names)):
            last = i == len(names) - 1
            style = Style(
                color=None if last else TOKENS["section-label"], bold=last, meta={"go": chain[i]}
            )
            out.append(glyphs.clip(names[i], room - 6) if last else names[i], style)
            if not last:
                out.append(f" {glyphs.g(glyphs.NEXT)} ", TOKENS["section-label"])
        self.update(out)

    def on_click(self, event: events.Click) -> None:
        path = event.style.meta.get("go")
        if path is not None:
            self.screen.go(path)  # type: ignore[attr-defined]


class NewProjectScreen(ModalScreen[str | None]):
    DEFAULT_CSS = """
    NewProjectScreen { align: center middle; }
    NewProjectScreen > Vertical { width: 108; max-width: 95%; height: 30; max-height: 95%;
        background: $pane-panel; padding: 1 2; }
    NewProjectScreen #np-head { height: 1; margin-bottom: 1; }
    NewProjectScreen #np-title { width: 1fr; text-style: bold; }
    NewProjectScreen #np-crumbs { height: 1; }
    NewProjectScreen Input { border: none; background: $pane-bar; height: 1; padding: 0 1; }
    NewProjectScreen Input:focus { border: none; background: $pane-row-focus; }
    NewProjectScreen #np-error { color: $status-failed; height: auto; min-height: 1;
        max-height: 3; }
    NewProjectScreen #np-body { height: 1fr; }
    NewProjectScreen #np-list { width: 1fr; height: 1fr; border: none; padding: 0;
        background: $pane-panel; scrollbar-size: 1 1; scrollbar-gutter: stable; }
    NewProjectScreen #np-list > .option-list--option-highlighted {
        background: $pane-row-focus; color: $foreground; text-style: bold; }
    NewProjectScreen #np-detail { width: 48; height: 1fr; margin-left: 2; padding: 1 2;
        background: $pane-bar; }
    NewProjectScreen #np-foot { height: 1; margin-top: 1; }
    NewProjectScreen #np-fill { width: 1fr; height: 1; }
    NewProjectScreen.-narrow #np-detail { display: none; }
    """
    AUTO_FOCUS = "#np-path"
    BINDINGS = [
        Binding("escape", "cancel", show=False),
        Binding("up", "move('cursor_up')", show=False, priority=True),
        Binding("down", "move('cursor_down')", show=False, priority=True),
        Binding("pageup", "move('page_up')", show=False, priority=True),
        Binding("pagedown", "move('page_down')", show=False, priority=True),
    ]

    def __init__(self, submit: Submit, project_paths: list[str] | None = None) -> None:
        """`project_paths`: the projects pepo has, oldest first."""
        super().__init__()
        self.submit = submit
        self.added = set(project_paths or [])
        self.path = folders.start_folder(project_paths or [])  # where you are
        self.listing = Listing(self.path)  # what is listed: `path`, or the folder of a typed path
        self.rows: dict[str, Folder] = {}  # option id -> folder
        self.insides: dict[str, Inside] = {}
        self.reading = False
        self.enter_next = False  # Enter came before the folder was read
        self.busy = False
        self._detail_timer: Timer | None = None

    def compose(self) -> ComposeResult:
        with Vertical():
            with Horizontal(id="np-head"):
                yield Static(t("modal.add_project"), id="np-title")
                yield FormButton("x", id="np-close")
            yield Crumbs(id="np-crumbs")
            yield PathInput(placeholder=t("new_project.input"), id="np-path")
            yield Static("", id="np-error", markup=False)
            with Horizontal(id="np-body"):
                yield FolderList(id="np-list")
                yield Static("", id="np-detail")
            with Horizontal(id="np-foot"):
                yield FormButton(
                    t("new_project.parent"),
                    t("new_project.parent_key"),
                    id="np-up",
                    classes="-first",
                )
                yield Static("", id="np-fill")
                yield FormButton(t("modal.cancel"), "Esc", id="np-cancel")
                yield FormButton("", main=True, id="np-enter")

    def on_mount(self) -> None:
        self.query_one("#np-enter").display = False
        self._load(self.path)

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.width < SIDE_BY_SIDE, "-narrow")
        self.call_after_refresh(self._redraw)

    @property
    def field(self) -> PathInput:
        return self.query_one("#np-path", PathInput)

    @property
    def list(self) -> FolderList:
        return self.query_one("#np-list", FolderList)

    # ------------------------------------------------------------------ reading folders

    def go(self, path: str, pick: str | None = None) -> None:
        """Walk to a folder; `pick` is the path to highlight there."""
        self.enter_next = False
        self.field.focus()
        self._load(path, walk=True, pick=pick)

    def _load(self, path: str, *, walk: bool = False, pick: str | None = None) -> None:
        self.reading = True
        self.run_worker(self._read(path, walk, pick), group="np-list", exclusive=True)

    async def _read(self, path: str, walk: bool, pick: str | None) -> None:
        got = await asyncio.to_thread(folders.listing, path)
        self.reading = False
        if self.query_one_optional("#np-list") is None:
            return
        if walk and got.error:  # stay where you are
            self._error(t(f"new_project.{got.error}", path=folders.short(path)))
            return
        if walk:
            self.path = path
            with self.prevent(Input.Changed):
                self.field.value = ""
        self.listing = got
        self._error(t(f"new_project.{got.error}", path=folders.short(path)) if got.error else "")
        self._fill(pick)
        if self.enter_next:
            self.enter_next = False
            self._enter()

    def _error(self, text: str) -> None:
        self.query_one("#np-error", Static).update(text)

    def _wanted(self) -> tuple[str, str]:
        """The folder to list and the filter in it, from where you are and what is typed."""
        text = self.field.value
        return folders.typed(text, self.path) or (self.path, text.strip())

    # ------------------------------------------------------------------ drawing

    def _is_added(self, f: Folder) -> bool:
        return f.repo is not None and (
            f.repo.root in self.added or os.path.realpath(f.repo.root) in self.added
        )

    def _shown(self) -> tuple[list[Folder], str]:
        query = folders.shown(self._wanted()[1])
        q = query.casefold()
        if self.listing.error:
            return [], query
        rows = [
            f
            for f in self.listing.folders
            if q in f.name.casefold() and (q.startswith(".") or not f.name.startswith("."))
        ]
        if self.listing.inside_of and not q:
            rows.insert(0, self.listing.inside_of)
        return rows, query

    def _fill(self, pick: str | None = None) -> None:
        """The rows for what is typed, with one picked: `pick`, the exact name typed, or the first."""
        self.query_one(Crumbs).show(self.listing.path)
        rows, query = self._shown()
        options: list[Option] = []
        self.rows = {}
        first: int | None = None
        best = 0
        width = self.list.scrollable_content_region.width - 2
        for key, group in (
            ("repos", [f for f in rows if f.repo]),
            ("folders", [f for f in rows if not f.repo]),
        ):
            if not group:
                continue
            if options:
                options.append(Option("", disabled=True))
            head = f" {t(f'new_project.{key}').upper()} {len(group)}"
            options.append(Option(Text(head, f"bold {TOKENS['section-label']}"), disabled=True))
            for f in group:
                if f.path == pick:
                    score = 4
                elif query and f.name.casefold() == query.casefold():
                    score = 3
                elif f.here and f.path != self.listing.path or f.path == os.path.expanduser("~"):
                    score = 1  # the repository around this folder: not what you came for
                else:
                    score = 2
                if score > best:
                    first, best = len(options), score
                oid = str(len(options))
                self.rows[oid] = f
                options.append(Option(self._row(f, query, width), id=oid))
        if not options and not self.listing.error:
            key = "no_matches" if query else "no_repo"
            text = Text(t(f"new_project.{key}", text=query), TOKENS["section-label"])
            for line in text.wrap(self.app.console, max(10, width)):
                options.append(Option(Text(" ").append_text(line), disabled=True))
        lst = self.list
        lst.clear_options()
        lst.add_options(options)
        lst.highlighted = first
        self._picked_changed()

    def _row(self, f: Folder, query: str, width: int) -> Text:
        name = Text(f.name + ("" if f.repo else "/"), no_wrap=True)
        at = f.name.casefold().find(query.casefold()) if query else -1
        if at >= 0:
            name.stylize(f"bold {TOKENS['status-waiting']}", at, at + len(query))
        meta = ""
        if f.here:
            meta = t(
                "new_project.this_folder"
                if f.path == self.listing.path
                else "new_project.this_repo"
            )
        elif self._is_added(f):
            meta = f"{glyphs.g(glyphs.CHECK)} {t('new_project.added')}"
        elif f.repo:
            meta = glyphs.clip(f.repo.branch, max(8, width // 3))
        return Text(" ").append_text(two_sided(name, meta, width, TOKENS["section-label"]))

    def _redraw(self) -> None:
        f = self.picked()
        self._fill(f.path if f else None)

    def picked(self) -> Folder | None:
        lst = self.list
        if lst.highlighted is None:
            return None
        return self.rows.get(lst.get_option_at_index(lst.highlighted).id or "")

    def _picked_changed(self) -> None:
        f = self.picked()
        button = self.query_one("#np-enter", FormButton)
        button.display = f is not None
        if f is not None:
            key = "open_folder" if not f.repo else "open" if self._is_added(f) else "add"
            button.set_label(t(f"new_project.{key}"), "Enter")
        if self._detail_timer is not None:
            self._detail_timer.stop()
            self._detail_timer = None
        self._detail()
        path = f.path if f else self.listing.path
        if path not in self.insides and not self.listing.error and not self.has_class("-narrow"):
            self._detail_timer = self.set_timer(DETAIL_DELAY, lambda: self._look(path))

    def _look(self, path: str) -> None:
        async def look() -> None:
            self.insides[path] = await asyncio.to_thread(folders.inside, path)
            self._detail()

        self.run_worker(look(), group="np-detail", exclusive=True)

    def _detail(self) -> None:
        """The picked folder, or the listed one when it has nothing to pick."""
        # A folder probe may finish while Textual is removing the screen's children.
        pane = self.query_one_optional("#np-detail", Static)
        if pane is None or self.query_one_optional("#np-list") is None:
            return
        f = self.picked()
        if f is None and (self.listing.error or self._wanted()[1]):
            pane.update("")
            return
        path = f.path if f else self.listing.path
        name = f.name if f else folders.shown(os.path.basename(path) or path)
        room = max(10, pane.size.width - 4)  # its padding
        label = f"bold {TOKENS['section-label']}"
        dim = TOKENS["section-label"]
        lines = [
            Text(glyphs.clip(name, room), "bold"),
            Text(self._tail(folders.short(path), room), dim),
        ]
        seen = self.insides.get(path)
        lines.append(Text(""))
        if f and f.repo:
            lines.append(Text(t("new_project.repo").upper(), label))
            for key, value in (
                ("branch", f.repo.branch),
                ("remote", f.repo.remote or t("new_project.no_remote")),
            ):
                line = Text(f"{t(f'new_project.{key}')}: ", dim)
                line.append(glyphs.clip(value, room - line.cell_len), TOKENS["speaker-you"])
                lines.append(line)
            if f.repo.linked:
                where = folders.short(f.repo.root)
                lines += Text(t("new_project.worktree_of", path=where), dim).wrap(
                    self.app.console, room
                )
        else:
            n = seen.repos if seen else 0
            key = "repo_inside" if n == 1 else "repos_inside" if n else "not_repo"
            lines.append(Text(t(f"new_project.{key}", n=n) if seen else "", dim))
        lines += [Text(""), Text(t("new_project.inside").upper(), label)]
        if seen is not None:
            space = max(2, pane.size.height - 2 - len(lines))
            names = seen.names if len(seen.names) <= space else seen.names[: space - 1]
            for n in names:
                lines.append(
                    Text(glyphs.clip(n, room), TOKENS["speaker-you"] if n.endswith("/") else dim)
                )
            if len(names) < len(seen.names):
                lines.append(Text(t("new_project.more", n=len(seen.names) - len(names)), dim))
            elif seen.denied:
                lines.append(Text(t("new_project.denied", path=name), dim))
            elif not names:
                lines.append(Text(t("new_project.empty"), dim))
        pane.update(Text("\n").join(lines))

    @staticmethod
    def _tail(path: str, room: int) -> str:
        """A long path keeps its end."""
        text = Text(path)
        if text.cell_len <= room:
            return path
        while path and Text(path).cell_len > room - 3:
            path = path[1:]
        return "..." + path

    # ------------------------------------------------------------------ events and actions

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        self.enter_next = False
        folder, _ = self._wanted()
        if folder != self.listing.path or self.reading:
            self._load(folder)
        else:
            if not self.listing.error:
                self._error("")
            self._fill()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._enter()

    def on_path_input_walk(self, event: PathInput.Walk) -> None:
        event.stop()
        if self.reading or self.busy:
            return
        if not event.into:
            self._up()
        elif (f := self.picked()) is not None and f.path != self.listing.path:
            self.go(f.path)

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        self._picked_changed()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if self.list.again:
            self.list.again = False
            self._enter()

    def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        if event.button.id == "np-up":
            self._up()
        elif event.button.id == "np-enter":
            self._enter()
        else:
            self.dismiss(None)

    def action_move(self, how: str) -> None:
        if self.rows:
            getattr(self.list, f"action_{how}")()

    def action_cancel(self) -> None:
        """What is typed clears first; the next Esc closes (orca)."""
        if self.field.value:
            self.field.value = ""
            self.field.focus()
        else:
            self.dismiss(None)

    def _up(self) -> None:
        here = self.listing.path
        if (parent := os.path.dirname(here)) != here:
            self.go(parent, pick=here)

    def _enter(self) -> None:
        if self.busy:
            return
        if self.reading:
            self.enter_next = True
            return
        f = self.picked()
        if f is None:
            return
        if f.repo is None:
            self.go(f.path)
            return
        self.busy = True
        self.run_worker(self._add(f.repo.root), group="np-add")

    async def _add(self, root: str) -> None:
        self._error("")
        try:
            project_id = await self.submit(root)
        except Exception as e:
            self._error(t("modal.failed", error=getattr(e, "message", None) or str(e)))
            self.busy = False
            return
        self.dismiss(project_id)
