"""The open permission prompts of a chat's workers, above the chat's input: one card with Allow and
Deny, how many more wait, and the prompts only the worker's own terminal can answer.

Port of tmp/orca/src/renderer/src/components/native-chat/worker-approvals/
NativeChatWorkerApprovals.tsx. Like there, a card never takes the focus: it can appear while you
type. Reach it with Shift+Tab or a click; then a allows, d denies, o opens the worker, v shows the
next one. The card on screen stays until its prompt closes (a new prompt only joins the count), and
for a moment after it changes no key answers it, so an answer always goes to the prompt you read.

Every text of a prompt comes from the worker's agent. It is drawn as plain text, cut to two lines.
A closed prompt leaves one line in the transcript: who allowed or denied it (ChatView places it).
"""

from __future__ import annotations

import logging
import time
from typing import Any

from rich.cells import cell_len, chop_cells
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Static

from pepo.contracts.models import WorkerApproval
from pepo.tui import glyphs
from pepo.tui.i18n import t
from pepo.tui.theme import TOKENS
from pepo.tui.worker_rows import approval_record, plain_line, plain_lines

from .chat_cards import badge
from .key_act import KeyAct

log = logging.getLogger("pepo.tui.worker_approvals")

# What the worker reads when a person denies, as in orca (NativeChatWorkerApprovals.tsx:40).
OWNER_DENY_REASON = "Denied by the owner."
GUARD_S = 0.4
TONES = {
    "allowed": (glyphs.CHECK, "status-done"),
    "denied": (glyphs.CROSS, "status-failed"),
    "open": ("?", "status-needs"),
    "closed": (glyphs.RING, "status-idle"),
}


def record_text(a: WorkerApproval, worker: str) -> Text:
    """ "You allowed Bash for wk-login", with the coordinator's reason under it."""
    rec = approval_record(a)
    mark, color = TONES[rec.tone]
    out = Text(f"{glyphs.sym(mark)} ", TOKENS[color])
    sentence = t(
        f"orch.approval.record.{rec.sentence}", tool=glyphs.clip(rec.tool, 60), task=worker
    )
    out.append(sentence, TOKENS["section-label"])
    if rec.reason:
        label = t(
            "orch.approval.reason_message" if rec.reason_as_message else "orch.approval.reason"
        )
        out.append(f"\n  {label}: {glyphs.clip(rec.reason, 160)}", TOKENS["section-label"])
    return out


def answers(a: WorkerApproval) -> set[str]:
    """What can be answered here. Some of Claude's warnings only a person at the worker's terminal
    may allow: then Deny and Open worker are left."""
    out = set(a.allowed_actions)
    if a.person_only and a.terminal_id:
        out.discard("allow")
    return out


