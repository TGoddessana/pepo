"""Worktree source control and unified diff review."""

from __future__ import annotations

import re
from pathlib import Path

from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, HorizontalScroll, Vertical
from textual.screen import ModalScreen
from textual.strip import Strip
from textual.widgets import Input, OptionList, Static, TextArea

from pepo.tui.i18n import t
from pepo.tui.screens.forms import FormButton
from pepo.tui.screens.p4_common import watch_reconnect

HEADER = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _t(key, **kwargs):
    return t("source." + key, **kwargs)


class _Dialog(ModalScreen):
    DEFAULT_CSS = """
    _Dialog { align: center middle; background: $background 65%; }
    _Dialog > Vertical { width: 78; max-width: 95%; height: auto; max-height: 90%; padding: 1 2; background: $pane-panel; }
    _Dialog Static { height: auto; max-height: 6; }
    _Dialog OptionList { height: auto; max-height: 12; background: $pane-main; border: none; margin-top: 1; }
    _Dialog TextArea { height: 8; }
    _Dialog Horizontal { height: 1; margin-top: 1; }
    """
    BINDINGS = [
        Binding("escape", "back"),
        Binding("ctrl+s", "save", priority=True),
        Binding("ctrl+g", "again", priority=True, show=False),
    ]

    def __init__(self, label, options=None, value="", single=False, submit="save"):
        super().__init__()
        self.label, self.items, self.value, self.single, self.submit = (
            label,
            options,
            value,
            single,
            submit,
        )

    def compose(self):
        with Vertical():
            yield Static(self.label, markup=False)
            if self.items:
                yield OptionList(*(Text(label) for _, label in self.items))
            elif self.single:
                yield Input(self.value)
            else:
                yield TextArea(self.value)
            with Horizontal():
                yield FormButton(_t("back"), "Esc", id="back", classes="-first")
                if self.submit == "commit":
                    yield FormButton(_t("generate"), "Ctrl+G", id="again")
                if not self.items:
                    yield FormButton(_t(self.submit), "Ctrl+S", id="save", main=True)

    def action_again(self):
        if self.submit == "commit":
            self.dismiss(("again", self.query_one(TextArea).text))

    def action_back(self):
        if self.submit == "commit":
            self.dismiss(("back", self.query_one(TextArea).text))
        else:
            self.dismiss(None)

    def on_form_button_pressed(self, event):
        if event.button.id == "back":
            self.action_back()
        elif event.button.id == "again":
            self.action_again()
        else:
            self.action_save()

    def on_input_submitted(self):
        self.action_save()

    def action_save(self):
        if not self.items:
            self.dismiss(
                self.query_one(Input).value if self.single else self.query_one(TextArea).text
            )

    def on_option_list_option_selected(self, event):
        self.dismiss(self.items[event.option_index][0])


def line_numbers(patch):
    old = new = None
    for line in patch.split("\n"):
        match = HEADER.match(line)
        if match:
            old, new = int(match[1]), int(match[2])
        elif old is not None and line.startswith((" ", "+", "-")):
            yield ("" if line[0] == "+" else str(old), "" if line[0] == "-" else str(new))
            old += line[0] != "+"
            new += line[0] != "-"
            continue
        yield ("", "")


class _Patch(TextArea):
    numbers = ()
    digits = 3

    def load_text(self, text):
        self.numbers = list(line_numbers(text))
        self.digits = max(3, max(len(s) for pair in self.numbers for s in pair))
        super().load_text(text)

    @property
    def gutter_width(self):
        return 2 * self.digits + 3

    def render_line(self, y):
        strip = super().render_line(y)
        index = self.scroll_offset.y + y
        if index >= len(self.numbers):
            return strip
        left, right = self.numbers[index]
        style = self.rich_style + Style(dim=True)
        gutter = Strip([Segment(f"{left:>{self.digits}} {right:>{self.digits}}  ", style)])
        return Strip.join([gutter, strip.crop(self.gutter_width)])

    def get_line(self, line_index):
        text = super().get_line(line_index)
        color = {"+": "success", "-": "error", "@": "accent"}.get(text.plain[:1])
        if color:
            text.stylize(getattr(self.app.current_theme, color))
        return text


