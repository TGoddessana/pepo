"""Worker dock: a chat add-on (ext.register_chat_addon) listing the workers this chat started, and
the open permission prompts of those workers (widgets/worker_approvals.py).

docs/07 section 6: a header with the counts and "stop all"; one row per worker with its status
glyph, its worktree, its agent and last words, its age and one action: stop (it runs), open (it
waits for you) or clear (it failed: off the list, its records and worktree stay). Which rows are
listed, and their order, are orca's (tui/worker_rows.py).

Keys while the rows have the focus (Shift+Tab from the input, or a click): up/down, Enter opens the
worker, s stops it, c clears it, S stops all, C clears every failed one, Esc goes back to the input.

Data: orchestration.worker-list {chat_id} (`workers` when the daemon sends them, else `dispatches`
with agent.list and worktree.list), orchestration.approval-list {chat_id}. Live:
orchestration.dispatch, orchestration.approval, agent.status, worktree.changed. Reloads run one at a
time; a push that arrives while one runs is never overwritten by its older answer.

A cleared failure is kept by the daemon under the layout key "worker-dock:<chat>" as
visible["cleared:<dispatch>:<state>"] = False, so it stays cleared after a restart and in another
window. orca keeps the same three things (source, dispatch, settlement):
tmp/orca/src/main/runtime/orchestration/dock/worker-dock-acknowledgment.ts
"""

from __future__ import annotations

import contextlib
import logging
import time
from typing import Any, Literal

from rich.cells import cell_len
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.geometry import Region
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Static

from pepo.contracts.models import (
    AgentSession,
    Dispatch,
    LayoutValue,
    WorkerApproval,
    WorkerView,
)
from pepo.tui import ext, glyphs
from pepo.tui.i18n import t
from pepo.tui.layout_store import aget_layout, aupdate_layout
from pepo.tui.state import RELATIVE_TIMES, relative_time
from pepo.tui.theme import TOKENS
from pepo.tui.worker_rows import (
    ACTIVE,
    LOOKS,
    RESET,
    DockRow,
    dock_rows,
    row_order,
    settlement,
    view_after,
    worker_name,
)

from .rows import two_sided
from .worker_approvals import ApprovalStack

log = logging.getLogger("pepo.tui.worker_dock")

DIM = TOKENS["section-label"]
CLEARED = "cleared:"
NARROW_BELOW = 60  # cells
LOW_BELOW = 30  # rows: a window lower than this shows 3 workers at once, not 6
# The rows moved by themselves: a key or click aimed at the row that was there is not taken.
SETTLE_S = 0.4

Zone = Literal["row", "action"]


class HeadAction(Static):
    """A word in the header you can click ("stop all")."""

    class Pressed(Message):
        def __init__(self, action: HeadAction) -> None:
            super().__init__()
            self.action = action

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.post_message(self.Pressed(self))


