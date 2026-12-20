"""Agent Session History (docs/11 section 3): the agents' past sessions, search as you type, the
transcript, resume. orca shows this in its right sidebar (AiVault panel: search box, scope and
agent filters, session rows with title, agent, project and time, "Resume"; tmp/orca/src/renderer/
src/components/right-sidebar/ai-vault/); pepo opens it as a page from the palette.

Typing searches inside sessions when the index is on (sessions.search); with it off, and with an
empty box, it is the list narrowed by title, folder and branch (sessions.list).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from pepo.contracts.p5_data import SESSION_AGENT_LABELS
from pepo.tui import clipboard
from pepo.tui.i18n import t
from pepo.tui.screens.forms import FormButton
from pepo.tui.screens.p5_dialogs import AskScreen, error_words
from pepo.tui.theme import TOKENS
from pepo.usage import format as f

log = logging.getLogger("pepo.tui.sessions")

AGENT_NAMES = SESSION_AGENT_LABELS  # orca's labels, all 26 agents
SCOPES = ("all", "project", "workspace")
PAGE = 300
TYPING_PAUSE_S = 0.15  # search once the typing pauses, not once per letter
ROLE_STYLE = {
    "user": TOKENS["status-waiting"],
    "assistant": TOKENS["status-working"],
    "tool": TOKENS["section-label"],
    "system": TOKENS["section-label"],
}


def session_prompt(
    s: dict[str, Any], now_ms: int, snippet: str | None = None, matches: int = 0
) -> Text:
    out = Text(no_wrap=False)
    out.append(s["title"], "bold")
    out.append("\n    ")
    meta = [
        AGENT_NAMES.get(s["agent"], s["agent"]),
        s.get("project_label") or "",
        s.get("branch") or "",
        f.ago(s.get("updated_at") or s["modified_at"], now_ms),
        f"{s['message_count']} msgs",
    ]
    out.append("  ".join(m for m in meta if m), "dim")
    if s.get("subagents"):
        out.append("  " + t("sessions.row.subagents", count=s["subagents"]), "dim")
    if snippet:
        more = f"  (+{matches - 1})" if matches > 1 else ""
        out.append(f"\n    {snippet}{more}", TOKENS["section-label"])
    return out


class SessionSearchScreen(ModalScreen[None]):
    DEFAULT_CSS = """
    SessionSearchScreen { background: $pane-main; padding: 0 1; }
    SessionSearchScreen Static { height: auto; }
    SessionSearchScreen #ss-title { text-style: bold; color: $section-title; }
    SessionSearchScreen #ss-note { color: $status-needs; }
    SessionSearchScreen #ss-keys { background: $pane-bar; }
    SessionSearchScreen OptionList { height: 1fr; border: none !important; background: $pane-main; }
    SessionSearchScreen Input { height: 1; border: none; background: $pane-bar; }
    SessionSearchScreen Input:focus { border: none; }
    """
    BINDINGS = [
        Binding("escape", "close", show=False),
        Binding("ctrl+r", "resume", show=False, priority=True),
        Binding("ctrl+g", "scope", show=False, priority=True),
        Binding("ctrl+a", "agent", show=False, priority=True),
        Binding("ctrl+o", "order", show=False, priority=True),
        Binding("ctrl+d", "delete", show=False, priority=True),
        Binding("down", "cursor(1)", show=False),
        Binding("up", "cursor(-1)", show=False),
    ]

    def __init__(self, host: Any, query: str = "") -> None:
        super().__init__()
        self.host = host
        self.query_text = query
        self.scope = 0
        # the agent filter steps through "all" and the agents that have sessions here
        self.agent: str | None = None
        self.agents: list[str] = []
        self.newest = False
        self.rows: list[dict[str, Any]] = []
        self.searching = False

    @property
    def client(self) -> Any:
        return self.host.client

    def compose(self) -> ComposeResult:
        yield Static(t("sessions.screen.title"), id="ss-title", markup=False)
        yield Input(self.query_text, placeholder=t("sessions.screen.placeholder"), id="ss-query")
        yield OptionList(id="ss-list")
        yield Static("", id="ss-note", markup=False)
        yield Static("", id="ss-count", markup=False)
        yield Static("", id="ss-keys", markup=False)

    def on_mount(self) -> None:
        self.query_one(Input).focus()
        self.draw_keys()
        self.run_worker(self.load(refresh=True), group="ss-load", exclusive=True)

    # ------------------------------------------------------------------ data

    def _place(self) -> dict[str, Any]:
        """The filters for the picked scope, from the workspace selected in the app."""
        scope = SCOPES[self.scope]
        out: dict[str, Any] = {"scope": scope}
        if scope != "all":
            try:
                from pepo.tui.plugins.workspace import selected

                wt = selected(self.app)
            except Exception:
                wt = None
            if wt is not None:
                out["worktree_id"] = wt.id
                out["project_id"] = wt.project_id
        if self.agent:
            out["agent"] = self.agent
        return out

    async def load(self, refresh: bool = False, wait: float = 0.0) -> None:
        if wait:
            await asyncio.sleep(wait)  # the next letter cancels this one before it asks
        query = self.query_one(Input).value.strip()
        note = ""
        try:
            status = await self.client.call("sessions.status", {})
            if query and status["enabled"]:
                self.searching = True
                res = await self.client.call(
                    "sessions.search",
                    {**self._place(), "query": query, "limit": 100,
                     "sort": "newest" if self.newest else "relevance"},
                )  # fmt: skip
                self.rows = [
                    {**h["session"], "_snippet": h.get("snippet"), "_matches": h.get("matches", 0)}
                    for h in res["hits"]
                ]
            else:
                self.searching = False
                res = await self.client.call(
                    "sessions.list",
                    {**self._place(), "limit": 100, "sort": "created" if self.newest else "updated",
                     **({"query": query} if query else {}), "refresh": refresh},
                )  # fmt: skip
                self.rows = list(res["sessions"])
                self.agents = list(res.get("agents") or self.agents)
                if query:
                    note = t("sessions.screen.search_off")
            total = res["total"]
        except Exception as e:
            log.info("sessions load failed: %s", e)
            self.rows, total, note = [], 0, t("p5.failed", detail=error_words(e))
        if not self.is_attached:
            return
        now = self.host.now()
        lst = self.query_one(OptionList)
        lst.clear_options()
        lst.add_options(
            [
                Option(session_prompt(r, now, r.get("_snippet"), r.get("_matches", 0)), id=r["id"])
                for r in self.rows
            ]
        )
        if self.rows:
            lst.highlighted = 0
        self.query_one("#ss-note", Static).update(note)
        key = "sessions.screen.hits" if self.searching else "sessions.screen.count"
        empty = t("sessions.screen.no_match" if query else "sessions.screen.empty")
        count = t(key, shown=len(self.rows), total=total) if self.rows else empty
        self.query_one("#ss-count", Static).update(count)
        self.draw_keys()

    def draw_keys(self) -> None:
        if self.searching:
            sort = t("sessions.sort.newest" if self.newest else "sessions.sort.relevance")
        else:
            sort = t("sessions.sort.created" if self.newest else "sessions.sort.updated")
        agent = AGENT_NAMES.get(self.agent or "", t("sessions.agent.all"))
        self.query_one("#ss-keys", Static).update(
            t(
                "sessions.screen.keys2",
                scope=t(f"sessions.scope.{SCOPES[self.scope]}"),
                agent=agent,
                sort=sort,
            )
        )

    def current(self) -> dict[str, Any] | None:
        at = self.query_one(OptionList).highlighted
        return self.rows[at] if at is not None and 0 <= at < len(self.rows) else None

    # ------------------------------------------------------------------ keys

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        self.run_worker(self.load(wait=TYPING_PAUSE_S), group="ss-load", exclusive=True)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.open_current()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.open_current()

    def action_cursor(self, delta: int) -> None:
        lst = self.query_one(OptionList)
        if self.rows:
            lst.highlighted = max(0, min(len(self.rows) - 1, (lst.highlighted or 0) + delta))

    def open_current(self) -> None:
        row = self.current()
        if row is not None:
            self.app.push_screen(TranscriptScreen(self.host, row["id"]), self._closed_transcript)

    def _closed_transcript(self, resumed: bool | None) -> None:
        if resumed:
            self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)

    def action_scope(self) -> None:
        self.scope = (self.scope + 1) % len(SCOPES)
        self.run_worker(self.load(), group="ss-load", exclusive=True)

    def action_agent(self) -> None:
        choices: list[str | None] = [None, *(self.agents or ["claude", "codex"])]
        if self.agent in choices:
            self.agent = choices[(choices.index(self.agent) + 1) % len(choices)]
        else:
            # the picked agent's last session just went: go on to the next agent in order
            order = list(AGENT_NAMES)
            at = order.index(self.agent) if self.agent in order else -1
            later = [a for a in choices[1:] if order.index(a) > at]  # type: ignore[arg-type]
            self.agent = later[0] if later else None
        self.run_worker(self.load(), group="ss-load", exclusive=True)

    async def action_delete(self) -> None:
        """orca's "Delete session": asked first, then to the Trash (or the agent's own delete)."""
        row = self.current()
        if row is None:
            return
        if not row.get("can_delete"):
            self.app.notify(
                t("sessions.delete.unsupported", agent=AGENT_NAMES.get(row["agent"], row["agent"])),
                severity="warning",
            )
            return
        self.app.push_screen(
            AskScreen(
                t("sessions.delete.title"),
                t("sessions.delete.body", title=row["title"]),
                t("sessions.delete.button"),
            ),
            lambda yes: self.run_worker(self._delete(row["id"])) if yes else None,
        )

    async def _delete(self, session_id: str) -> None:
        try:
            res = await self.client.call("sessions.delete", {"id": session_id})
        except Exception as e:
            self.app.notify(error_words(e), severity="warning", timeout=10)
            return
        if res["outcome"] == "deleted":
            self.app.notify(
                t("sessions.delete.trashed" if res.get("trashed") else "sessions.delete.done")
            )
        else:
            self.app.notify(
                res.get("message") or t("sessions.delete.failed"), severity="warning", timeout=10
            )
        if self.is_attached:
            self.run_worker(self.load(), group="ss-load", exclusive=True)

    def action_order(self) -> None:
        self.newest = not self.newest
        self.run_worker(self.load(), group="ss-load", exclusive=True)

    async def action_resume(self) -> None:
        row = self.current()
        if row is not None and await resume(self, self.host, row["id"]):
            self.dismiss(None)


async def resume(screen: Any, host: Any, session_id: str) -> bool:
    """sessions.resume, then show where it went. False (with the reason on screen) when refused."""
    try:
        res = await host.client.call("sessions.resume", {"id": session_id})
    except Exception as e:
        screen.app.notify(error_words(e), severity="warning", timeout=10)
        return False
    if res.get("agent_session_id"):
        screen.app.notify(t("sessions.resumed.agent", worktree=res["worktree_id"]))
        try:
            await host.open_agent(res["agent_session_id"])
        except Exception as e:  # the tab opens by itself a moment later
            log.info("open_agent failed: %s", e)
    else:
        screen.app.notify(t("sessions.resumed.terminal", worktree=res["worktree_id"]))
    return True


class TranscriptScreen(ModalScreen[bool]):
    """One session: who said what. Gives True when the session was resumed from here."""

    DEFAULT_CSS = """
    TranscriptScreen { background: $pane-main; padding: 0 1; }
    TranscriptScreen Static { height: auto; }
    TranscriptScreen #ts-title { text-style: bold; color: $section-title; }
    TranscriptScreen #ts-meta { color: $text-muted; }
    TranscriptScreen #ts-keys { background: $pane-bar; }
    TranscriptScreen VerticalScroll { height: 1fr; scrollbar-size-vertical: 1; }
    TranscriptScreen .ts-msg { margin-top: 1; }
    """
    BINDINGS = [
        Binding("escape", "close", show=False),
        Binding("ctrl+r", "resume", show=False, priority=True),
        Binding("ctrl+t", "tools", show=False, priority=True),
        Binding("ctrl+y", "copy", show=False, priority=True),
        Binding("ctrl+u", "subagents", show=False, priority=True),
    ]

    def __init__(self, host: Any, session_id: str, subagent: dict[str, Any] | None = None) -> None:
        super().__init__()
        self.host = host
        self.session_id = session_id
        self.subagent = subagent  # a row of sessions.subagents: read that Task's transcript
        self.tools = False
        self.session: dict[str, Any] | None = None
        self.shown = 0
        self.total = 0

    def compose(self) -> ComposeResult:
        yield Static(t("p5.loading"), id="ts-title", markup=False)
        yield Static("", id="ts-meta", markup=False)
        yield VerticalScroll(id="ts-body")
        yield Static("", id="ts-keys", markup=False)

    def on_mount(self) -> None:
        self.query_one(VerticalScroll).focus()
        self.run_worker(self.load(reset=True), group="ts-load", exclusive=True)

    async def load(self, reset: bool = False) -> None:
        body = self.query_one("#ts-body", VerticalScroll)
        if reset:
            self.shown = 0
            await body.remove_children()
        try:
            res = await self.host.client.call(
                "sessions.show",
                {
                    "id": self.session_id,
                    "offset": self.shown,
                    "limit": PAGE,
                    "tools": self.tools,
                    **({"subagent": self.subagent["agent_id"]} if self.subagent else {}),
                },
            )
        except Exception as e:
            self.query_one("#ts-title", Static).update(t("p5.failed", detail=error_words(e)))
            return
        if not self.is_attached:
            return
        s = self.session = res["session"]
        self.total = res["total"]
        if self.subagent:
            sub = self.subagent
            self.query_one("#ts-title", Static).update(Text(sub["title"]))
            meta = [t("sessions.subagent.of", title=s["title"]), sub.get("agent_type") or "",
                    sub.get("status") or "", sub.get("model") or "",
                    f"{f.tokens(sub['total_tokens'])} tokens"]  # fmt: skip
        else:
            self.query_one("#ts-title", Static).update(Text(s["title"]))
            meta = [AGENT_NAMES.get(s["agent"], s["agent"]), s.get("model") or "",
                    s.get("cwd") or "", s.get("branch") or "",
                    f"{f.tokens(s['total_tokens'])} tokens", s["resume_command"]]  # fmt: skip
        self.query_one("#ts-meta", Static).update(Text("  ".join(m for m in meta if m)))
        for old in body.query("#ts-more"):
            await old.remove()
        widgets: list[Any] = []
        for m in res["messages"]:
            text = Text()
            text.append(m["role"], f"bold {ROLE_STYLE.get(m['role'], '')}")
            text.append("\n")
            text.append(m["text"])
            widgets.append(Static(text, classes="ts-msg"))
        self.shown += len(res["messages"])
        if self.shown < self.total:
            more = t("sessions.transcript.more", more=self.total - self.shown)
            widgets.append(FormButton(more, id="ts-more"))
        if widgets:
            await body.mount(*widgets)
        on = t("sessions.transcript.on" if self.tools else "sessions.transcript.off")
        if self.subagent:
            keys = t("sessions.subagent.keys", tools=on)
        elif s.get("subagents"):
            keys = t("sessions.transcript.keys_sub", tools=on, count=s["subagents"])
        else:
            keys = t("sessions.transcript.keys", tools=on)
        self.query_one("#ts-keys", Static).update(keys)

    def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        self.run_worker(self.load(), group="ts-load", exclusive=True)

    def action_close(self) -> None:
        self.dismiss(False)

    def action_tools(self) -> None:
        self.tools = not self.tools
        self.run_worker(self.load(reset=True), group="ts-load", exclusive=True)

    def action_copy(self) -> None:
        if self.session:
            command = self.session["resume_command"]
            if not clipboard.copy_local(command):
                self.app.copy_to_clipboard(command)  # OSC 52, for a terminal that takes it
            self.app.notify(t("sessions.copied", command=self.session["resume_command"]))

    async def action_resume(self) -> None:
        if self.subagent:
            return  # a Task's transcript is part of its parent: the parent is what resumes
        if await resume(self, self.host, self.session_id):
            self.dismiss(True)

    def action_subagents(self) -> None:
        if self.subagent or not (self.session or {}).get("subagents"):
            return
        self.app.push_screen(SubagentsScreen(self.host, self.session_id))


class SubagentsScreen(ModalScreen[None]):
    """A Claude session's Task transcripts (orca lists them under the parent row, on demand)."""

    DEFAULT_CSS = """
    SubagentsScreen { background: $pane-main; padding: 0 1; }
    SubagentsScreen Static { height: auto; }
    SubagentsScreen #sa-title { text-style: bold; color: $section-title; }
    SubagentsScreen #sa-keys { background: $pane-bar; }
    SubagentsScreen OptionList { height: 1fr; border: none !important; background: $pane-main; }
    """
    BINDINGS = [Binding("escape", "close", show=False)]

    def __init__(self, host: Any, session_id: str) -> None:
        super().__init__()
        self.host = host
        self.session_id = session_id
        self.rows: list[dict[str, Any]] = []

    def compose(self) -> ComposeResult:
        yield Static(t("sessions.subagents.title"), id="sa-title", markup=False)
        yield OptionList(id="sa-list")
        yield Static(t("sessions.subagents.keys"), id="sa-keys", markup=False)

    def on_mount(self) -> None:
        self.query_one(OptionList).focus()
        self.run_worker(self.load(), exclusive=True)

    async def load(self) -> None:
        try:
            res = await self.host.client.call("sessions.subagents", {"id": self.session_id})
        except Exception as e:
            self.query_one("#sa-title", Static).update(t("p5.failed", detail=error_words(e)))
            return
        if not self.is_attached:
            return
        self.rows = list(res["subagents"])
        now = self.host.now()
        self.query_one("#sa-title", Static).update(
            Text(t("sessions.subagents.of", title=res["parent"]["title"]))
        )
        options = []
        for sub in self.rows:
            line = Text(no_wrap=False)
            line.append(sub["title"], "bold")
            meta = [sub.get("agent_type") or "", sub.get("status") or "",
                    f.ago(sub.get("updated_at") or sub["modified_at"], now),
                    f"{sub['message_count']} msgs"]  # fmt: skip
            line.append("\n    " + "  ".join(m for m in meta if m), "dim")
            options.append(Option(line, id=sub["agent_id"]))
        lst = self.query_one(OptionList)
        lst.clear_options()
        lst.add_options(options)
        if options:
            lst.highlighted = 0

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        at = event.option_index
        if 0 <= at < len(self.rows):
            self.app.push_screen(TranscriptScreen(self.host, self.session_id, self.rows[at]))

    def action_close(self) -> None:
        self.dismiss(None)