def _range(text, selection):
    (first, _), (last, column) = sorted(selection)
    if last > first and column == 0:
        last -= 1
    old = new = None
    positions = []
    for i, line in enumerate(text.split("\n")[: last + 1]):
        header = HEADER.match(line)
        if header:
            old, new = int(header[1]), int(header[2])
        elif old is not None and line.startswith((" ", "+", "-")):
            if i >= first:
                positions.append((None if line[0] == "+" else old, None if line[0] == "-" else new))
            old += line[0] != "+"
            new += line[0] != "-"
    if len(positions) == last - first + 1:
        for index, side in [(1, "new"), (0, "old")]:
            lines = [p[index] for p in positions]
            if None not in lines and lines[-1] - lines[0] == last - first:
                return dict(side=side, start_line=lines[0], end_line=lines[-1])
    raise ValueError(_t("invalid_range"))


class SourceScreen(ModalScreen):
    DEFAULT_CSS = """
    SourceScreen { background: $pane-panel; }
    SourceScreen > Vertical { width: 100%; height: 100%; padding: 1; background: $pane-panel; }
    SourceScreen Static { height: 1; }
    SourceScreen #branch { text-style: bold; color: $section-title; }
    SourceScreen #feedback { color: $status-needs; }
    SourceScreen .tools { height: 1; margin-top: 1; scrollbar-size-horizontal: 0; }
    SourceScreen FormButton { margin-left: 1; }
    SourceScreen #split { margin-top: 1; }
    SourceScreen OptionList { width: 32%; background: $pane-panel; border: none; }
    SourceScreen OptionList:focus { border: none; }
    SourceScreen _Patch { width: 1fr; border: none; background: $pane-main; }
    SourceScreen #hint { color: $text-muted; }
    """
    BINDINGS = [
        Binding(key, f"do('{action}')", priority=True, show=False)
        for key, action in [
            ("escape", "back"),
            ("ctrl+r", "refresh"),
            ("ctrl+g", "generate"),
            ("ctrl+s", "change"),
            ("ctrl+n", "line"),
            ("ctrl+j", "next"),
            ("ctrl+k", "previous"),
            ("ctrl+b", "menu"),
            ("ctrl+h", "hunk"),
            ("ctrl+o", "notes"),
            ("ctrl+p", "previous_file"),
            ("ctrl+f", "next_file"),
            ("ctrl+d", "next_page"),
            ("ctrl+u", "previous_page"),
        ]
    ]

    def __init__(self, worktree_id: str):
        super().__init__()
        self.wid = worktree_id
        self.base = ""
        self.files = []
        self.current = {}
        self.preview = {}
        self.busy = False
        self.generating = False
        self.draft = ""
        self.draft_tree = ""
        self.page = 0
        self.encoding = ""
        self.view = {}
        self.pinned = False  # a command's result is on the feedback line

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(_t("title"), id="branch", markup=False)
            with HorizontalScroll(classes="tools"):
                for cmd in ("refresh", "compare", "sync", "commit", "generate", "notes", "back"):
                    yield FormButton(_t(cmd), id=cmd)
            with Horizontal(id="split"):
                yield OptionList(id="files")
                yield _Patch(read_only=True, show_line_numbers=True, soft_wrap=False, id="patch")
            yield Static("", id="feedback", markup=False)
            with HorizontalScroll(classes="tools"):
                for cmd in (
                    "change",
                    "hunk",
                    "discard",
                    "menu",
                    "file",
                    "line",
                    "previous",
                    "next",
                ):
                    yield FormButton(_t(cmd), id=cmd)
            yield Static(_t("hint"), id="hint")

    async def _rpc(self, action, **data):
        return await self.app.client.call(
            "workspace.source", dict(worktree_id=self.wid, action=action, data=data)
        )

    def on_mount(self):
        self.drafts = vars(self.app).setdefault("_commit_drafts", {})
        self.draft, self.draft_tree = self.drafts.get(self.wid, ("", ""))
        self.action_do("refresh")
        self.set_interval(4, self._poll)
        # the daemon came back (docs/09): this screen stays open and reads again
        self._off_reconnect = watch_reconnect(self, self._reconnected)

    def on_unmount(self):
        self._off_reconnect()

    def _reconnected(self):
        self.busy = self.generating = False
        self.action_do("refresh")

    def _diff_args(self, selected):
        return dict(selected, base=self.base, page=self.page, encoding=self.encoding)

    def _shown(self, result):
        """The patch, or for an image / other binary the facts a terminal can show."""
        binary = result.get("binary")
        if not binary:
            return result["patch"]

        def side(name):
            info = binary.get(name)
            if not info:
                return _t("binary_absent", side=_t("binary_" + name))
            size = info.get("width") and f"{info['width']} x {info['height']}   " or ""
            return _t(
                "binary_side",
                side=_t("binary_" + name),
                format=info.get("format", ""),
                size=size,
                bytes=f"{info['bytes']:,}",
            )

        return "\n".join(
            [
                _t("binary_" + binary["kind"], path=self.current.get("path", "")),
                side("old"),
                side("new"),
                "",
                _t("binary_hint"),
            ]
        )

    @work(group="poll", exclusive=True, exit_on_error=False)
    async def _poll(self):
        if self.busy or self.app.screen is not self:
            return
        selected = self.current
        base = self.base
        try:
            view = await self._rpc("status", base=base)
        except Exception as e:
            # the daemon is away: say so and keep what is on screen; the next tick or the
            # reconnect reads again
            self._say(str(e))
            return
        if self.busy or base != self.base or selected is not self.current:
            return
        if view != getattr(self, "last_view", None):
            await self._load(base, view)
        elif selected and self.preview:
            diff = await self._rpc("diff", **self._diff_args(selected))
            if not self.busy and selected is self.current and diff != self.preview:
                self.preview = diff
                self.query_one(_Patch).load_text(self._shown(diff))
                self._say(_t("updated"))

    def _say(self, msg):
        self.query_one("#feedback", Static).update(msg)

    async def _load(self, base, view=None):
        view = view or await self._rpc("status", base=base)
        self.last_view = self.view = view
        self.base = base
        self.default_base = view["default_base"]
        operation = view.get("operation") or ""
        if operation:
            step = (
                f" {view['operation_step']}/{view['operation_steps']}"
                if view.get("operation_steps")
                else ""
            )
            operation = _t(
                "operating", operation=operation + step, conflicts=view.get("conflicts", 0)
            )
        self.query_one("#branch", Static).update(
            _t(
                "heading",
                branch=" ".join(filter(None, (view["branch"], operation))),
                upstream=view["upstream"] or "-",
                ahead=view["ahead"],
                behind=view["behind"],
                count=len(view["notes"]),
                base=base,
            )
        )
        items = self.query_one(OptionList)
        selection = items.highlighted or 0
        self.files = view["files"]
        if self.current in self.files:
            selection = self.files.index(self.current)
        self.current = {}
        self.preview = {}
        items.clear_options()
        items.add_options(
            [
                Text(
                    f"{_t('untracked' if f['status'] == '?' else f['scope'])}  {f['status']}  "
                    + (f["old_path"] + " -> " if f["old_path"] else "")
                    + f["path"]
                )
                for f in self.files
            ]
        )
        self.query_one(_Patch).load_text("")
        if self.files:
            items.highlighted = min(selection, len(self.files) - 1)
            self._show(items.highlighted)
        else:
            self._say(_t("clean"))

    def on_option_list_option_highlighted(self, event):
        if event.option_index == self.query_one(OptionList).highlighted:
            self._show(event.option_index)

    def on_option_list_option_selected(self):
        self.query_one(_Patch).focus()

    @work(group="diff", exit_on_error=False)
    async def _show(self, index, keep=False):
        if index >= len(self.files) or (self.files[index] is self.current and not keep):
            return
        if not keep:
            self.page, self.encoding = 0, ""
        self.current = selected = self.files[index]
        self.preview = {}
        area = self.query_one(_Patch)
        area.load_text("")
        try:
            result = await self._rpc("diff", **self._diff_args(self.current))
            if self.current is not selected:
                return
            area.load_text(self._shown(result))
            self.preview = result
            self.query_one("#change", FormButton).set_label(
                _t(
                    {
                        "conflict": "resolve",
                        "staged": "unstage",
                        "unstaged": "stage",
                        "branch": "compare",
                    }[self.current["scope"]]
                )
            )
            if self.pinned:
                # the outcome of the last command stays readable until another file is opened
                self.pinned = False
            elif result.get("pages", 1) > 1:
                self._say(_t("paged", page=result["page"] + 1, pages=result["pages"]))
            elif result["truncated"]:
                self._say(_t("truncated"))
            elif result.get("decoded"):
                self._say(_t("decoded", encoding=result["encoding"]))
        except Exception as e:
            self._say(str(e))

    def on_form_button_pressed(self, event):
        self.action_do(event.button.id)

    def action_do(self, cmd):
        if cmd == "back":
            if self.generating:
                self._cancel()
            elif not self.busy:
                self.dismiss()
        elif cmd in ("previous_file", "next_file") and self.files:
            items = self.query_one(OptionList)
            items.highlighted = (
                (items.highlighted or 0) + (1 if cmd == "next_file" else -1)
            ) % len(self.files)
        elif cmd in ("previous_page", "next_page"):
            self._turn(1 if cmd == "next_page" else -1)
        elif not self.busy:
            self.busy = True
            self._perform(cmd)

    def _turn(self, step):
        """Another page of a large patch, so every hunk can be read and acted on."""
        pages = self.preview.get("pages", 1)
        target = self.page + step
        if self.busy or not self.current or not 0 <= target < pages:
            return
        self.pinned = False
        self.page = target
        self._show(self.files.index(self.current), keep=True)

    @work
    async def _cancel(self):
        try:
            await self._rpc("cancel")
        except Exception as e:
            self._say(str(e))

    async def _choose(self, label, items):
        return await self.app.push_screen_wait(_Dialog(label, items))

    async def _confirm(self, label):
        return await self._choose(label, [(False, _t("back")), (True, _t("confirm"))])

    async def _notes(self):
        result = await self._rpc("notes")
        notes = result["notes"]
        if not notes:
            raise ValueError(_t("empty"))
        options = [
            (
                n,
                ("[" + _t("stale") + "] " if n["stale"] else "")
                + ("[" + _t("moved") + "] " if n.get("moved") else "")
                + f"{n['path']} {n['side']} {n['start_line']}-{n['end_line']}   {n['body']}",
            )
            for n in notes
        ]
        choice = await self._choose(
            _t("notes"), [("all", _t("send_all")), ("file", _t("send_file")), *options]
        )
        if not choice:
            return
        if isinstance(choice, dict):
            cmd = await self._choose(
                choice["body"], [(k, _t(k)) for k in ("edit", "delete", "send")]
            )
            if cmd == "edit":
                body = await self.app.push_screen_wait(
                    _Dialog(choice["path"], value=choice["body"])
                )
                if body:
                    await self._rpc("note_edit", id=choice["id"], body=body)
                return
            if cmd == "delete" and await self._confirm(choice["body"]):
                await self._rpc("note_delete", id=choice["id"])
                return
            if cmd != "send":
                return
            notes = [choice]
        elif choice == "file":
            notes = [n for n in notes if n["path"] == self.current.get("path")]
        if not notes or not result["targets"]:
            raise ValueError(_t("no_target"))
        agent = await self._choose(
            _t("target", count=len(notes)),
            [(x["id"], f"{x['agent']}  {x['mode']}  {x['id']}") for x in result["targets"]],
        )
        if agent:
            await self._rpc("send", agent_id=agent, ids=[n["id"] for n in notes])
            self._say(_t("sent", count=len(notes)))

    async def _commit(self, generate):
        while True:
            if generate:
                self.generating = True
                self._say(_t("generating"))
                try:
                    result = await self._rpc("generate")
                    self.draft, self.draft_tree = result["message"], result["tree"]
                finally:
                    self.generating = False
                    self._say("")
            message = await self.app.push_screen_wait(
                _Dialog(_t("commit_prompt"), value=self.draft, submit="commit")
            )
            if message is None:
                return
            if isinstance(message, tuple):
                action, self.draft = message
                self.drafts[self.wid] = (self.draft, self.draft_tree)
                if action == "again":
                    generate = True
                    continue
                return
            self.draft = message
            self.drafts[self.wid] = (message, self.draft_tree)
            await self._rpc("commit", message=message, tree=self.draft_tree)
            self.drafts.pop(self.wid, None)
            self.draft_tree = self.draft = ""
            self._say(_t("committed"))
            return

    async def _file_action(self, cmd):
        index = self.query_one(OptionList).highlighted
        if index is None or self.files[index] is not self.current or not self.preview:
            raise ValueError(_t("choose"))
        area = self.query_one(_Patch)
        headers = [i for i, line in enumerate(area.text.split("\n")) if HEADER.match(line)]
        cursor = area.cursor_location[0]
        data = dict(self.current, base=self.base, fingerprint=self.preview["fingerprint"])
        if cmd in ("previous", "next"):
            if headers:
                target = (
                    next((i for i in headers if i > cursor), headers[0])
                    if cmd == "next"
                    else next((i for i in reversed(headers) if i < cursor), headers[-1])
                )
                area.focus()
                area.move_cursor((target, 0), center=True)
            return False
        if cmd in ("line", "file"):
            if cmd == "line":
                if self.preview.get("binary") or self.preview.get("pages", 1) > 1:
                    # line numbers of a later page need the whole patch: note the file instead
                    raise ValueError(_t("invalid_range"))
                data.update(_range(area.text, area.selection))
                if self.preview.get("decoded"):
                    data["encoding"] = self.preview["encoding"]
            body = await self.app.push_screen_wait(_Dialog(_t(cmd) + "  " + data["path"]))
            if body:
                await self._rpc("note_add", body=body, **data)
            return bool(body)
        if cmd == "menu":
            choices = ["stage_all", "unstage_all", "discard_all", "encoding", "open_external"]
            if self.preview.get("pages", 1) > 1:
                choices += ["next_page", "previous_page"]
            if data["scope"] == "conflict":
                choices.append("remove")
            selected = await self._choose(_t("menu"), [(c, _t(c)) for c in choices])
            if not selected:
                return False
            if selected in ("next_page", "previous_page"):
                self.busy = False
                self._turn(1 if selected == "next_page" else -1)
                return False
            if selected == "encoding":
                names = ["auto", *self.preview.get("encodings", [])]
                picked = await self._choose(_t("encoding"), [(n, n) for n in names])
                if picked:
                    self.encoding = "" if picked == "auto" else picked
                    self.page = 0
                    self.busy = False
                    self._show(self.files.index(self.current), keep=True)
                return False
            if selected == "open_external":
                from pepo.tui.widgets.bot_home_board import open_in_browser

                target = Path(self.view.get("root", "")) / data["path"]
                self.run_worker(open_in_browser(self.app, target.as_uri()))
                return False
            cmd = selected.split("_")[0]
            if selected.endswith("_all"):
                scope = "staged" if cmd == "unstage" else "unstaged"
                data = dict(all=True, paths=[f["path"] for f in self.files if f["scope"] == scope])
        elif cmd == "hunk":
            # a hunk that began on the page before this one is still under the cursor
            local = sum(i <= cursor for i in headers) - 1
            hunk = self.preview.get("hunk_base", 0) + local
            if not self.preview.get("hunks") or hunk < 0:
                raise ValueError(_t("choose_hunk"))
            data["hunk"] = hunk
            choices = ["unstage"] if data["scope"] == "staged" else ["stage", "discard"]
            cmd = await self._choose(_t("hunk"), [(c, _t(c)) for c in choices])
            if not cmd:
                return False
        elif cmd == "change":
            cmd = {"unstaged": "stage", "staged": "unstage", "conflict": "resolve"}.get(
                data["scope"]
            )
            if not cmd:
                return False
        if cmd == "discard" and not data.get("all") and data["scope"] != "unstaged":
            raise ValueError(_t("unstaged_only"))
        if cmd in ("discard", "remove"):
            target = _t("discard_all") if data.get("all") else data["path"]
            if "hunk" in data:
                target += f" @@ {data['hunk'] + 1}"
            data.update(await self._rpc("discard_preview", **data))
            if not await self._confirm(_t("warning", target=target)):
                return False
            data["confirmed"] = True
        await self._rpc(cmd, **data)
        return True

    @work(group="commands")
    async def _perform(self, cmd):
        try:
            self._say("")
            self.pinned = False
            base = self.base
            if cmd == "compare" or (cmd == "change" and self.current.get("scope") == "branch"):
                base = await self.app.push_screen_wait(
                    _Dialog(_t("base"), value=base or self.default_base, single=True)
                )
                if base is None:
                    return
            elif cmd == "sync":
                # orca's sync rows (source-control-dropdown-item-types.ts:22-38); a paused
                # operation comes first because nothing else is safe until it is settled
                rows = []
                operation = self.view.get("operation")
                if operation:
                    rows += [("op_continue", _t("op_continue", operation=operation))]
                    rows += [("op_abort", _t("op_abort", operation=operation))]
                rows += [
                    (k, _t(k))
                    for k in ("fetch", "pull", "fast_forward", "sync", "push", "force_push")
                ]
                target = self.view.get("rebase_base")
                if target:
                    rows += [("rebase_base", _t("rebase_base", base=target))]
                    rows += [("refresh_base", _t("refresh_base", base=target))]
                rows += [("publish", _t("publish")), ("rename_branch", _t("rename_branch"))]
                action = await self._choose(_t("sync"), rows)
                if not action:
                    return
                params = {}
                if action == "rename_branch":
                    name = await self.app.push_screen_wait(
                        _Dialog(_t("rename_prompt"), value="", single=True)
                    )
                    if name is None:
                        return
                    params["name"] = name
                    self._say(_t("renaming"))
                    result = await self._rpc(action, **params)
                    await self._load(base)
                    self._say(_t("renamed", branch=result["branch"]))
                    return
                if action in ("force_push", "op_abort", "rebase_base"):
                    if not await self._confirm(_t("warn_" + action, operation=operation or "")):
                        return
                    params.update(confirmed=True, operation=operation or "")
                self._say(_t("running", action=dict(rows)[action]))
                if action == "publish":
                    remotes = (await self._rpc("remotes"))["remotes"]
                    if not remotes:
                        raise ValueError(_t("no_remote"))
                    remote = await self._choose(_t("publish"), [(r, r) for r in remotes])
                    if not remote:
                        return
                    params["remote"] = remote
                result = await self._rpc(action, **params)
                self.pinned = True
                await self._load(base)
                if result.get("conflict"):
                    self._say(_t("conflicted", operation=result.get("operation", "")))
                elif "status" in result:
                    self._say(_t("base_" + result["status"], **{"branch": "", **result}))
                else:
                    self._say((result.get("message") or _t("done")).split("\n")[0])
                return
            elif cmd == "notes":
                await self._notes()
            elif cmd in ("commit", "generate"):
                await self._commit(cmd == "generate")
            elif cmd != "refresh" and not await self._file_action(cmd):
                return
            await self._load(base)
        except Exception as e:
            self._say(str(e))
        finally:
            self.busy = False