class DockRows(Widget, can_focus=True):
    """The rows. Draws them, keeps the selected one by its id, and says what was asked of it."""

    DEFAULT_CSS = "DockRows { height: auto; }"
    BINDINGS = [
        Binding("up", "move(-1)", show=False),
        Binding("down", "move(1)", show=False),
        Binding("enter", "ask('open')", show=False),
        Binding("s", "ask('stop')", show=False),
        Binding("c", "ask('clear')", show=False),
        Binding("S", "all('stop')", show=False),
        Binding("C", "all('clear')", show=False),
        Binding("escape", "leave", show=False),
    ]

    class Asked(Message):
        def __init__(self, row_id: str, what: str) -> None:
            super().__init__()
            self.row_id = row_id
            self.what = what

    class AskedAll(Message):
        def __init__(self, what: str) -> None:
            super().__init__()
            self.what = what

    class Leave(Message):
        pass

    class Let(Message):
        """The pointer and the focus left: the rows may take their own order again."""

    def __init__(self, now: Any = None, **kw: Any) -> None:
        super().__init__(**kw)
        self.now = now or (lambda: 0)
        self.rows: list[DockRow] = []
        self.pending: set[str] = set()
        self.selected: str | None = None
        self._down: tuple[str, Zone, int, int] | None = None
        self._moved_at = 0.0  # when the selection last changed without the user

    @property
    def lines(self) -> list[tuple[Text, Text]]:
        name_w = self._name_width()
        return [self._line(r, name_w) for r in self.rows]

    def set_rows(self, rows: list[DockRow], pending: set[str]) -> None:
        ids = [r.id for r in rows]
        if self.selected is not None and self.selected not in ids:
            old = [r.id for r in self.rows]
            at = old.index(self.selected) if self.selected in old else 0
            self.selected = ids[min(at, len(ids) - 1)] if ids else None
            self._moved_at = time.monotonic()
        resized = len(rows) != len(self.rows)
        self.rows = rows
        self.pending = set(pending)
        self.refresh(layout=resized)

    # ------------------------------------------------------------------ drawing

    def get_content_height(self, container: Any, viewport: Any, width: int) -> int:
        return len(self.rows)

    def _width(self) -> int:
        return max(1, self.content_region.width or self.size.width or 80)

    def _name_width(self) -> int:
        widest = max((cell_len(r.name) for r in self.rows), default=0)
        return min(widest, max(8, self._width() // 4), 26)

    def _body(self, r: DockRow) -> str:
        sep = f" {glyphs.g(glyphs.SEP)} "
        word = t(f"orch.dock.state.{r.state}")
        if r.id in self.pending and r.action != "clear":
            return word if r.action is None else t("orch.dock.state.stopping")
        if r.state == "running":
            return sep.join(p for p in (r.agent, r.detail) if p) or word
        if r.state in ("needs_you", "failed"):
            if r.detail and self._width() < NARROW_BELOW:
                return r.detail  # the mark and the action already say which state it is
            return f"{word}: {r.detail}" if r.detail else word
        return sep.join(p for p in (r.agent, word) if p)

    def _line(self, r: DockRow, name_w: int) -> tuple[Text, Text]:
        look = LOOKS[r.state]
        left = Text()
        left.append(glyphs.sym(look.glyph), TOKENS[look.color])
        name = glyphs.clip(r.name, name_w)
        left.append(f" {name}" + " " * (name_w - cell_len(name)))
        left.append(f"  {self._body(r)}", DIM)
        act = "" if r.id in self.pending or r.action is None else t(f"orch.dock.{r.action}")
        right = Text(f"{relative_time(r.at, self.now()):>4}", DIM)
        right.append("   ")
        right.append(act, "" if r.action == "open" else DIM)
        right.append(" " * (self._action_width() - cell_len(act)))
        return left, right

    @staticmethod
    def _action_width() -> int:
        return max(cell_len(t(f"orch.dock.{a}")) for a in ("stop", "open", "clear"))

    def render(self) -> Text:
        width = self._width()
        out = Text(no_wrap=True)
        for i, (left, right) in enumerate(self.lines):
            if i:
                out.append("\n")
            line = two_sided(left, right, width)
            if self.has_focus and self.rows[i].id == self.selected:
                line.stylize(f"on {TOKENS['pane-row-focus']}")
            out.append_text(line)
        return out

    # ------------------------------------------------------------------ keys

    def on_focus(self) -> None:
        if self.selected is None and self.rows:
            self.selected = self.rows[0].id
        self.refresh()

    def on_blur(self) -> None:
        self.refresh()
        self.post_message(self.Let())

    def _settled(self) -> bool:
        return time.monotonic() - self._moved_at >= SETTLE_S

    def action_move(self, step: int) -> None:
        ids = [r.id for r in self.rows]
        if not ids:
            return
        at = ids.index(self.selected) if self.selected in ids else 0
        at = max(0, min(len(ids) - 1, at + step))
        self.selected = ids[at]
        self._moved_at = 0.0
        self.refresh()
        if isinstance(self.parent, VerticalScroll):
            self.parent.scroll_to_region(Region(0, at, 1, 1), animate=False)

    def action_ask(self, what: str) -> None:
        if self.selected is not None and self._settled():
            self.post_message(self.Asked(self.selected, what))

    def action_all(self, what: str) -> None:
        self.post_message(self.AskedAll(what))

    def action_leave(self) -> None:
        self.post_message(self.Leave())

    # ------------------------------------------------------------------ mouse

    def _hit(self, x: int, y: int) -> tuple[str, Zone] | None:
        if not 0 <= y < len(self.rows):
            return None
        r = self.rows[y]
        on_action = x >= self._width() - self._action_width() - 1 and r.action is not None
        return r.id, "action" if on_action else "row"

    def on_mouse_down(self, event: events.MouseDown) -> None:
        # The press names the row: one that slides under the pointer before the release is not it.
        hit = self._hit(event.x, event.y)
        self._down = (*hit, event.x, event.y) if hit else None

    def on_click(self, event: events.Click) -> None:
        event.stop()
        down, self._down = self._down, None
        if down is None:
            return
        row_id, zone, x, y = down
        if y != event.y or abs(x - event.x) > 2:
            return
        row = next((r for r in self.rows if r.id == row_id), None)
        if row is None:
            return
        self.selected = row_id
        self._moved_at = 0.0
        self.refresh()
        what = row.action if zone == "action" else "open"
        if what is not None:
            self.post_message(self.Asked(row_id, what))

    def on_leave(self) -> None:
        self.post_message(self.Let())


class WorkerDock(Vertical):
    DEFAULT_CSS = """
    WorkerDock { height: auto; display: none; }
    WorkerDock.-has-workers, WorkerDock.-has-prompts { display: block; }
    WorkerDock > #dock-list { height: auto; background: $pane-sidebar; padding: 0 1;
        display: none; }
    WorkerDock.-has-workers > #dock-list { display: block; }
    WorkerDock #dock-head { height: 1; }
    WorkerDock #dock-label { width: 1fr; height: 1; color: $section-label; }
    WorkerDock HeadAction { width: auto; height: 1; margin-left: 2; color: $text-muted;
        display: none; }
    WorkerDock HeadAction.-shown { display: block; }
    WorkerDock HeadAction:hover { color: $foreground; }
    WorkerDock #dock-scroll { height: auto; max-height: 6; scrollbar-size-vertical: 1; }
    WorkerDock.-low #dock-scroll { max-height: 3; }
    """

    class Receipts(Message):
        """The closed prompts of this chat's workers, for its transcript: (id, when, text)."""

        def __init__(self, rows: list[tuple[str, int, Text]]) -> None:
            super().__init__()
            self.rows = rows

    def __init__(self, ctx: Any, chat_id: str, **kw: Any) -> None:
        super().__init__(**kw)
        self.add_class(RELATIVE_TIMES)
        self.ctx = ctx
        self.chat_id = chat_id
        self.dispatches: dict[str, Dispatch] = {}
        self.views: dict[str, WorkerView] = {}
        self.agents: dict[str, AgentSession] = {}
        self.worktrees: dict[str, str] = {}
        self.approvals: dict[str, WorkerApproval] = {}
        self.cleared: set[str] = set()
        self.pending: set[str] = set()
        self._newer: set[str] = set()  # agents pushed after the views were made
        self._not_ours: set[str] = set()  # coordinators whose workers are not this chat's
        self._gone: set[str] = set()  # deleted by `orchestration reset`: never listed again
        self._asking: set[str] = set()  # coordinators being asked about
        self._loading = False
        self._again = False
        self._touched: set[str] = set()  # records pushed while a load runs: the push wins
        self._receipts: list[tuple[str, int, str]] = []
        self._off: Any = None

    def compose(self) -> ComposeResult:
        with Vertical(id="dock-list"):
            with Horizontal(id="dock-head"):
                yield Static(t("orch.dock.title"), id="dock-label")
                yield HeadAction(t("orch.dock.clear_failed"), id="dock-clear-failed")
                yield HeadAction(t("orch.dock.stop_all"), id="dock-stop-all")
            with VerticalScroll(id="dock-scroll", can_focus=False):
                yield DockRows(self.ctx.now, id="dock-rows")
        yield ApprovalStack(self.ctx, id="dock-approvals")

    async def on_mount(self) -> None:
        self._off = self.ctx.on_event(
            [
                "orchestration.dispatch",
                "orchestration.approval",
                "agent.status",
                "worktree.changed",
                "layout.changed",
                ext.RECONNECTED,
            ],
            self._on_event,
        )
        self.reload()

    def on_unmount(self) -> None:
        if self._off:
            self._off()
            self._off = None

    def on_resize(self) -> None:
        low = self.app.size.height < LOW_BELOW
        self.set_class(low, "-low")
        stack = self.query_one(ApprovalStack)
        if stack.low != low:
            stack.low = low
        self.redraw()

    # ------------------------------------------------------------------ data

    @property
    def layout_key(self) -> str:
        return f"worker-dock:{self.chat_id}"

    @property
    def active(self) -> list[Dispatch]:
        """The workers "stop all" stops: every one whose work is not settled."""
        out = [d for d in self.dispatches.values() if d.status in ACTIVE and d.supervised]
        return sorted(out, key=lambda d: d.created_at)

    def reload(self) -> None:
        """Ask the daemon again. One load at a time; asked during one, another follows it."""
        if not self.is_attached:
            return
        if self._loading:
            self._again = True
            return
        self._loading = True
        self.run_worker(self._load_loop(), group="dock-load")

    async def _load_loop(self) -> None:
        try:
            while True:
                self._again = False
                try:
                    await self.load()
                except Exception:  # a record this version cannot read: the chat stays usable
                    log.exception("the workers of %s could not be loaded", self.chat_id)
                if not self._again or not self.is_attached:
                    return
        finally:
            self._loading = False

    async def _ask(self, method: str, params: dict[str, Any]) -> dict[str, Any] | None:
        try:
            return await self.ctx.client.call(method, params)
        except Exception as e:  # an older daemon, or the connection dropped: keep what we have
            log.debug("%s failed: %s", method, e)
            return None

    async def load(self) -> None:
        self._touched.clear()
        res = await self._ask("orchestration.worker-list", {"chat_id": self.chat_id})
        prompts = await self._ask(
            "orchestration.approval-list", {"chat_id": self.chat_id, "open_only": False}
        )
        if res is not None:
            loaded = {d["id"]: Dispatch.model_validate(d) for d in res.get("dispatches") or []}
            views: dict[str, WorkerView] = {}
            for w in res.get("workers") or []:
                v = WorkerView.model_validate(w)
                views[v.dispatch.id] = v
                loaded.setdefault(v.dispatch.id, v.dispatch)
            for did in self._touched & set(self.dispatches):
                loaded[did] = self.dispatches[did]
            self.dispatches = {k: d for k, d in loaded.items() if k not in self._gone}
            self.views = {k: v for k, v in views.items() if k not in self._gone}
            self._newer &= self._touched
        if prompts is not None:
            got = {a["id"]: WorkerApproval.model_validate(a) for a in prompts.get("approvals", [])}
            for aid in self._touched & set(self.approvals):
                got[aid] = self.approvals[aid]
            self.approvals = {k: a for k, a in got.items() if a.dispatch_id not in self._gone}
        await self._load_missing()
        with contextlib.suppress(Exception):
            self._take_layout((await aget_layout(self.ctx.client, self.layout_key)).value)
        self.redraw()

    async def _load_missing(self) -> None:
        """Names and statuses the worker list did not carry (daemons before v2.8)."""
        ds = list(self.dispatches.values())
        wanted = {d.agent_session_id for d in ds if d.id not in self.views or not d.agent} - {None}
        if wanted:
            res = await self._ask("agent.list", {"include_ended": True})
            for a in (res or {}).get("agents", []):
                if a["id"] in wanted and a["id"] not in self._touched:
                    self.agents[a["id"]] = AgentSession.model_validate(a)
        if any(
            d.worktree_id and not d.worktree_name and d.worktree_id not in self.worktrees
            for d in ds
        ):
            res = await self._ask("worktree.list", {})
            for w in (res or {}).get("worktrees", []):
                self.worktrees[w["id"]] = w["name"]

    def _take_layout(self, value: LayoutValue) -> None:
        self.cleared = {
            k.removeprefix(CLEARED)
            for k, shown in value.visible.items()
            if k.startswith(CLEARED) and not shown
        }

    # ------------------------------------------------------------------ events

    def _on_event(self, topic: str, data: dict[str, Any]) -> None:
        match topic:
            case "orchestration.dispatch":
                self._on_dispatch(data.get("dispatch") or {})
            case "orchestration.approval":
                self._on_approval(data.get("approval") or {})
            case "agent.status":
                self._on_agent(data.get("agent") or {})
            case "worktree.changed":
                w = data.get("worktree") or {}
                if w.get("id") in {d.worktree_id for d in self.dispatches.values()}:
                    self.worktrees[w["id"]] = w.get("name") or w["id"]
                    self.redraw()
            case "layout.changed":
                layout = data.get("layout") or {}
                if layout.get("key") == self.layout_key:
                    self._take_layout(LayoutValue.model_validate(layout["value"]))
                    self.redraw()
            case ext.RECONNECTED:
                self.reload()

    def _on_dispatch(self, raw: dict[str, Any]) -> None:
        if not raw.get("id"):
            return
        d = Dispatch.model_validate(raw)
        if d.termination_reason == RESET:
            self._gone.add(d.id)
            if self.dispatches.pop(d.id, None) is not None:
                self.views.pop(d.id, None)
                self.pending.discard(d.id)
                self.approvals = {k: a for k, a in self.approvals.items() if a.dispatch_id != d.id}
                self.redraw()
            return
        old = self.dispatches.get(d.id)
        if old is None:
            # Maybe a worker this chat just started. The event names the coordinator by handle,
            # but a bot chat's handle is not its chat id: ask once per coordinator.
            who = d.creator_handle
            if who is None or who not in self._not_ours | self._asking:
                self.run_worker(self._look_for(d.id, who), group="dock-look")
            return
        if d.creator_handle != old.creator_handle:
            # another coordinator took the Run over (run-use): the list says whose it is now
            del self.dispatches[d.id]
            self.reload()
            self.redraw()
            return
        # names are joined when a list is read: a push without them does not lose them
        keep = {
            k: getattr(old, k)
            for k in ("worktree_name", "agent", "mode", "task_title")
            if getattr(d, k) is None and getattr(old, k) is not None
        }
        self.dispatches[d.id] = d.model_copy(update=keep) if keep else d
        self._touched.add(d.id)
        sid = d.agent_session_id
        moved = (d.worker_state, sid) != (old.worker_state, old.agent_session_id)
        if moved and d.status in ACTIVE:
            self.reload()  # it started or got its agent: the view says what it does now
        self.redraw()

    async def _look_for(self, dispatch_id: str, who: str | None) -> None:
        own = {f"chat:{self.chat_id}", f"bot-chat:{self.chat_id}"}
        if who and who.startswith(("chat:", "terminal:")) and who not in own:
            self._not_ours.add(who)
            return
        if self._loading:
            self._again = True
            return
        if who:
            self._asking.add(who)
        try:
            res = await self._ask("orchestration.worker-list", {"chat_id": self.chat_id})
        finally:
            self._asking.discard(who or "")
        if res is None or not self.is_attached:
            return
        if any(d["id"] == dispatch_id for d in res.get("dispatches") or []):
            self.reload()
        elif who:
            self._not_ours.add(who)

    def _on_approval(self, raw: dict[str, Any]) -> None:
        if not raw.get("id"):
            return
        if raw.get("dispatch_id") not in self.dispatches:
            return  # another chat's worker; one of ours comes with its dispatch's load
        self.approvals[raw["id"]] = WorkerApproval.model_validate(raw)
        self._touched.add(raw["id"])
        self.redraw()

    def _on_agent(self, raw: dict[str, Any]) -> None:
        if not raw.get("id") or not any(
            d.agent_session_id == raw["id"] for d in self.dispatches.values()
        ):
            return
        self.agents[raw["id"]] = AgentSession.model_validate(raw)
        self._newer.add(raw["id"])
        self._touched.add(raw["id"])
        self.redraw()

    # ------------------------------------------------------------------ view

    def open_prompts(self) -> list[WorkerApproval]:
        return [a for a in self.approvals.values() if a.state == "open"]

    def name_of(self, dispatch_id: str) -> str:
        """What a prompt or a message calls the worker: its worktree, or its Task's title when
        another listed worker shares the worktree."""
        d = self.dispatches.get(dispatch_id)
        if d is None:
            return dispatch_id
        shared = d.worktree_id and any(
            o.worktree_id == d.worktree_id and o.id != d.id for o in self.active
        )
        if shared and d.task_title:
            return d.task_title
        return worker_name(d, self.worktrees)

    def _rows(self) -> list[DockRow]:
        views = {}
        for did, v in self.views.items():
            d = self.dispatches.get(did)
            a = self.agents.get((d.agent_session_id if d else None) or "")
            views[did] = view_after(v, a) if a is not None and a.id in self._newer else v
        newest: dict[str, WorkerApproval] = {}
        for p in sorted(self.open_prompts(), key=lambda p: p.created_at):
            newest[p.dispatch_id] = p
        return dock_rows(
            self.dispatches.values(),
            views,
            self.agents,
            newest,
            self.worktrees,
            self.cleared,
            self.ctx.now(),
        )

    def redraw(self) -> None:
        if not self.is_attached:
            return
        try:
            label = self.query_one("#dock-label", Static)
            widget = self.query_one(DockRows)
            stack = self.query_one(ApprovalStack)
            stop_all = self.query_one("#dock-stop-all", HeadAction)
            clear = self.query_one("#dock-clear-failed", HeadAction)
        except NoMatches:  # not composed yet
            return
        rows = self._rows()
        if widget.has_focus or widget.mouse_hover:
            # hold the order under the pointer or the cursor; a new row joins the end
            # (orca: worker-dock-groups.ts:26-31)
            held = {r.id: i for i, r in enumerate(widget.rows)}
            rows.sort(key=lambda r: (held.get(r.id, len(held)), *row_order(r)))
        had_focus = widget.has_focus
        self.set_class(bool(rows), "-has-workers")
        counts = self._counts(rows)
        room = (self.size.width or 80) - 2 - 2 * (cell_len(t("orch.dock.stop_all")) + 2)
        head = Text(no_wrap=True)
        if cell_len(t("orch.dock.title")) + 2 + cell_len(counts) <= room:
            head.append(t("orch.dock.title"), "bold")
            head.append("  ")
        head.append(counts, DIM)
        label.update(head)
        stop_all.set_class(bool(self.active), "-shown")
        clear.set_class(sum(r.action == "clear" for r in rows) >= 2, "-shown")
        widget.set_rows(rows, self.pending)
        if had_focus and not rows:
            self._to_input()
        stack.show(
            [(a, self.name_of(a.dispatch_id)) for a in self.approvals.values()],
            {d.id for d in self.active},
        )
        self.set_class(stack.shown, "-has-prompts")
        receipts = stack.receipts()
        if (said := [(i, at, text.plain) for i, at, text in receipts]) != self._receipts:
            self._receipts = said
            self.post_message(self.Receipts(receipts))

    def _counts(self, rows: list[DockRow]) -> str:
        """ "2 running · 1 needs you · 1 failed". A worker whose status pepo cannot read runs as
        far as anybody knows, so it counts as running (docs/07 section 6)."""
        kinds = {
            "running": ("starting", "running", "stopping", "unavailable"),
            "needs_you": ("needs_you",),
            "failed": ("failed", "unexpected"),
        }
        parts = []
        for word, states in kinds.items():
            n = sum(r.state in states for r in rows)
            if n:
                parts.append(t(f"orch.dock.count.{word}", count=n))
        if not parts:
            key = "orch.dock.count.worker" if len(rows) == 1 else "orch.dock.count.workers"
            parts.append(t(key, count=len(rows)))
        return f" {glyphs.g(glyphs.SEP)} ".join(parts)

    def refresh_times(self) -> None:
        """The app's 30 s tick: ages move on, and a failure leaves after four hours."""
        if self.dispatches:
            self.redraw()

    def status_hints(self) -> list[tuple[str, str]]:
        if self.query_one(ApprovalStack).has_focus:
            return self.query_one(ApprovalStack).status_hints()
        return [
            ("Enter", t("orch.dock.open")),
            ("s", t("orch.dock.stop")),
            ("c", t("orch.dock.clear")),
            ("S", t("orch.dock.stop_all")),
            ("Esc", t("orch.dock.back")),
        ]

    # ------------------------------------------------------------------ actions

    def on_dock_rows_let(self, event: DockRows.Let) -> None:
        event.stop()
        self.redraw()

    def on_dock_rows_leave(self, event: DockRows.Leave) -> None:
        event.stop()
        self._to_input()

    def _to_input(self) -> None:
        for w in self.screen.query("#chat-input"):
            w.focus()
            return
        self.screen.set_focus(None)

    async def on_head_action_pressed(self, event: HeadAction.Pressed) -> None:
        event.stop()
        self._all("stop" if event.action.id == "dock-stop-all" else "clear")

    def on_dock_rows_asked_all(self, event: DockRows.AskedAll) -> None:
        event.stop()
        self._all(event.what)

    def _all(self, what: str) -> None:
        if what == "stop":
            self.run_worker(self.stop_all(), group="dock-stop-all")
        else:
            rows = self.query_one(DockRows).rows
            self.run_worker(self.clear([r.id for r in rows if r.action == "clear"]))

    def on_dock_rows_asked(self, event: DockRows.Asked) -> None:
        event.stop()
        row = next((r for r in self.query_one(DockRows).rows if r.id == event.row_id), None)
        if row is None or row.id in self.pending:
            return
        if event.what == "open":
            self.run_worker(self.open_worker(row.id), group="dock-open")
        elif event.what == "stop" and row.stoppable:
            self.run_worker(self.stop(row.id), group="dock-stop")
        elif event.what == "clear" and row.action == "clear":
            self.run_worker(self.clear([row.id]))

    async def on_approval_stack_open_worker(self, event: ApprovalStack.OpenWorker) -> None:
        event.stop()
        self.run_worker(self.open_worker(event.dispatch_id), group="dock-open")

    def on_approval_stack_stale(self, event: ApprovalStack.Stale) -> None:
        """An answer did not apply: the daemon's list says what became of the prompt."""
        event.stop()
        self.reload()

    def on_approval_stack_answered(self, event: ApprovalStack.Answered) -> None:
        event.stop()
        a = event.approval
        self.approvals[a.id] = a
        self._touched.add(a.id)
        self.redraw()

    def _fail(self, dispatch_id: str, error: Exception) -> None:
        detail = getattr(error, "message", None) or str(error) or type(error).__name__
        self.app.notify(
            t("orch.dock.action_failed", name=self.name_of(dispatch_id), detail=detail),
            severity="error",
            markup=False,
        )

    async def _stop_one(self, dispatch_id: str) -> bool:
        self.pending.add(dispatch_id)
        self.redraw()
        try:
            await self.ctx.client.call("orchestration.worker-stop", {"dispatch_id": dispatch_id})
            return True
        except Exception as e:
            log.warning("worker-stop %s failed: %s", dispatch_id, e)
            if self.is_attached:
                self._fail(dispatch_id, e)
            return False
        finally:
            self.pending.discard(dispatch_id)

    async def stop(self, dispatch_id: str) -> None:
        await self._stop_one(dispatch_id)
        if self.is_attached:
            self.redraw()
            self.reload()

    async def stop_all(self) -> int:
        """Stop every worker this chat started that still works."""
        stopped = 0
        for d in self.active:
            if d.id not in self.pending:
                stopped += await self._stop_one(d.id)
        if self.is_attached:
            if stopped:
                self.app.notify(t("orch.dock.stopped", count=stopped))
            self.reload()
        return stopped

    async def clear(self, dispatch_ids: list[str]) -> None:
        """Take failed workers off the list. Nothing else changes: their records, terminals and
        worktrees stay."""
        marks = {settlement(self.dispatches[i]) for i in dispatch_ids if i in self.dispatches}
        if not marks:
            return
        before = set(self.cleared)
        self.cleared |= marks
        self.redraw()
        known = {settlement(d) for d in self.dispatches.values()}

        def put(value: LayoutValue) -> LayoutValue:
            # only workers still listed: the key does not grow with every failure there ever was
            kept = {
                k: v
                for k, v in value.visible.items()
                if not k.startswith(CLEARED) or k.removeprefix(CLEARED) in known
            }
            value.visible = {**kept, **{CLEARED + m: False for m in marks}}
            return value

        try:
            await aupdate_layout(self.ctx.client, self.layout_key, put)
        except Exception as e:
            self.cleared = before
            if self.is_attached:
                self._fail(dispatch_ids[0], e)
                self.redraw()

    async def open_worker(self, dispatch_id: str) -> None:
        """Show the worker's terminal or chat."""
        d = self.dispatches.get(dispatch_id)
        if d is None:
            return
        chat = d.chat_session_id
        handle = d.assignee_handle or ""
        if chat is None and handle.startswith("chat:"):
            chat = handle.removeprefix("chat:")
        try:
            if chat:
                title = f"{d.agent or 'claude'} {glyphs.g(glyphs.SEP)} {self.name_of(d.id)}"
                await self.ctx.open(
                    ext.OpenView("agent-session", chat, title=title, group=d.worktree_id)
                )
                return
            if d.agent_session_id and await self._terminal_lives(d):
                await self.ctx.open_agent(d.agent_session_id)
                return
        except Exception as e:
            self._fail(dispatch_id, e)
            return
        self.app.notify(
            t("orch.dock.action_failed", name=self.name_of(d.id), detail=t("orch.dock.exited")),
            markup=False,
        )

    async def _terminal_lives(self, d: Dispatch) -> bool:
        tid = d.terminal_id
        if tid is None and (d.assignee_handle or "").startswith("terminal:"):
            tid = (d.assignee_handle or "").removeprefix("terminal:")
        res = await self._ask("terminal.list", {})
        if res is None or tid is None:
            return True  # cannot tell: let the host try
        return any(
            x["id"] == tid and x.get("status") == "running" for x in res.get("terminals", [])
        )


__all__ = ["DockRows", "HeadAction", "WorkerDock"]
