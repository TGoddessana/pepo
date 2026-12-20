"""GitHub PR and check detail, scoped to the worktree selected when opened."""

import asyncio
import webbrowser
from urllib.parse import urlsplit

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import HorizontalScroll, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Select, Static, TextArea

from pepo.tui.i18n import t
from pepo.tui.screens.p4_common import watch_reconnect

NAV = "view diff filelist threads checks browser refresh"
TOOLS = (
    "new edit comment approve request reviewer unrequest disable inline reply close reopen ready"
    " draft merge squash rebase logs open failed rerun fix"
    # v2.11 (docs/09): the rest of orca's pull request page
    " viewed unviewed label unlabel assign unassign react resolve unresolve issue target copy"
)
FORM = "generate cancel create save submit confirm back"
REACTIONS = ("+1", "-1", "laugh", "hooray", "confused", "heart", "rocket", "eyes")
# a button or form -> the daemon action it sends, with what makes it the "off" twin
ALIASES = {
    "label": ("label", {"on": True}),
    "unlabel": ("label", {"on": False}),
    "assign": ("assign", {"on": True}),
    "unassign": ("assign", {"on": False}),
    "viewed": ("viewed", {"viewed": True}),
    "unviewed": ("viewed", {"viewed": False}),
    "issue": ("link_issue", {}),
    "filelist": ("files", {}),
    "target": ("push_target", {"apply": True}),
}
NAMED = {"label": "labels", "unlabel": "labels", "assign": "assignees", "unassign": "assignees"}


class _CommentBox(TextArea):
    """The comment box. Tab with the caret in an `@name` offers the people who can be mentioned
    (orca's suggestion list, pull-request-page/mentions/textarea.tsx:144-170); anywhere else Tab
    moves on to the next field as before."""

    async def _on_key(self, event) -> None:
        if event.key == "tab":
            at = self.screen._mention()
            if at is not None:
                event.prevent_default()
                event.stop()
                self.screen.run_worker(
                    self.screen.pick_mention(*at), exclusive=True, group="mention"
                )
                return
        await super()._on_key(event)


def label(key, **values):
    return t("review." + key, **values)


def conversation(pr):
    author = pr.get("author") or {}
    parts = [
        f"@{author.get('login', '?')}   {pr.get('updatedAt', '')}   +{pr.get('additions', 0)} -{pr.get('deletions', 0)}",
        pr.get("url", ""),
        pr.get("body", ""),
    ]
    for key, name in (
        ("labels", "labels"),
        ("assignees", "assignees"),
        ("reviewRequests", "reviewers"),
    ):
        names = [r.get("login") or r.get("name") or r.get("slug") or "?" for r in pr.get(key, [])]
        if names:
            parts.append(label(name) + " · " + ", ".join(names))
    items = pr.get("comments", []) + pr.get("reviews", [])
    for item in sorted(items, key=lambda x: x.get("submittedAt") or x.get("createdAt") or ""):
        login = (item.get("author") or {}).get("login", "?")
        parts.append(
            f"@{login}   {item.get('state', '')}   {item.get('submittedAt') or item.get('createdAt', '')}\n{item.get('body', '')}"
        )
    parts.append(
        label("files")
        + "\n"
        + "\n".join(
            f"+{f['additions']} -{f['deletions']}  {f['path']}" for f in pr.get("files", [])
        )
    )
    return "\n\n".join(parts)


