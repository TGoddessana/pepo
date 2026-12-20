"""A vertically stacked workspace board. Confirmation freezes the exact scan being reviewed.

Board: custom columns, a multi-card selection, combined filters and the Linear link
(docs/09). Cleanup: suggestions, ignore, archive, forced removal by typed name, the archived
list and the automatic run's report. A terminal has no drag: Space marks cards and Left /
Right moves every marked card, which is orca's multi-card drag
(tmp/orca/src/renderer/src/components/sidebar/workspace-board/selection/
use-workspace-kanban-selection.ts).
"""

from rich.text import Text
from textual.app import ComposeResult
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from pepo.tui.i18n import t
from pepo.tui.screens import board_icons
from pepo.tui.screens.local import _Prompt
from pepo.tui.screens.p4_common import watch_reconnect
from pepo.tui.screens.source import _Dialog

LANES = ("todo", "in-progress", "in-review", "completed")
_DEFAULT_ICONS = ("circle", "conductor-progress", "conductor-review", "conductor-done")
DEFAULT_COLUMNS = [
    dict(id=lane, label=t("p4." + lane), icon=icon)
    for lane, icon in zip(LANES, _DEFAULT_ICONS, strict=True)
]


def status_name(column) -> str:
    """A status as the board shows it: its icon's mark, then its name (v2.14)."""
    return f"{board_icons.mark(column.get('icon'))} {column['label']}"


def label(row, cleanup, marked, columns=None):
    names = {c["id"]: status_name(c) for c in columns or DEFAULT_COLUMNS}
    if cleanup:
        prefix = "[x]" if marked else "[ ]" if row.get("token") else " · "
        state = "keep" if row["reasons"] else "suggest" if row["suggested"] else "ready"
        info = [t("p4." + state), *(t("p4." + k) for k in row["reasons"])]
        if row.get("rule") and not row["reasons"]:
            info.append(t("p4.rule." + row["rule"]))
        if row.get("policy") == "project-off":
            info.append(t("p4.project_off"))
        elif row.get("policy") == "project-custom":
            info.append(t("p4.project_custom"))
        if row["merged"]:
            info.append(t("p4.merged"))
        if row.get("token"):
            archive = row.get("rule_action") == "archive"
            info.append(
                t("p4.archive_row" if archive else "p4.delete" if row["merged"] else "p4.retain")
            )
            if row["ignored"]:
                info.append(t("p4.ignored"))
        elif row.get("force_token"):
            info.append(t("p4.forceable"))
    else:
        prefix = "[x]" if marked else "*" if row["pinned"] else " "
        info = [names.get(row["lane"], row["lane"])]
        info.extend(f"{a['agent']} {a['list_status']}" for a in row["agents"])
        info.extend(f"{task['title'] or task['id']} {task['status']}" for task in row["tasks"])
        if pr := row.get("pr"):
            state = t("p4.draft") if pr.get("isDraft") else pr["state"]
            info.append(f"#{pr['number']} {state} {pr.get('checks', '')}")
        if row.get("linked_linear"):
            info.append(row["linked_linear"])
        if row.get("linked_issue"):
            info.append(t("p4.issue", number=row["linked_issue"]))
    result = Text(f"{prefix} {row['project']} / {row['name']}", style="bold")
    result.append("  " + row["branch"], style="dim")
    if row.get("comment"):
        result.append("  " + row["comment"], style="italic")
    result.append("\n    " + " · ".join(info), style="not bold")
    return result


