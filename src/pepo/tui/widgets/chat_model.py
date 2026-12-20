"""Folds a chat's ChatEvents into display blocks (pure, no Textual), for ChatView.

docs/05 bot screen: a speaker label per run of messages ("you", the agent or bot name) with the
time dim on the right, consecutive tool calls folded into one line ("▸ 3 tool calls · Bash, Read"),
thinking dim and folded, permission / question lines that turn into their outcome, and a dim
"worked 12s" after each turn.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pepo.tui.i18n import t
from pepo.tui.plain import plain_text

from .chat_steps import StepFold, fold_steps, is_step_event, short_duration

CONNECTOR_LABELS = {
    "github": "GitHub",
    "slack": "Slack",
    "telegram": "Telegram",
    "linear": "Linear",
    "automation": "Automation",
    "look_around": "Look around",
    "tidy_up": "Tidy up",
    "suggestion": "Suggestion",
    "mail": "Mail",
    "group": "Group",
}


def kind_label(kind: str | None) -> str:
    return CONNECTOR_LABELS.get(str(kind or ""), str(kind or "").capitalize())


@dataclass
class ToolCall:
    tool_use_id: str
    name: str
    summary: str = ""
    result: str | None = None
    is_error: bool = False


@dataclass
class Block:
    """kind: speaker | text | tools | thinking | request | note, and in a bot chat also
    source (who asked, where) and steps (the folded tool calls of a turn)."""

    kind: str
    id: int
    text: str = ""
    speaker: str = ""  # speaker: "you" | "agent" | "other"
    at: int = 0
    queued: bool = False
    calls: list[ToolCall] = field(default_factory=list)
    expanded: bool = False
    style: str = ""  # note / request: "needs" | "done" | "failed" | "muted" | "interrupted"
    request_id: str | None = None
    # bot chat
    events: list[dict[str, Any]] = field(default_factory=list)  # steps: its step events
    turn: dict[str, Any] = field(default_factory=dict)  # steps: shared with the turn
    detail: bool = False  # steps: expanded with the raw commands
    source: dict[str, Any] | None = None  # source: data.source
    who: str = ""  # source: asker name
    extra: str = ""  # posted: the finished line


@dataclass
class OpenRequest:
    request_id: str
    kind: str  # "permission" | "question" | "connector"
    data: dict[str, Any]
    at: int


DECISION_KEYS = {
    "allow_once": "chat.decision.allow_once",
    "allow_session": "chat.decision.allow_session",
    "deny": "chat.decision.deny",
    "canceled": "chat.decision.canceled",
}


def fmt_duration(ms: int | None) -> str:
    s = max(0, int((ms or 0) / 1000))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m {s}s"
    h, m = divmod(m, 60)
    return f"{h}h {m}m"


class ChatModel:
    def __init__(self, agent_name: str = "claude", bot_mode: bool = False, now: Any = None) -> None:
        self.agent_name = agent_name
        self.bot_mode = bot_mode  # a bot chat: folded steps, source lines, posted lines
        self.now: Any = now or (lambda: 0)
        self.source: dict[str, Any] | None = None  # the newest message source (This chat)
        self._turn: dict[str, Any] = {}
        self._steps: Block | None = None  # the steps block that may still grow
        self._turn_note: Block | None = None
        self._open_posts: list[Block] = []
        self._step_of: dict[str, Block] = {}  # "tool:<tool_use_id>" / "req:<request_id>"
        self.blocks: list[Block] = []
        self.open: dict[str, OpenRequest] = {}
        self.last_seq = 0
        self.status = "idle"
        self._ids = 0
        self._speaker: str | None = None  # who spoke last ("you:<author>" or "agent")
        self._tools_open = False  # the last block is a tools block that may still grow
        self._calls: dict[str, tuple[Block, ToolCall]] = {}
        self._requests: dict[str, Block] = {}

    # ------------------------------------------------------------------ building

    def _new(self, kind: str, **kw: Any) -> Block:
        self._ids += 1
        b = Block(kind=kind, id=self._ids, **kw)
        self.blocks.append(b)
        if kind != "tools":
            self._tools_open = False
        if kind != "steps":
            self._steps = None
        return b

    def fold(self, b: Block) -> StepFold:
        return fold_steps(
            b.events,
            int(self.now()),
            started_at=b.turn.get("started_at"),
            duration_ms=b.turn.get("duration_ms"),
        )

    def current_step(self) -> str | None:
        """The label of the step in progress (header: "Writing the answer"), or None."""
        for b in reversed(self.blocks):
            if b.kind == "steps":
                for row in reversed(self.fold(b).steps):
                    if row.state == "running":
                        return row.label
                return None
        return None

    def steps_blocks(self) -> list[Block]:
        return [b for b in self.blocks if b.kind == "steps"]

    def _apply_bot(
        self, ev: dict[str, Any], kind: str, d: dict[str, Any], at: int, changed: list[Block]
    ) -> bool:
        """The bot chat's own folding. True when the event was handled."""
        if kind == "user_message":
            src = d.get("source") if isinstance(d.get("source"), dict) else None
            if self._turn.get("duration_ms") is not None or not self._turn:
                self._turn = {"started_at": None, "duration_ms": None}
            if src and src.get("kind") == "setup":
                # v2.7: pepo started this turn for setup (a new bot's greeting, an answered
                # connector offer): the chat shows the bot's answer only
                self._speaker = None
                return True
            if src:
                self.source = src
            text = d.get("display_text")
            text = str(d.get("text", "")) if text is None else str(text)
            if src and src.get("kind"):
                # pepo's own turns (automation, look_around, mail ...) have no asker: the chip
                # alone says where they come from
                who = t("chat.you") if src.get("is_owner") else (src.get("asker_name") or "")
                self._speaker = f"src:{at}"
                b = self._new("source", text=str(who), at=at, queued=bool(d.get("queued")))
                b.source = src
            else:
                who = d.get("author") or t("chat.you")
                if who == "owner":
                    who = t("chat.you")
                if d.get("via") == "bot.reply":
                    who = self.agent_name
                key = f"you:{who}"
                if self._speaker != key or d.get("queued"):
                    self._speaker = key
                    self._new(
                        "speaker", text=who, speaker="you", at=at, queued=bool(d.get("queued"))
                    )
            self._new("text", text=text, speaker="you", at=at)
            return True
        if kind == "turn_started":
            if self._turn.get("duration_ms") is not None or not self._turn:
                self._turn = {"started_at": None, "duration_ms": None}
            self._turn["started_at"] = at
            return False  # the shared code unqueues the speaker
        if kind in ("permission_request", "permission_resolved"):
            if kind == "permission_request":
                rid = str(d.get("request_id", ""))
                self.open[rid] = OpenRequest(rid, "permission", d, at)
            else:
                self.open.pop(str(d.get("request_id", "")), None)
            self._add_step_event(ev, at, changed)
            return True
        if kind in ("tool_use", "tool_result", "thinking") and is_step_event(ev):
            self._add_step_event(ev, at, changed)
            return True
        if kind == "posted":
            self._posted(d, at, changed)
            return True
        return False

    def _add_step_event(self, ev: dict[str, Any], at: int, changed: list[Block]) -> None:
        if not self._turn:
            self._turn = {"started_at": None, "duration_ms": None}
        b = self._step_owner(ev)
        if b is None:
            b = self._steps
        if b is None:
            b = self._new("steps", at=at)
            b.turn = self._turn
            self._steps = b
        else:
            changed.append(b)
        b.events.append(ev)
        d = ev.get("data") or {}
        if ev.get("kind") == "tool_use" and d.get("tool_use_id"):
            self._step_of[f"tool:{d['tool_use_id']}"] = b
        elif ev.get("kind") == "permission_request" and d.get("request_id"):
            self._step_of[f"req:{d['request_id']}"] = b

    def _step_owner(self, ev: dict[str, Any]) -> Block | None:
        """The steps block that already holds this event's tool call. A result or a permission
        decision can come after other blocks (a message typed while the tool waits): it belongs
        to the row already shown, not to a new, empty steps line."""
        d = ev.get("data") or {}
        kind = ev.get("kind")
        if kind == "tool_result":
            return self._step_of.get(f"tool:{d.get('tool_use_id')}")
        if kind == "permission_resolved":
            return self._step_of.get(f"req:{d.get('request_id')}")
        if kind == "permission_request":
            # request_id is the SDK's tool_use_id (contracts.models ChatEventKind)
            tid = d.get("tool_use_id") or d.get("request_id")
            return self._step_of.get(f"tool:{tid}")
        return None

    def _posted(self, d: dict[str, Any], at: int, changed: list[Block]) -> None:
        ok = d.get("ok", True)
        where = f"{kind_label(d.get('kind'))} {d.get('place_label') or ''}".strip()
        if not ok:
            err = d.get("error") or t("chat.turn_error")
            self._new(
                "note", text=t("chat.post_failed", where=where, error=err), style="failed", at=at
            )
            return
        b = self._turn_note
        if b is not None and b.kind == "note" and b.style == "muted" and b.id == self.blocks[-1].id:
            b.kind = "posted"  # the "worked" line on screen becomes the posted line
            changed.append(b)
        else:
            b = self._new("posted", style="muted", at=at)
            if self._turn.get("duration_ms") is None:
                self._open_posts.append(b)
        b.text = where
        b.turn = self._turn
        self._turn_note = None
        self._fill_posted(b)

    def _fill_posted(self, b: Block) -> None:
        text = t("chat.posted_to", where=b.text)
        ms = b.turn.get("duration_ms")
        if ms is not None:
            text += f" · {short_duration(ms)}"
            cost = b.turn.get("cost_usd")
            if cost:
                text += f" · ${cost:.2f}"
        b.extra = text

    def _agent_speaks(self, at: int) -> None:
        if self._speaker != "agent":
            self._speaker = "agent"
            self._new("speaker", text=self.agent_name, speaker="agent", at=at)

    def apply(self, ev: dict[str, Any]) -> tuple[list[Block], list[Block]]:
        """Fold one event (dict shaped like models.ChatEvent). Returns (added, changed) blocks.
        Events at or below last_seq are ignored (history and live pushes may overlap)."""
        seq = int(ev.get("seq") or 0)
        if seq and seq <= self.last_seq:
            return [], []
        if seq:
            self.last_seq = seq
        before = len(self.blocks)
        changed: list[Block] = []
        kind = ev.get("kind")
        d: dict[str, Any] = ev.get("data") or {}
        if kind != "question":  # its answers are keyed by the words as asked; the card cleans them
            d = plain_text(d)
            ev = {**ev, "data": d}
        at = int(ev.get("at") or 0)

        if self.bot_mode and self._apply_bot(ev, kind, d, at, changed):
            pass
        elif kind == "user_message":
            who = d.get("author") or t("chat.you")
            if who == "owner":
                who = t("chat.you")
            if d.get("via") == "bot.reply":
                who = self.agent_name
            key = f"you:{who}"
            if self._speaker != key or d.get("queued"):
                self._speaker = key
                self._new("speaker", text=who, speaker="you", at=at, queued=bool(d.get("queued")))
            self._new("text", text=str(d.get("text", "")), speaker="you", at=at)
        elif kind == "assistant_text":
            self._agent_speaks(at)
            self._new("text", text=str(d.get("text", "")), speaker="agent", at=at)
        elif kind == "thinking":
            self._agent_speaks(at)
            self._new("thinking", text=str(d.get("text", "")), at=at)
        elif kind == "tool_use" and d.get("name") == "AskUserQuestion":
            pass  # the question block shows it
        elif kind == "tool_use":
            self._agent_speaks(at)
            call = ToolCall(
                tool_use_id=str(d.get("tool_use_id", "")),
                name=str(d.get("name", "?")),
                summary=str(d.get("summary", "")),
            )
            if self._tools_open and self.blocks and self.blocks[-1].kind == "tools":
                b = self.blocks[-1]
                b.calls.append(call)
                changed.append(b)
            else:
                b = self._new("tools", at=at)
                b.calls.append(call)
                self._tools_open = True
            self._calls[call.tool_use_id] = (b, call)
        elif kind == "tool_result":
            hit = self._calls.get(str(d.get("tool_use_id", "")))
            if hit:
                b, call = hit
                call.result = str(d.get("text", ""))
                call.is_error = bool(d.get("is_error"))
                changed.append(b)
        elif kind in ("permission_request", "question"):
            self._agent_speaks(at)
            rid = str(d.get("request_id", ""))
            rk = "permission" if kind == "permission_request" else "question"
            self.open[rid] = OpenRequest(rid, rk, d, at)
            b = self._new("request", text=self._request_text(rk, d), style="needs", at=at)
            b.request_id = rid
            self._requests[rid] = b
        elif kind in ("permission_resolved", "question_answered"):
            rid = str(d.get("request_id", ""))
            req = self.open.pop(rid, None)
            b = self._requests.get(rid)
            if b is not None:
                b.text = self._resolved_text(kind, d, req)
                decision = d.get("decision")
                b.style = (
                    "failed"
                    if decision == "deny"
                    else "muted"
                    if decision == "canceled"
                    else "done"
                )
                changed.append(b)
        elif kind == "turn_finished":
            outcome = d.get("outcome")
            if self.bot_mode:
                if not self._turn:
                    self._turn = {"started_at": None, "duration_ms": None}
                ms = d.get("duration_ms")
                if ms is None and self._turn.get("started_at"):
                    ms = max(0, at - int(self._turn["started_at"]))
                self._turn["duration_ms"] = int(ms or 0)
                self._turn["cost_usd"] = d.get("cost_usd")
                changed += [b for b in self.blocks if b.kind == "steps" and b.turn is self._turn]
                for pb in self._open_posts:
                    self._fill_posted(pb)
                    changed.append(pb)
                posted_already = bool(self._open_posts)
                self._open_posts = []
            if outcome == "success":
                text = t("chat.worked", duration=fmt_duration(d.get("duration_ms")))
                cost = d.get("cost_usd")
                if cost:
                    text += f" · ${cost:.2f}"
                style = "muted"
            elif outcome in ("cancellation", "interruption", "superseded"):
                text, style = t("chat.turn_interrupted"), "interrupted"
            else:
                err = d.get("error") or t("chat.turn_error")
                text, style = t("chat.turn_failed", error=err), "failed"
            if not (self.bot_mode and posted_already and style == "muted"):
                note = self._new("note", text=text, style=style, at=at)
                self._turn_note = note if self.bot_mode and style == "muted" else None
            self._speaker = None
        elif kind == "turn_started":
            for b in self.blocks:
                if b.kind in ("speaker", "source") and b.queued:
                    b.queued = False
                    changed.append(b)
                    break
            n = int(d.get("automation_results") or 0)
            if n:
                # v2.5: the owner's message carried notes (pepo.chat.notes).
                # tmp/orca/src/shared/bots/bot-automation-result-note.ts:43-51
                key = "chat.sent_with_one" if n == 1 else "chat.sent_with_many"
                self._new("note", text=t(key, count=n), style="muted", at=at)
        elif kind == "system" and isinstance(d.get("connector_offer"), dict):
            offer = d["connector_offer"]  # v2.7, pepo.connectors.offers
            rid = str(offer.get("offer_id", ""))
            self.open[rid] = OpenRequest(rid, "connector", offer, at)
            b = self._new("request", text=self._request_text("connector", offer), at=at)
            b.style, b.request_id = "needs", rid
            self._requests[rid] = b
        elif kind == "system" and isinstance(d.get("connector_offer_resolved"), dict):
            done = d["connector_offer_resolved"]
            rid = str(done.get("offer_id", ""))
            self.open.pop(rid, None)
            b = self._requests.get(rid)
            if b is not None:
                ok = done.get("outcome") == "connected"
                b.text = t(
                    "connect.done" if ok else "connect.skipped",
                    service=kind_label(done.get("kind")),
                )
                b.style = "done" if ok else "muted"
                changed.append(b)
        elif kind == "system":
            self._new("note", text=str(d.get("text", "")), style="muted", at=at)
        elif kind == "status":
            self.status = str(d.get("status", self.status))
        added = self.blocks[before:]
        return added, [b for b in changed if b not in added]

    @staticmethod
    def _request_text(kind: str, d: dict[str, Any]) -> str:
        if kind == "permission":
            summary = d.get("summary") or ""
            return f"{d.get('tool_name', '?')} {summary}".strip()
        if kind == "connector":
            return t("connect.title_kind", service=kind_label(d.get("kind")))
        qs = d.get("questions") or [{}]
        return str(qs[0].get("text") or t("chat.question"))

    @staticmethod
    def _resolved_text(kind: str, d: dict[str, Any], req: OpenRequest | None) -> str:
        what = ""
        if req is not None:
            what = ChatModel._request_text(req.kind, req.data)
        if kind == "question_answered":
            answers = d.get("answers") or {}
            shown = "; ".join(
                ", ".join(v) if isinstance(v, list) else str(v) for v in answers.values()
            )
            return f"{what} > {shown}" if what else shown
        decision = str(d.get("decision", ""))
        text = t(DECISION_KEYS[decision]) if decision in DECISION_KEYS else decision
        if d.get("message") and decision == "deny":
            text += f": {d['message']}"
        return f"{what} · {text}" if what else text

    # ------------------------------------------------------------------ reads

    def oldest_open(self) -> OpenRequest | None:
        return next(iter(self.open.values()), None)

    def toggle_all(self, expanded: bool) -> list[Block]:
        out = []
        for b in self.blocks:
            if b.kind in ("tools", "thinking", "steps") and b.expanded != expanded:
                b.detail = False
                b.expanded = expanded
                out.append(b)
        return out