class ReviewScreen(ModalScreen):
    DEFAULT_CSS = """
    ReviewScreen {background:$surface;}
    ReviewScreen > Vertical {width:100%;height:100%;padding:1 2;background:$surface;}
    ReviewScreen #heading {height:2;text-style:bold;}
    ReviewScreen HorizontalScroll {height:2;scrollbar-size:1 1;}
    ReviewScreen Button {height:1;min-width:5;width:auto;border:none !important;margin-right:1;padding:0 1;}
    ReviewScreen Input,ReviewScreen SelectCurrent {height:1;border:none !important;padding:0 1;}
    ReviewScreen Select {height:1;}
    ReviewScreen Checkbox {height:1;border:none;padding:0 1;}
    ReviewScreen TextArea {height:1fr;min-height:2;border:none !important;}
    ReviewScreen #status {height:auto;max-height:3;color:$warning;}
    ReviewScreen #footer {height:1;color:$text-muted;}
    """
    BINDINGS = [
        Binding("escape", "back", show=False),
        Binding("ctrl+s", "submit", priority=True, show=False),
    ]

    def __init__(self, worktree_id: str, checks: bool = False):
        super().__init__()
        self.wid = worktree_id
        self.tab = "checks" if checks else "view"
        self.mode = ""
        self.busy = ""
        self.state = {}
        self.pr = {}
        self.cancelled = False
        self.draft = {}  # a new pull request's fields, kept across a detour (linking an issue)
        self.generated = False
        self._mentions = None  # who can be @mentioned here, asked once (v2.14)

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("", id="heading", markup=False)
            with HorizontalScroll(id="nav"):
                for key in NAV.split():
                    yield Button(label(key), id=key, compact=True)
            yield Select([], prompt=label("check"), id="check")
            yield Select([], prompt=label("agent"), id="agent")
            yield Select([], prompt=label("file"), id="file")
            yield TextArea(read_only=True, id="output", tab_behavior="focus")
            with HorizontalScroll(id="tools"):
                for key in TOOLS.split():
                    yield Button(label(key), id=key, compact=True)
            yield Select([], prompt=label("base"), id="bases")
            yield Select([], prompt=label("remote"), id="remote")
            for key in ("base", "title", "path", "line", "parent", "login", "name", "number"):
                yield Input(placeholder=label(key), id=key)
            yield Select([(r, r) for r in REACTIONS], value="+1", allow_blank=False, id="reaction")
            yield Select(
                [("RIGHT", "RIGHT"), ("LEFT", "LEFT")], value="RIGHT", allow_blank=False, id="side"
            )
            yield Checkbox(label("draft"), id="is_draft")
            yield Checkbox(label("auto"), id="auto")
            yield _CommentBox(id="body", placeholder=label("body"), tab_behavior="focus")
            yield Static("", id="status", markup=False)
            with HorizontalScroll(id="form"):
                for key in FORM.split():
                    yield Button(label(key), id=key, compact=True)
            yield Static(label("exit"), id="footer")

    def w(self, key):
        return self.query_one("#" + key)

    def on_mount(self):
        self.show("heading status footer nav refresh")
        self.start("view")
        self.set_interval(30, self.poll)
        self._off_reconnect = watch_reconnect(self, self._reconnected)

    def on_unmount(self):
        self._off_reconnect()

    def _reconnected(self):
        """The daemon came back (docs/09): same tab; a form being filled in is left alone."""
        self.busy = ""
        if not self.mode:
            self.start("view", quiet=True)

    def poll(self):
        if (
            self.is_current
            and not self.mode
            and not self.busy
            and self.tab in {"checks", "view"}
            and self.pr
        ):
            self.start("view", quiet=True)

    def show(self, keys):
        visible = set(keys.split()) | {"heading", "status", "footer"}
        for item in self.query("Vertical > *, Button"):
            if item.id:
                item.display = item.id in visible

    async def rpc(self, action, data):
        if action == "view" and self.tab == "checks":
            action = "checks"
        return await asyncio.shield(
            self.app.client.call(
                "workspace.review", dict(worktree_id=self.wid, action=action, data=data)
            )
        )

    # ------------------------------------------------------------------ @mentions (v2.14)

    def _mention(self):
        """(the text area, the index of the `@`, what is typed after it) when the caret of the
        comment box sits in a mention, else None (pepo.workspace.mentions.find_query)."""
        from pepo.workspace import mentions

        body = self.w("body")
        if self.focused is not body or not body.display:
            return None
        row, col = body.cursor_location
        lines = body.text.split("\n")
        caret = sum(len(line) + 1 for line in lines[:row]) + col
        found = mentions.find_query(body.text, caret)
        return (body, caret, *found) if found else None

    async def pick_mention(self, body, caret, at, query):
        from pepo.workspace import mentions

        if self._mentions is None:
            try:
                ref = {k: self.pr.get(k) for k in ("url", "headRefOid")}
                self._mentions = (await self.rpc("mentions", ref))["options"]
            except Exception as e:  # the comment can still be typed by hand
                self.w("status").update(str(getattr(e, "message", e)))
                return
        found = mentions.filter_options(self._mentions, query)
        if not found:
            self.w("status").update(t("p4.mention_none", query=query))
            return

        def insert(index):
            if index is None:
                return
            login = found[int(index)]["login"]
            text, new_caret = mentions.insert(body.text, caret, at, login)
            body.load_text(text)
            before = text[:new_caret].split("\n")
            body.move_cursor((len(before) - 1, len(before[-1])))
            body.focus()

        if len(found) == 1:
            insert(0)
            return
        rows = [
            (
                str(i),
                "@"
                + o["login"]
                + (f"  {o['name']}" if o.get("name") else "")
                + "  "
                + t("review.mention_" + o["source"]),
            )
            for i, o in enumerate(found)
        ]
        from pepo.tui.screens.source import _Dialog

        self.app.push_screen(_Dialog(t("p4.mention_title"), rows), insert)

    def start(self, action, quiet=False):
        if not self.busy:
            self.busy = action
            if not quiet:
                self.w("status").update(label("loading"))
            self.run_worker(self.perform(action, quiet))

    def options(self, key, opts):
        sel = self.w(key)
        value = sel.value
        sel.set_options(opts)
        if opts:
            sel.value = value if value in {v for _, v in opts} else opts[0][1]

    def output(self, text):
        if self.w("output").text != text:
            self.w("output").load_text(text)

    def display_tab(self):
        self.mode = ""
        if not self.pr:
            self.form("new")
            return
        p = self.pr
        if p.get("branch_only"):
            self.w("heading").update(
                f"{self.state['branch']} · {p['headRefOid'][:10]} · {p['checks']}"
            )
        else:
            extras = ""
            if stack := p.get("stack"):
                extras += "   " + label("stack", **stack)
            if self.state.get("issue"):
                extras += "   " + label("linked", number=self.state["issue"])
            self.w("heading").update(
                f"#{p['number']}  {p['title']}  ·  {p['state']} {'DRAFT' if p['isDraft'] else ''}\n{p['headRefName']} -> {p['baseRefName']}   {p.get('reviewDecision') or ''}   {p.get('mergeStateStatus') or p['mergeable']}   {p['checks']}{extras}"
            )
        keys = f"nav {NAV} tools output "
        if p.get("branch_only"):
            keys = "nav browser refresh tools output "
        for k in NAV.split():
            self.w(k).variant = "primary" if self.tab == k else "default"
        if self.tab == "checks":
            rows = p["rows"]
            text = "\n".join(f"{r['result']:16} {r['workflow']}  {r['name']}" for r in rows)
            self.output(text or label("none"))
            if rows:
                self.options(
                    "check",
                    [
                        (Text(f"{r['result']} · {r['name']}"), r["url"] + "\n" + r["name"])
                        for r in rows
                    ],
                )
                self.options(
                    "agent",
                    [(Text(f"{a['agent']} · {a['id']}"), a["id"]) for a in self.state["targets"]],
                )
                keys += "check logs open"
                if any("/actions/runs/" in row["url"] for row in rows):
                    keys += " rerun"
                    if any(
                        row["state"] == "failure" and "/actions/runs/" in row["url"] for row in rows
                    ):
                        keys += " failed"
                if self.state["targets"] and any(row["state"] == "failure" for row in rows):
                    keys += " agent fix"
        elif self.tab == "view":
            self.output(conversation(p))
            keys += "edit comment react issue copy "
            if p["state"] == "OPEN":
                keys += "approve request reviewer close label unlabel assign unassign target "
                if p.get("reviewRequests"):
                    keys += "unrequest "
                if p.get("autoMergeRequest"):
                    keys += "disable "
                keys += "ready" if p["isDraft"] else "draft merge squash rebase"
            elif "bases" in self.state:
                keys += "new " + ("reopen" if p["state"] == "CLOSED" else "")
        elif self.tab == "filelist":
            keys += "file viewed unviewed"
        else:
            keys += "inline" if self.tab == "diff" else "reply resolve unresolve react"
        self.show(keys)

    def form(self, key):
        if self.mode == "new" and key == "issue":
            # linking an issue from a draft: the draft is put back when the form returns
            self.draft = {k: self.w(k).value for k in ("title", "base")}
            self.draft["body"] = self.w("body").text
        self.mode = key
        keys = "form back "
        self.w("body").text = ""
        self.w("auto").value = False
        if key in ("new", "edit"):
            values = self.state if key == "new" else self.pr
            self.w("title").value = values["title"]
            self.w("body").text = values.get("body") or ""
            keys += "title body "
            if key == "new":
                heading = f"{label('new')}   ·   {values['branch']}"
                if values.get("issue"):
                    heading += "   " + label("linked", number=values["issue"])
                self.w("heading").update(heading)
                self.w("bases").set_options([(Text(x), x) for x in values["bases"]])
                self.w("base").value = values["base"]
                self.w("status").update(label("unsaved"))
                keys += "bases base is_draft generate create issue"
                remotes = values.get("remotes") or []
                if len(remotes) > 1:
                    # a fork: choose which remote the branch is pushed to
                    self.w("remote").set_options([(Text(x), x) for x in remotes])
                    self.w("remote").value = values.get("remote") or remotes[0]
                    keys += " remote"
                self.w("is_draft").value = bool(values.get("draft"))
                self.new_keys = keys  # shown again after a generation ends
                if self.draft:
                    self.w("title").value = self.draft["title"]
                    self.w("base").value = self.draft["base"]
                    self.w("body").text = self.draft["body"]
                    self.draft = {}
                elif values.get("generate_on_open") and not self.generated:
                    self.generated = True
                    self.show(keys)
                    self.call_after_refresh(lambda: self.start("generate"))
                    return
            else:
                keys += "save"
        elif key in ("comment", "request", "approve", "inline", "reply"):
            keys += "body submit "
            if key == "inline":
                keys += "output path line side"
            if key == "reply":
                keys += "output parent"
        elif key in ("reviewer", "unrequest"):
            keys += "login submit"
        elif key in NAMED:
            # the list of what exists is read into the output while the name is typed
            self.w("name").value = ""
            self.w("status").update(label("pick_" + NAMED[key]))
            keys += "output name submit"
        elif key == "react":
            keys += "output parent reaction submit"
            self.w("status").update(label("react_hint"))
        elif key in ("resolve", "unresolve"):
            keys += "output parent submit"
        elif key == "issue":
            self.w("number").value = str(self.state.get("issue") or "")
            self.w("status").update(label("issue_hint"))
            keys += "number submit"
        elif key == "target":
            keys += "output confirm"
            self.w("status").update(label("target_hint"))
        else:
            keys += "output confirm "
            if key in ("merge", "squash", "rebase"):
                keys += "auto"
            text = label("confirm_text", action=label(key), item=self.pr["url"])
            if key == "fix":
                text += f"   {self.w('check').value} -> {self.w('agent').value}"
            self.w("status").update(text)
        self.show(keys)
        for field in ("title", "path", "name", "number", "parent", "login", "body", "back"):
            if self.w(field).display:
                self.w(field).focus()
                break

    def on_select_changed(self, event: Select.Changed):
        if event.select.id == "bases" and event.value != Select.NULL:
            self.w("base").value = str(event.value)

    def action_back(self):
        if self.busy == "generate":
            if not self.cancelled:
                self.cancelled = True
                self.run_worker(self.rpc("cancel", {}), exit_on_error=False)
        elif self.busy in ("view", "diff", "threads", "logs"):
            self.dismiss()
        elif not self.busy:
            if self.mode and self.pr:
                self.w("status").update("")
                self.display_tab()
            else:
                self.dismiss()

    def action_submit(self):
        if self.mode and self.mode != "logs":
            self.start({"new": "create"}.get(self.mode, self.mode))

    def on_button_pressed(self, event: Button.Pressed):
        key = event.button.id
        if key in ("back", "cancel"):
            self.action_back()
        elif self.busy:
            return
        elif key in ("submit", "confirm", "save", "create"):
            self.action_submit()
        elif key in ("view", "checks"):
            self.tab = key
            if key == "view" and "title" not in self.state and self.pr.get("state") != "OPEN":
                self.start("view")
            else:
                self.display_tab()
        elif key in (
            "diff",
            "threads",
            "filelist",
            "logs",
            "generate",
            "browser",
            "open",
            "refresh",
        ):
            if key == "refresh" and self.tab in {"diff", "threads", "filelist"}:
                self.tab = "view"
            self.start("view" if key == "refresh" else key)
        elif key in ("viewed", "unviewed"):
            self.start(key)
        elif key == "copy":
            self.app.copy_to_clipboard(self.pr.get("url", ""))
            self.w("status").update(label("copied", url=self.pr.get("url", "")))
        elif key == "target":
            self.form(key)
            self.start("push_target", quiet=True)
        else:
            self.form(key)
            if key in NAMED:
                self.start(NAMED[key], quiet=True)

    def data(self):
        data = {k: self.pr.get(k) for k in ("url", "headRefOid")}
        data.update({k: self.w(k).value for k in ("base", "title", "path", "line", "side", "auto")})
        data.update(
            branch=self.state.get("branch"),
            head=self.state.get("head"),
            body=self.w("body").text,
            draft=self.w("is_draft").value,
            reply=self.w("parent").value,
            reviewer=self.w("login").value,
            name=self.w("name").value.strip(),
            number=self.w("number").value.strip(),
            content=self.w("reaction").value,
        )
        if self.w("remote").value != Select.NULL and self.w("remote").display:
            data["remote"] = self.w("remote").value
        if (
            self.mode in ("", "logs")
            and self.tab == "filelist"
            and self.w("file").value != Select.NULL
        ):
            data["path"] = self.w("file").value
        if self.w("check").value != Select.NULL:
            data["check_url"], data["name"] = self.w("check").value.split("\n", 1)
        if self.w("agent").value != Select.NULL:
            data["agent_id"] = self.w("agent").value
        return data

    async def perform(self, action, quiet):
        status = self.w("status")
        try:
            data = self.data()
            if action in ("logs", "open", "fix") and "name" not in data:
                raise ValueError(label("choose"))
            if action == "fix" and "agent_id" not in data:
                raise ValueError(label("no_agent"))
            if action in ("browser", "open"):
                url = data["url" if action == "browser" else "check_url"]
                if urlsplit(url).scheme != "https" or not urlsplit(url).hostname:
                    raise ValueError(label("invalid"))
                await asyncio.to_thread(webbrowser.open, url)
                status.update("")
                return
            if action == "generate":
                self.show("bases base title body is_draft form cancel")
                for key in ("bases", "base", "title", "body"):
                    self.w(key).disabled = True
            verb, extra = ALIASES.get(action, (action, {}))
            if action in ("viewed", "unviewed") and "path" not in data:
                raise ValueError(label("choose_file"))
            result = await self.rpc(verb, data | extra)
            if not quiet:
                status.update("")
            if action in ("labels", "assignees"):
                current = {
                    x.get("name") or x.get("login")
                    for x in self.pr.get("labels" if action == "labels" else "assignees", [])
                }
                names = [x["name"] if isinstance(x, dict) else x for x in result[action]]
                self.output(
                    "\n".join(("[x] " if n in current else "[ ] ") + n for n in names)
                    or label("none")
                )
                return
            if action == "push_target":
                self.output(
                    label(
                        "target_same" if result["same_repo"] else "target_fork",
                        **{**result, "edits": label(f"edits_{result['maintainer_can_modify']}")},
                    )
                )
                return
            if action in ("filelist", "viewed", "unviewed"):
                if action != "filelist":
                    result = await self.rpc("files", data)
                self.tab = "filelist"
                self.display_tab()
                rows = result["files"]
                self.output(
                    "\n".join(
                        f"[{'x' if f['viewed'] else '!' if f['dismissed'] else ' '}]"
                        f" +{f['additions']} -{f['deletions']}  {f['path']}"
                        for f in rows
                    )
                    or label("none")
                )
                self.options("file", [(Text(f["path"]), f["path"]) for f in rows])
                status.update(label("viewed_count", viewed=result["viewed"], total=len(rows)))
                return
            if action == "generate":
                if not self.cancelled:
                    self.w("title").value = result["title"]
                    self.w("body").text = result["body"]
            elif action in ("diff", "threads"):
                self.tab = action
                self.display_tab()
                if action == "diff":
                    self.output(result["diff"])
                    if result["truncated"]:
                        status.update(label("truncated"))
                else:
                    self.output(
                        "\n\n".join(
                            f"#{r['id']}  {r['path']}:{r['line']} {r['side']}  @{r['author']}  reply {r['in_reply_to_id'] or ''}"
                            + ("  " + label("resolved") if r.get("resolved") else "")
                            + f"\n{r['body']}"
                            for r in result["threads"]
                        )
                        or label("empty")
                    )
            elif action == "logs":
                self.mode = "logs"
                self.show("output form back")
                steps = "\n".join(
                    f"{s.get('conclusion') or s.get('status')}   {s['name']}"
                    for s in result["steps"]
                )
                self.output(
                    f"{data['name']}\n{data['check_url']}\n{steps}\n\n{result['logs'] or label('no_logs')}"
                )
            else:
                if action != "view":
                    self.mode = ""
                    self.show("nav refresh")
                    status.update(
                        label("existing", url=result["existing"])
                        if "existing" in result
                        else label("created", url=result["url"])
                        if "url" in result
                        else label("stack_merged", **result["stack"])
                        if result.get("stack")
                        else label("issue_linked", **result["issue"])
                        if result.get("issue")
                        else label("done")
                    )
                    if (
                        action == "create"
                        and "url" in result
                        and self.state.get("open_after_create")
                    ):
                        # orca prCreationDefaults.openAfterCreate
                        await asyncio.to_thread(webbrowser.open, result["url"])
                    result = await self.rpc("view", {})
                    if self.tab in ("threads", "diff", "filelist"):
                        self.tab = "view"
                if quiet and result == self.state:
                    return
                if action == "view" and self.tab == "checks" and not result.get("pr"):
                    self.output(label("none"))
                self.state = result
                self.pr = result["pr"]
                self.display_tab()
        except Exception as e:
            status.update(str(e))
        finally:
            if action == "generate":
                for key in ("bases", "base", "title", "body"):
                    self.w(key).disabled = False
                self.show(
                    getattr(self, "new_keys", "")
                    or "bases base title body is_draft form generate create back"
                )
                if self.cancelled:
                    status.update(label("cancelled"))
                self.cancelled = False
            self.busy = ""