class BoardScreen(ModalScreen):
    DEFAULT_CSS = """
    BoardScreen { background: $pane-main; padding: 0 1; }
    BoardScreen Static { height: auto; }
    BoardScreen #wb-title { text-style: bold; color: $section-title; }
    BoardScreen #wb-keys { background: $pane-bar; }
    BoardScreen OptionList { height: 1fr; border: none !important; background: $pane-main; }
    BoardScreen Input { height: 1; border: none; background: $pane-bar; }
    BoardScreen Input:focus { border: none; }
    """

    def __init__(self, cleanup=False):
        super().__init__()
        self.cleanup = cleanup
        self.manual = False
        self.by_project = False
        self.rows = []
        self.columns = list(DEFAULT_COLUMNS)
        self.marked = {}
        self.selected = set()  # board: the multi-card selection
        self.filters = {}  # active_only, hide_main, projects
        self.reviewing = ""  # "", "remove", "archive", "forget"
        self.results = False
        self.busy = False
        self.mode = "list"  # cleanup: list | archived | report

    def compose(self) -> ComposeResult:
        yield Static("", id="wb-title", markup=False)
        yield Input(placeholder=t("p4.search"), id="wb-filter")
        yield OptionList(id="wb-list")
        yield Static(t("p4.loading"), id="wb-message", markup=False)
        yield Static("", id="wb-keys", markup=False)

    def on_mount(self):
        self.options = self.query_one(OptionList)
        self.options.focus()
        self.refresh_rows()
        self.set_interval(8 if self.cleanup else 20, self.poll)
        self._off_reconnect = watch_reconnect(self, self._reconnected)

    def on_unmount(self):
        self._off_reconnect()

    def _reconnected(self):
        # the daemon came back: same screen, same filter, fresh rows
        self.busy = False
        if not self.reviewing and not self.results:
            self.refresh_rows()

    def poll(self):
        if self.is_current and not self.reviewing and not self.results and self.mode == "list":
            self.refresh_rows()

    def message(self, text):
        self.query_one("#wb-message", Static).update(text)

    def keys(self, text):
        self.query_one("#wb-keys", Static).update(text)

    async def call(self, command, **values):
        return await self.app.client.call("workspace.board", dict(action=command, **values))

    def refresh_rows(self, action=None, **params):
        if self.busy:
            return
        self.busy = True
        self.message(t("p4.loading"))
        self.run_worker(self.load_rows(action, params))

    def show_results(self, lines, hint="p4.finish"):
        self.results = True
        self.reviewing = ""
        self.marked.clear()
        self.options.clear_options()
        for line in lines:
            self.options.add_option(Text(line))
        if lines:
            self.options.highlighted = 0  # Enter needs a row to act on
        self.options.focus()
        self.message(t(hint))
        self.keys("")

    async def load_rows(self, action, params):
        try:
            if action:
                result = await self.call(action, **params)
                if action in ("remove", "archive"):
                    names = {r["id"]: r["path"] for r in self.rows}
                    lines = []
                    for item in result["results"]:
                        state = (
                            (
                                "archived"
                                if item.get("archived")
                                else "removed"
                                if item["deleted"]
                                else "kept"
                            )
                            if item["ok"]
                            else item["reason"]
                        )
                        lines.append(names.get(item["id"], item["id"]) + " · " + t("p4." + state))
                    self.show_results(lines)
                    return
                if action == "run":
                    self.show_results(self.report_lines(result))
                    return
                sync = result.get("sync") if isinstance(result, dict) else None
                if sync and (sync["updated"] or sync["failed"] or sync["messages"]):
                    self.note = self.sync_text(sync)
            if self.mode == "archived":
                self.rows = (await self.call("archived"))["rows"]
                self.paint_archived()
                return
            if self.mode == "report":
                report = await self.call("report")
                lines = []
                for run in report["runs"]:
                    lines += self.report_lines(run)
                self.show_results(lines or [t("p4.no_runs")], "p4.report_hint")
                self.mode = "list"
                return
            listing = await self.call(
                "scan" if self.cleanup else "list", manual=self.manual, filters=self.filters
            )
            self.rows = listing["rows"]
            self.columns = listing.get("columns") or self.columns
            if not self.filters.get("projects"):
                self.all_projects = list(
                    dict.fromkeys(r["project_id"] for r in self.rows if r.get("project_id"))
                )
            self.marked = {
                row["id"]: row["token"]
                for row in self.rows
                if row.get("token") and self.marked.get(row["id"]) == row["token"]
            }
            self.selected &= {row["id"] for row in self.rows}
            self.paint_rows()
        except Exception as exc:
            if self.is_mounted:
                self.message(t("p4.retry", error=str(exc)))
        finally:
            self.busy = False

    @staticmethod
    def sync_text(sync):
        parts = [t("p4.sync_result", **{k: sync[k] for k in ("updated", "skipped", "failed")})]
        for item in sync["messages"]:
            parts.append(t("p4.sync." + item["kind"], **{"status": "", "issue": "", **item}))
        return "  ".join(parts)

    @staticmethod
    def report_lines(run):
        counts = run["counts"]
        lines = [
            t(
                "p4.run_line",
                trigger=t("p4.trigger." + run["trigger"]),
                removed=counts["removed"],
                archived=counts["archived"],
                kept=counts["kept"],
                failed=counts["failed"],
            )
        ]
        for row in run["rows"]:
            if row["outcome"] == "kept" and not row.get("kept_on_recheck"):
                continue
            detail = row.get("error") or (
                t("p4." + row["keep"]) if row.get("keep") else t("p4.rule." + row["reason"])
            )
            lines.append(
                f"  {t('p4.outcome.' + row['outcome'])} · {row['project']} / {row['name']} · {detail}"
            )
        return lines

    def chosen(self):
        index = self.options.highlighted
        if index is not None:
            wid = self.options.get_option_at_index(index).id
            return next((r for r in self.rows if r["id"] == wid), None)

    def targets(self):
        """The marked cards, else the highlighted one."""
        if self.selected:
            return [r for r in self.rows if r["id"] in self.selected]
        row = self.chosen()
        return [row] if row else []

    def paint_archived(self):
        self.options.clear_options()
        for row in self.rows:
            text = Text(f"  {row['project']} / {row['name']}", style="bold")
            text.append("  " + row["branch"], style="dim")
            text.append("\n    " + row["path"], style="not bold")
            self.options.add_option(Option(text, id=row["id"]))
        if self.rows:
            self.options.highlighted = 0
        self.query_one("#wb-title", Static).update(t("p4.archived_title"))
        self.keys(t("p4.archived_keys"))
        self.message("" if self.rows else t("p4.none"))

    def paint_rows(self):
        selected = self.chosen()
        self.options.clear_options()
        query = self.query_one(Input).value.casefold().split()
        rows = self.rows
        order = [c["id"] for c in self.columns]
        names = {c["id"]: status_name(c) for c in self.columns}
        if self.by_project:
            rows = sorted(rows, key=lambda r: r["project"].casefold())
        self.visible_ids = set()
        last = None
        for row in rows:
            wid = row["id"]
            marked = wid in self.marked if self.cleanup else wid in self.selected
            text = label(row, self.cleanup, marked, self.columns)
            if not all(word in text.plain.casefold() for word in query):
                continue
            group = row["project"] if self.by_project else names.get(row["lane"], row["lane"])
            if last != group and not self.cleanup:
                self.options.add_option(Option(Text(group, style="bold underline"), disabled=True))
                last = group
            self.visible_ids.add(wid)
            self.options.add_option(Option(text, id=wid))
            if selected and selected["id"] == wid:
                self.options.highlighted = self.options.option_count - 1
        if self.options.option_count and not self.chosen():
            self.options.highlighted = 0 if self.cleanup else 1
        title = t("p4.cleanup" if self.cleanup else "p4.board")
        if not self.cleanup:
            title += (
                "   "
                + t("p4.manual" if self.manual else "p4.activity")
                + " · "
                + t("p4.by_project" if self.by_project else "p4.by_lane")
            )
            flags = [
                t("p4.filter." + key)
                for key in ("active_only", "hide_main")
                if self.filters.get(key)
            ]
            if self.filters.get("projects"):
                shown = next(
                    (
                        r["project"]
                        for r in self.rows
                        if r.get("project_id") in self.filters["projects"]
                    ),
                    "",
                )
                flags.append(t("p4.filter.project", project=shown))
            if flags:
                title += "   " + " · ".join(flags)
            # every column is named even when empty, so a new status is visible at once
            empty = [names[c] for c in order if not any(r["lane"] == c for r in self.rows)]
            if empty and len(order) != len(LANES):
                title += "   " + t("p4.empty_columns", names=", ".join(empty))
        self.query_one("#wb-title", Static).update(title)
        self.keys(t("p4.cleanup_keys" if self.cleanup else "p4.board_keys"))
        note = getattr(self, "note", "")
        self.note = ""
        self.message(
            note
            or (
                t("p4.none")
                if not self.options.option_count
                else t("p4.selected", count=len(self.marked if self.cleanup else self.selected))
                if self.cleanup or self.selected
                else ""
            )
        )

    def on_input_changed(self):
        if (
            hasattr(self, "options")
            and not self.reviewing
            and not self.results
            and self.mode == "list"
        ):
            self.paint_rows()

    def on_input_submitted(self):
        self.options.focus()

    def on_option_list_option_selected(self):
        if self.busy or self.reviewing:
            return
        if self.results:
            self.results = False
            self.refresh_rows()
        elif self.mode == "archived":
            return
        elif row := self.chosen():
            if self.cleanup:
                self.toggle(row)
            else:
                self.dismiss()
                self.app.run_worker(self.app.open_worktree(row["id"]))

    def toggle(self, row):
        if row.get("token"):
            if self.marked.pop(row["id"], None) is None:
                self.marked[row["id"]] = row["token"]
            self.paint_rows()

    def review(self, kind):
        """Freeze the selection and ask once: what is listed is exactly what will go."""
        if not self.marked:
            self.message(t("p4.no_selection"))
            return
        self.reviewing = kind
        self.options.clear_options()
        for r in self.rows:
            if r["id"] in self.marked:
                text = label(r, True, True, self.columns)
                text.append("\n    " + r["path"])
                self.options.add_option(Option(text, id=r["id"]))
        self.message(t("p4.confirm" if kind == "remove" else "p4.confirm_archive"))
        self.keys("")

    def ask(self, title, value, done, confirm=False):
        self.app.push_screen(_Prompt(title, value, confirm), done)

    def column_menu(self, row):
        """Statuses: add, rename, remove, move. orca's "Statuses" list in Board settings
        (WorkspaceKanbanSettingsMenu.tsx:114-211)."""
        current = row["lane"] if row else self.columns[0]["id"]
        name = next((c["label"] for c in self.columns if c["id"] == current), current)
        index = [c["id"] for c in self.columns].index(current) if row else 0
        items = [
            ("add", t("p4.column_add")),
            ("rename", t("p4.column_rename", name=name)),
            ("icon", t("p4.column_icon", name=name)),
            ("left", t("p4.column_left", name=name)),
            ("right", t("p4.column_right", name=name)),
            ("remove", t("p4.column_remove", name=name)),
        ]

        def picked(choice):
            if choice == "add":
                self.ask(
                    t("p4.column_add_prompt"),
                    "",
                    lambda v: v and self.refresh_rows("column_add", label=v),
                )
            elif choice == "rename":
                self.ask(
                    t("p4.column_rename_prompt", name=name),
                    name,
                    lambda v: v and self.refresh_rows("column_rename", lane=current, label=v),
                )
            elif choice == "icon":
                # orca's icon picker (WorkspaceStatusAppearancePopover.tsx), as a list
                self.app.push_screen(
                    _Dialog(
                        t("p4.column_icon_title", name=name),
                        board_icons.choices(list(board_icons.MARKS)),
                    ),
                    lambda icon: (
                        icon
                        and self.refresh_rows("column_icon", lane=current, filters={"icon": icon})
                    ),
                )
            elif choice in ("left", "right"):
                self.refresh_rows(
                    "column_move", lane=current, position=index + (1 if choice == "right" else -1)
                )
            elif choice == "remove":
                self.ask(
                    t("p4.column_remove_prompt", name=name),
                    "",
                    lambda v: v == "yes" and self.refresh_rows("column_remove", lane=current),
                    confirm=True,
                )

        self.app.push_screen(_Dialog(t("p4.columns"), items), picked)

    def on_key(self, event):
        key = event.key
        if key == "escape":
            event.stop()
            if self.query_one(Input).has_focus:
                self.options.focus()
            elif self.reviewing and not self.busy:
                self.reviewing = ""
                self.paint_archived() if self.mode == "archived" else self.paint_rows()
            elif self.mode != "list" and not self.busy:
                self.mode = "list"
                self.results = False
                self.refresh_rows()
            elif self.selected and not self.cleanup:
                self.selected.clear()
                self.paint_rows()
            elif not (self.reviewing and self.busy):
                self.dismiss()
            return
        if self.query_one(Input).has_focus or self.busy or self.results:
            return
        if self.reviewing:
            if key == "y":
                if self.reviewing == "forget":
                    self.refresh_rows("remove", confirmed=dict(self.marked))
                else:
                    self.refresh_rows(self.reviewing, confirmed=dict(self.marked))
            return
        row = self.chosen()
        if self.mode == "archived":
            if key == "u" and row:
                self.refresh_rows("unarchive", worktree_id=row["id"])
            elif key == "x" and row:
                self.marked = {row["id"]: "archived"}
                self.reviewing = "forget"
                self.message(t("p4.confirm_forget", name=row["name"]))
                self.keys("")
            elif key == "r":
                self.refresh_rows()
            return
        if key == "slash":
            self.query_one(Input).focus()
        elif key == "r":
            self.refresh_rows()
        elif self.cleanup:
            self.cleanup_key(key, row)
        else:
            self.board_key(key, row)

    def cleanup_key(self, key, row):
        if key == "space" and row:
            self.toggle(row)
        elif key == "a":
            self.marked = {
                r["id"]: r["token"]
                for r in self.rows
                if r["suggested"] and r["id"] in self.visible_ids
            }
            self.paint_rows()
        elif key == "x":
            self.review("remove")
        elif key == "A":
            self.review("archive")
        elif key == "i" and row:
            dismissed = "dismissed" in row["reasons"]
            self.refresh_rows("undismiss" if dismissed else "dismiss", ids=[row["id"]])
        elif key == "f" and row:
            if not row.get("force_token"):
                self.message(t("p4.no_force"))
                return
            lost = ", ".join(t("p4." + k) for k in row["reasons"])

            def typed(value):
                if value is not None:
                    self.refresh_rows(
                        "remove",
                        confirmed={row["id"]: row["force_token"]},
                        force={row["id"]: value},
                    )

            self.ask(t("p4.force_prompt", name=row["name"], lost=lost, path=row["path"]), "", typed)
        elif key == "v":
            self.mode = "archived"
            self.refresh_rows()
        elif key == "t":
            self.mode = "report"
            self.refresh_rows()
        elif key == "R":
            self.message(t("p4.running_rules"))
            self.refresh_rows("run")

    def board_key(self, key, row):
        order = [c["id"] for c in self.columns]
        if key == "g":
            self.by_project = not self.by_project
            self.paint_rows()
        elif key == "s":
            self.manual = not self.manual
            self.refresh_rows()
        elif key in ("a", "h"):
            name = "active_only" if key == "a" else "hide_main"
            self.filters[name] = not self.filters.get(name)
            self.refresh_rows()
        elif key == "f":
            # project filter: all, then each project in turn
            projects = getattr(self, "all_projects", [])
            current = (self.filters.get("projects") or [None])[0]
            index = projects.index(current) + 1 if current in projects else 0
            if index < len(projects):
                self.filters["projects"] = [projects[index]]
            else:
                self.filters.pop("projects", None)
            self.refresh_rows()
        elif key == "c":
            self.column_menu(row)
        elif key == "y":
            self.refresh_rows("sync")
        elif row:
            ids = [r["id"] for r in self.targets()]
            if key == "space":
                self.selected ^= {row["id"]}
                self.paint_rows()
            elif key in ("left", "right") and row["lane"] in order:
                lane = order[
                    (order.index(row["lane"]) + (1 if key == "right" else -1)) % len(order)
                ]
                self.refresh_rows("move", ids=ids, lane=lane)
            elif key in ("p", "m"):
                if key == "m":
                    self.manual = True
                self.refresh_rows("pin" if key == "p" else "raise", ids=ids)
            elif key == "l":
                self.ask(
                    t("p4.link_prompt", name=row["name"]),
                    row.get("linked_linear") or "",
                    lambda v: (
                        v is not None
                        and self.refresh_rows("link", worktree_id=row["id"], issue=v.strip())
                    ),
                )
