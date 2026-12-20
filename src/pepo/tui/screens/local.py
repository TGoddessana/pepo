"""Local tools. A separate modal owns each prompt, including its frozen target."""

from __future__ import annotations

from pathlib import Path

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static

from pepo.tui.i18n import t
from pepo.tui.settings import editor
from pepo.tui.widgets.bot_home_board import open_in_browser

from .forms import FORM_CSS
from .p4_common import watch_reconnect

PAGE = 300


class _Prompt(ModalScreen[str]):
    DEFAULT_CSS = (
        FORM_CSS
        + """
    _Prompt { align: center middle; background: $background 60%; }
    """
    )
    BINDINGS = [("escape", "dismiss", "")]

    def __init__(self, title, value="", confirm=False):
        super().__init__()
        self.caption = title
        self.initial = value
        self.confirm = confirm

    def compose(self) -> ComposeResult:
        with Vertical(classes="form"):
            yield Static(self.caption, classes="f-text", markup=False)
            yield Input(self.initial, select_on_focus=not self.initial.endswith("/"))
            yield Static(t("local.confirm" if self.confirm else "local.submit"), classes="f-dim")

    def on_input_submitted(self, event: Input.Submitted):
        if not self.confirm or event.value == "yes":
            self.dismiss(event.value)


class _Local(ModalScreen[None]):
    DEFAULT_CSS = """
    _Local { align: center middle; background: $background 60%; }
    _Local > Vertical { width: 100; max-width: 98%; height: 94%; background: $pane-panel; padding: 0 1; }
    _Local .heading { text-style: bold; height: auto; max-height: 2; }
    _Local .keys { color: $text-muted; height: auto; max-height: 6; }
    _Local .info { color: $status-needs; height: auto; max-height: 3; }
    _Local OptionList, _Local OptionList:focus { border: none; background: $pane-panel; padding: 0; height: 1fr; }
    _Local OptionList:focus > .option-list--option-highlighted { background: $pane-row-focus; color: $status-waiting; text-style: bold; }
    """
    view: str

    def __init__(self, worktree_id: str):
        super().__init__()
        self.wid = worktree_id
        self.rows = []
        self.options = OptionList()
        self.heading = Static("", classes="heading", markup=False)
        self.info = Static("", classes="info", markup=False)
        self.params = {}
        self.root = Path()
        self.more = False

    def compose(self) -> ComposeResult:
        with Vertical():
            yield self.heading
            yield self.options
            yield self.info
            keys = t(f"local.{self.view}.keys")
            if self.view == "tree":
                keys += "\n" + t("local.tree.edit")
            yield Static(keys, classes="keys")

    @property
    def current(self):
        index = self.options.highlighted
        return self.rows[index] if index is not None and index < len(self.rows) else {}

    def row_key(self, row):
        return row.get("path") or (row.get("pid"), row.get("url"), row.get("host"))

    async def call(self, action, data):
        return await self.app.client.call(
            "workspace.local", {"worktree_id": self.wid, "action": action, "data": data}
        )

    async def on_mount(self):
        # Keep selection and tree options across reopens, scoped to the current app.
        state = vars(self.app).setdefault("_local_views", {})
        self.saved = state.setdefault((self.wid, self.view), {})
        self.params = self.saved.setdefault("params", {})
        self.options.focus()
        await self.load(self.saved.get("key"))
        self.set_interval(4, self.poll_view)
        # the daemon came back (docs/09): keep this view open and read it again
        self._off_reconnect = watch_reconnect(self, lambda: self.run_worker(self.load()))

    def poll_view(self):
        if self.is_current and not any(
            w.node is self and w.group == "watch-local" for w in self.workers
        ):
            self.run_worker(self.load(quiet=True), group="watch-local", exclusive=True)

    def on_unmount(self):
        self.saved["key"] = self.row_key(self.current)
        self._off_reconnect()

    async def fetch(self):
        return await self.call(self.view, self.params)

    async def load(self, key=None, quiet=False):
        revision = self.revision = getattr(self, "revision", 0) + 1
        if not quiet:
            self.info.update(t("local.wait"))
        if key is None:
            key = self.row_key(self.current)
        previous = self.options.highlighted or 0
        try:
            result = await self.fetch()
            if revision != self.revision or not self.is_current:
                return
            if quiet:
                if self.rows == result["rows"] and not result.get("warning"):
                    return
                key = self.row_key(self.current)
            self.rows = result["rows"]
            self.more = result.get("more", False)
            self.root = Path(result.get("root", ""))
            self.heading.update(self.title_line())
            self.options.clear_options().add_options(self.label(row) for row in self.rows)
            if self.rows:
                self.options.highlighted = next(
                    (i for i, r in enumerate(self.rows) if self.row_key(r) == key),
                    min(previous, len(self.rows) - 1),
                )
                self.options.scroll_to_highlight()
            self.info.update(
                result.get("warning") or ("" if self.rows else t(f"local.{self.view}.empty"))
            )
        except Exception as exc:
            self.rows = []
            self.options.clear_options()
            self.info.update(str(exc))

    def copy(self, value):
        self.app.copy_to_clipboard(value)
        self.info.update(t("local.copy", value=value))

    async def on_option_list_option_selected(self, event: OptionList.OptionSelected):
        if event.option_index < len(self.rows):
            await self.activate(self.rows[event.option_index])

    async def on_key(self, event: events.Key):
        key = event.key
        if key == "escape" and not self.params.get("query") and not getattr(self, "search", None):
            self.dismiss()
        elif key == "r":
            await self.load()
        else:
            await self.command(key, self.current)