class ApprovalStack(Vertical, can_focus=True):
    DEFAULT_CSS = """
    ApprovalStack { height: auto; display: none; background: $pane-sidebar; padding: 0 1;
        margin-top: 1; }
    ApprovalStack.-shown { display: block; }
    ApprovalStack:focus { background: $pane-row-focus; }
    ApprovalStack > #ap-card { height: auto; display: none; }
    ApprovalStack.-card > #ap-card { display: block; }
    ApprovalStack #ap-who { height: 1; color: $status-needs; }
    ApprovalStack #ap-title { height: auto; max-height: 2; text-style: bold; }
    ApprovalStack #ap-detail { height: auto; max-height: 2; background: $pane-main;
        padding: 0 1; }
    ApprovalStack #ap-reason { height: auto; max-height: 2; color: $text-muted; }
    ApprovalStack .-none { display: none; }
    ApprovalStack #ap-keys { height: 1; }
    ApprovalStack #ap-more { height: 1; color: $text-muted; }
    ApprovalStack #ap-terminal { height: auto; }
    /* a low window: one line until you go to it, so the input stays on screen */
    ApprovalStack.-low { margin-top: 0; }
    ApprovalStack.-folded #ap-title, ApprovalStack.-folded #ap-detail,
    ApprovalStack.-folded #ap-reason, ApprovalStack.-folded #ap-keys,
    ApprovalStack.-folded #ap-more { display: none; }
    """
    BINDINGS = [
        Binding("a", "allow", show=False),
        Binding("d", "deny", show=False),
        Binding("o", "open_worker", show=False),
        Binding("v", "show_next", show=False),
        Binding("escape", "leave", show=False),
    ]

    class OpenWorker(Message):
        def __init__(self, dispatch_id: str) -> None:
            super().__init__()
            self.dispatch_id = dispatch_id

    class Answered(Message):
        def __init__(self, approval: WorkerApproval) -> None:
            super().__init__()
            self.approval = approval

    class Stale(Message):
        pass

    def __init__(self, ctx: Any, **kw: Any) -> None:
        super().__init__(**kw)
        self.ctx = ctx
        self.all: list[tuple[WorkerApproval, str]] = []
        self.active: set[str] = set()
        self.current: str | None = None  # the approval on the card
        self.sending: dict[str, str] = {}  # approval id -> the decision on its way
        self._changed_at = 0.0
        self.low = False  # the window is too low for a whole card beside the rest

    def compose(self) -> ComposeResult:
        with Vertical(id="ap-card"):
            yield Static(id="ap-who", markup=False)
            yield Static(id="ap-title", markup=False)
            yield Static(id="ap-detail", markup=False)
            yield Static(id="ap-reason", markup=False)
            with Horizontal(id="ap-keys"):
                yield KeyAct("a", t("orch.approval.allow"), "allow", id="ap-allow")
                yield KeyAct("d", t("orch.approval.deny"), "deny", id="ap-deny")
                yield KeyAct("o", t("orch.approval.open_worker"), "open_worker", id="ap-open")
                yield KeyAct("v", t("orch.approval.show"), "show_next", id="ap-next")
                yield Static(id="ap-sending", markup=False, classes="-none")
            yield Static(id="ap-more", markup=False)
        yield Static(id="ap-terminal", markup=False)

    # ------------------------------------------------------------------ what is shown

    @property
    def open(self) -> list[tuple[WorkerApproval, str]]:
        """Open prompts, the newest first (NativeChatWorkerApprovals.tsx:140-147)."""
        rows = [(a, name) for a, name in self.all if a.state == "open"]
        return sorted(rows, key=lambda r: (-r[0].created_at, r[0].id))

    @property
    def terminal_only(self) -> list[tuple[WorkerApproval, str]]:
        """Still up in the worker's terminal, where alone it can be answered."""
        return [
            (a, name)
            for a, name in self.all
            if a.state != "open" and a.closed_by == "terminal-only" and a.dispatch_id in self.active
        ]

    @property
    def shown(self) -> bool:
        return bool(self.open or self.terminal_only)

    def receipts(self) -> list[tuple[str, int, Text]]:
        """Closed prompts for the transcript, each at the time it was asked."""
        pinned = {a.id for a, _ in self.terminal_only}
        return [
            (a.id, a.created_at, record_text(a, name))
            for a, name in sorted(self.all, key=lambda r: (r[0].created_at, r[0].id))
            if a.state != "open" and a.id not in pinned
        ]

    def show(self, approvals: list[tuple[WorkerApproval, str]], active: set[str]) -> None:
        self.all = list(approvals)
        self.active = set(active)
        rows = self.open
        ids = [a.id for a, _ in rows]
        if self.current not in ids:
            self.current = ids[0] if ids else None
            self._changed_at = time.monotonic()
        self._redraw()

    def _redraw(self) -> None:
        try:
            who = self.query_one("#ap-who", Static)
            title = self.query_one("#ap-title", Static)
            detail = self.query_one("#ap-detail", Static)
            reason = self.query_one("#ap-reason", Static)
            more = self.query_one("#ap-more", Static)
            sending = self.query_one("#ap-sending", Static)
            terminal = self.query_one("#ap-terminal", Static)
        except NoMatches:  # not composed yet
            return
        had_focus = self.has_focus
        self.set_class(self.shown, "-shown")
        rows = self.open
        at = next((r for r in rows if r[0].id == self.current), None)
        self.set_class(at is not None, "-card")
        folded = self.low and not had_focus
        self.set_class(self.low, "-low")
        self.set_class(folded, "-folded")
        if at is not None:
            a, name = at
            waiting = t("orch.approval.waiting", name=glyphs.clip(name, 40))
            if folded:
                waiting = f"{glyphs.clip(name, 26)} {glyphs.g(glyphs.SEP)} {plain_line(a.title)}"
                if len(rows) > 1:
                    waiting += f" (+{t('orch.approval.lines', count=len(rows) - 1)})"
                waiting = glyphs.clip(waiting, max(20, (self.size.width or 80) - 4))
            who.update(Text(f"? {waiting}"))
            title.update(Text(self._cut([plain_line(a.title)], 0)))
            lines, rest = plain_lines(a.detail, 2)
            detail.update(Text(self._cut(lines, rest)))
            detail.set_class(not lines, "-none")
            why = plain_line(a.reason)
            reason.update(Text(self._cut([why], 0)))
            reason.set_class(not why, "-none")
            busy = self.sending.get(a.id)
            for wid, shown in (
                ("#ap-allow", "allow" in answers(a) and not busy),
                ("#ap-deny", "deny" in answers(a) and not busy),
                ("#ap-open", not busy),
                ("#ap-next", len(rows) > 1 and not busy),
            ):
                self.query_one(wid).set_class(shown, "-shown")
            sending.update(t(f"orch.approval.sending.{busy}") if busy else "")
            sending.set_class(not busy, "-none")
            more.update(t("orch.approval.more", count=len(rows) - 1) if len(rows) > 1 else "")
            more.set_class(len(rows) < 2, "-none")
        lines_ = Text("\n").join(record_text(a, name) for a, name in self.terminal_only)
        if lines_.plain and at is None:
            lines_.append("   ")
            lines_.append_text(badge("o"))
            lines_.append(f" {t('orch.approval.open_worker')}")
        terminal.update(lines_)
        terminal.set_class(not lines_.plain, "-none")
        if had_focus and not self.shown:
            self.action_leave()

    def _cut(self, lines: list[str], rest: int) -> str:
        """At most two drawn lines in all, with how much is left out."""
        width = max(20, (self.size.width or 80) - 4)
        tail = f" (+{t('orch.approval.lines', count=rest)})" if rest else ""
        if len(lines) == 1 and cell_len(lines[0]) > width:
            # broken by width, not at words: what does not fit must end in "...", never vanish
            first = chop_cells(lines[0], width)[0]
            lines = [first, lines[0][len(first) :]]
        last = len(lines) - 1
        return "\n".join(
            glyphs.clip(s, width - cell_len(tail)) + tail if i == last else glyphs.clip(s, width)
            for i, s in enumerate(lines)
        )

    def on_resize(self) -> None:
        self._redraw()

    def on_focus(self) -> None:
        self._unfold(True)

    def on_blur(self) -> None:
        self._unfold(False)

    def _unfold(self, on: bool) -> None:
        """In a low window the card you answer takes the room of the dock and the chat's own card."""
        for w in self.ancestors:
            if w.id == "chat-view":
                w.set_class(on, "-answering")
        self._redraw()

    def status_hints(self) -> list[tuple[str, str]]:
        return [
            ("a", t("orch.approval.allow")),
            ("d", t("orch.approval.deny")),
            ("o", t("orch.approval.open_worker")),
            ("Esc", t("orch.dock.back")),
        ]

    # ------------------------------------------------------------------ answers

    def on_key_act_pressed(self, event: KeyAct.Pressed) -> None:
        event.stop()
        getattr(self, f"action_{event.action}")()

    def _at(self) -> WorkerApproval | None:
        return next((a for a, _ in self.open if a.id == self.current), None)

    def _answer(self, decision: str) -> None:
        a = self._at()
        if a is None or a.id in self.sending or decision not in answers(a):
            return
        if time.monotonic() - self._changed_at < GUARD_S:
            return  # this card just took another one's place
        self.sending[a.id] = decision
        self._redraw()
        self.run_worker(self._send(a, decision), group="approval")

    def action_allow(self) -> None:
        self._answer("allow")

    def action_deny(self) -> None:
        self._answer("deny")

    async def _send(self, a: WorkerApproval, decision: str) -> None:
        name = next((n for x, n in self.all if x.id == a.id), a.dispatch_id)
        params: dict[str, Any] = {"approval_id": a.id, "decision": decision}
        if decision == "deny":
            params["reason"] = OWNER_DENY_REASON
        try:
            res = await self.ctx.client.call("orchestration.approval-decide", params)
            closed = WorkerApproval.model_validate(res["approval"])
        except Exception as e:
            log.info("approval-decide %s failed: %s", a.id, e)
            self.sending.pop(a.id, None)
            if not self.is_attached:
                return
            detail = getattr(e, "message", None) or str(e) or type(e).__name__
            self.app.notify(
                t("orch.approval.failed", name=name, detail=detail),
                severity="warning",
                markup=False,
            )
            self._redraw()
            self.post_message(self.Stale())
            return
        self.sending.pop(a.id, None)
        if self.is_attached:
            self.post_message(self.Answered(closed))

    def action_open_worker(self) -> None:
        a = self._at() or next((a for a, _ in self.terminal_only), None)
        if a is not None:
            self.post_message(self.OpenWorker(a.dispatch_id))

    def action_show_next(self) -> None:
        ids = [a.id for a, _ in self.open]
        if len(ids) < 2 or self.current not in ids:
            return
        self.current = ids[(ids.index(self.current) + 1) % len(ids)]
        self._changed_at = time.monotonic()
        self._redraw()

    def action_leave(self) -> None:
        target: Widget | None = next(iter(self.screen.query("#chat-input")), None)
        self.screen.set_focus(target)

    def on_click(self) -> None:
        self.focus()