class PortsScreen(_Local):
    view = "ports"

    def title_line(self):
        return t("local.ports")

    def label(self, row):
        owner = (
            f"{row['project']}/{row['worktree']}"
            if row["worktree_id"]
            else t("local.ports.unknown")
        )
        mark = "*" if row["worktree_id"] == self.wid else " "
        # found by a workspace path in the command line, not by the working directory
        via = "  " + t("local.ports.by_command") if row.get("via") == "command" else ""
        return Text(
            f"{mark} {row['host']}:{row['port']}   {row['process']}  PID {row['pid']}   {owner}{via}"
        )

    async def activate(self, row):
        self.run_worker(open_in_browser(self.app, row["url"]))

    async def command(self, key, row):
        if not row:
            return
        if key == "c":
            self.copy(row["url"])
        elif key == "x":
            if not row["worktree_id"] or not row["identity"]:
                self.info.update(t("local.ports.refused"))
                return

            async def stop(value):
                if value == "yes":
                    try:
                        await self.call("terminate", {**row, "confirm": True})
                    except Exception as exc:
                        self.info.update(str(exc))
                        return
                    await self.load()
                    if self.rows:
                        self.info.update(t("local.ports.sent"))

            self.app.push_screen(_Prompt(t("local.ports.stop", **row), confirm=True), stop)


class ExplorerScreen(_Local):
    view = "tree"
    search: dict | None = None  # content search: query and its options, None in the tree

    def row_key(self, row):
        if row.get("kind") == "match":
            return (row["path"], row["line"])
        return super().row_key(row)

    async def fetch(self):
        """The tree, or the lines a content search found. orca shows names and contents in
        one search pane (FileExplorerSearchPane.tsx); here `/` filters names, `s` searches
        inside files, and both keep the hidden / ignored switches."""
        if not self.search:
            return await self.call(self.view, self.params)
        found = await self.call(
            "search",
            {
                **self.search,
                "hidden": self.params.get("hidden"),
                "ignored": self.params.get("ignored"),
            },
        )
        rows = [dict(m, kind="match", depth=0, status="") for m in found["matches"]]
        note = t("local.search.count", count=len(rows), files=found["files"])
        if found["truncated"]:
            note += "  " + t("local.search.more")
        root = getattr(self, "root", Path())
        return {"rows": rows, "warning": note if rows else "", "root": str(root)}

    def title_line(self):
        if self.search:
            flags = [
                t("local.search." + k) for k in ("case", "word", "regex") if self.search.get(k)
            ]
            return "   ".join([t("local.search"), self.search["query"], *flags])
        parts = [t("local.tree"), self.root.name]
        for flag in ("hidden", "ignored", "changed"):
            if self.params.get(flag):
                parts.append(t(f"local.tree.{flag}"))
        if self.params.get("query"):
            parts.append("/" + self.params["query"])
        if self.params.get("offset") or self.more:
            parts.append(t("local.tree.page", number=1 + self.params.get("offset", 0) // PAGE))
        if self.more:
            parts.append(t("local.tree.more"))
        return "   ".join(parts)

    def label(self, row):
        path = row["path"]
        if row["kind"] == "match":
            text = Text(f"{path}:{row['line']}", style="bold")
            text.append("  " + row["text"].strip())
            return text
        search = self.params.get("query")
        indent = "" if search else "  " * min(row["depth"], 12)
        name = path if search else Path(path).name
        if row["kind"] == "dir":
            mark = "-" if path in self.params.get("expanded", []) else "+"
            name = f"{mark} {name}/"
        elif row["kind"] == "link":
            name += " @"
        return Text(f"{row['status']:2}  {indent}{name}")

    async def expand(self, path, opening):
        expanded = set(self.params.get("expanded", []))
        if opening:
            expanded.add(path)
            if self.params.get("query"):
                expanded.update(str(p) for p in Path(path).parents if p != Path("."))
                self.params.update(query="", offset=0)
        else:
            expanded.discard(path)
        self.params["expanded"] = sorted(expanded)
        await self.load(path)

    async def activate(self, row):
        path = row["path"]
        if row["kind"] == "match":
            try:
                result = await self.call("open", {"path": path})
                editor.open_file(self.app, Path(result["path"]), row["line"])
            except Exception as exc:
                self.info.update(str(exc))
            return
        if row["kind"] == "dir":
            await self.expand(
                path, bool(self.params.get("query")) or path not in self.params.get("expanded", [])
            )
            return
        try:
            result = await self.call("open", {"path": path, "identity": row["identity"]})
            editor.open_file(self.app, Path(result["path"]))
            await self.load()
        except Exception as exc:
            self.info.update(str(exc))

    def prompt(self, action, row):
        path = row.get("path", "")
        default = ""
        label = action
        if action == "query":
            default = self.params.get("query", "")
        elif action == "search":
            default = (self.search or {}).get("query", "")
        elif action == "rename":
            default = Path(path).name
        elif action == "delete":
            if row["kind"] == "dir":
                label = "folder"
        else:
            folder = path if row.get("kind") == "dir" else path.rpartition("/")[0]
            default = folder + "/" if folder else ""

        async def submit(value):
            if value is None:
                return
            if action == "query":
                self.params.update(query=value.strip(), offset=0)
                await self.load("")
                return
            if action == "search":
                self.search = {**(self.search or {}), "query": value} if value.strip() else None
                await self.load("")
                return
            target = path
            data = {"path": path, "identity": row.get("identity")}
            if action in ("delete", "trash"):
                data["confirm"] = value == "yes"
            elif action == "rename":
                data["name"] = value
                target = str(Path(path).parent / value)
            else:
                data["path"] = target = value
            try:
                await self.call(action, data)
            except Exception as exc:
                self.info.update(str(exc))
                return
            if action == "trash":
                await self.load(target)
                self.info.update(t("local.tree.trashed", path=path))
                return
            if action in ("mkdir", "touch", "rename"):
                expanded = set(self.params.get("expanded", []))
                expanded.update(str(p) for p in Path(target).parents if p != Path("."))
                self.params["expanded"] = sorted(expanded)
            await self.load(target)

        if action == "trash" and row.get("kind") == "dir":
            label = "trash_folder"
        self.app.push_screen(
            _Prompt(t(f"local.tree.{label}", path=path), default, action in ("delete", "trash")),
            submit,
        )

    async def undo(self):
        try:
            result = await self.call("restore", {})
        except Exception as exc:
            self.info.update(str(exc))
            return
        await self.load(result["path"])
        self.info.update(t("local.tree.restored", path=result["path"]))

    async def command(self, key, row):
        path = row.get("path", "")
        if self.search:
            # in the results: Esc back to the tree, s another search, option keys re-run it
            if key == "escape":
                self.search = None
                await self.load("")
            elif key == "s":
                self.prompt("search", {})
            elif key in ("C", "w", "e"):
                name = {"C": "case", "w": "word", "e": "regex"}[key]
                self.search[name] = not self.search.get(name)
                await self.load("")
            elif row and key in ("c", "a"):
                self.copy(path if key == "c" else str(self.root / path))
            return
        if key == "s":
            self.prompt("search", {})
        elif key == "u":
            await self.undo()
        elif key in ("h", "i", "g"):
            flag = {"h": "hidden", "i": "ignored", "g": "changed"}[key]
            self.params[flag] = not self.params.get(flag)
            self.params["offset"] = 0
            await self.load()
        elif key == "escape":
            self.params.update(query="", offset=0)
            await self.load()
        elif key in ("left_square_bracket", "right_square_bracket"):
            offset = self.params.get("offset", 0)
            if key == "left_square_bracket" or self.more:
                self.params["offset"] = max(
                    0, offset + (-PAGE if key == "left_square_bracket" else PAGE)
                )
                await self.load()
        elif key in ("n", "d", "slash", "m", "x", "X", "delete", "f2"):
            action = {
                "n": "touch",
                "d": "mkdir",
                "slash": "query",
                "m": "rename",
                "f2": "rename",
                # x moves to the trash and u brings it back; X deletes for good
                "x": "trash",
                "delete": "trash",
                "X": "delete",
            }[key]
            if row or action in ("touch", "mkdir", "query"):
                self.prompt(action, row)
        elif row:
            if key in ("c", "a"):
                self.copy(path if key == "c" else str(self.root / path))
            elif key == "right" and row["kind"] == "dir":
                await self.expand(path, True)
            elif key == "left":
                if path in self.params.get("expanded", []):
                    await self.expand(path, False)
                else:
                    parent = path.rpartition("/")[0]
                    for index, item in enumerate(self.rows):
                        if item["path"] == parent:
                            self.options.highlighted = index
                            break
