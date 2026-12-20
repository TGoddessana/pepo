"""ChatView: one structured chat session (agent-session and bot-chat tabs), docs/05 bot screen.

Speaker labels instead of bubbles, dim meta on the right, messages capped at 72 columns, tool
calls folded to one line (click or ^O to expand), thinking dim and folded, permission and question
cards above the input, the input with permission mode and model under it. Esc interrupts.
Live through ctx.on_event(["chat.event"]); history first, then pushes newer than its last seq;
after a daemon reconnect (ext.RECONNECTED) it fetches what it missed.
Lane I's worker dock and other ext.REGISTRY.chat_addons render under the messages.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import time
from typing import Any

from rich.console import Console, ConsoleOptions, RenderResult
from rich.measure import Measurement
from rich.style import Style
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Input, Static

from pepo.tui import ext, glyphs
from pepo.tui.i18n import t
from pepo.tui.theme import TOKENS
from pepo.tui.widgets.bot_face import BotFace, name_style, norm_state
from pepo.tui.widgets.rows import two_sided

from .chat_cards import ConnectorCard, PermissionCard, QuestionCard
from .chat_model import Block, ChatModel, kind_label
from .chat_side import CONNECTOR_KINDS, ChatSide, side_info
from .chat_steps import short_duration
from .worker_dock import LOW_BELOW, WorkerDock
from .worker_strip import WorkerStrip

log = logging.getLogger("pepo.tui.chat")

TEXT_WIDTH = 72
HISTORY_LIMIT = 2000

STATUS_CLASS = {
    "working": "st-working",
    "waiting": "st-needs",
    "blocked": "st-needs",
    "done": "st-done",
    "failed": "st-failed",
    "interrupted": "st-idle",
    "idle": "st-idle",
}
STATUS_MARK = {
    "working": "●",
    "waiting": "!",
    "blocked": "!",
    "done": "✓",
    "failed": "✗",
    "interrupted": "○",
    "idle": "○",
}
NOTE_MARK = {"done": "✓", "failed": "✗", "muted": "·", "needs": "!", "interrupted": "○"}
WIDE = 110  # the This chat column needs this many cells; narrower hides it
STEP_MARK = {"done": glyphs.CHECK, "failed": glyphs.CROSS, "running": glyphs.POINT}
STEP_STYLE = {"done": "status-done", "failed": "status-failed", "running": "status-working"}


def open_url(url: str) -> None:
    """Open a link in the user's browser without waiting for it. Only http(s): the url comes
    from outside (a connector's place), and `open` would run a file:// path or an app scheme, or
    read "-a ..." as its own option."""
    if not url.lower().startswith(("https://", "http://")):
        log.info("not opening %r: not a web link", url[:80])
        return
    cmd = "open" if sys.platform == "darwin" else "xdg-open"
    try:
        subprocess.Popen(
            [cmd, url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as e:
        log.warning("could not open %s: %s", url, e)


def clock(at_ms: int) -> str:
    return time.strftime("%H:%M", time.localtime(at_ms / 1000)) if at_ms else ""


class Hanging:
    """Lines whose wrapped rest starts under their text, not at column 0: each part is a lead
    (`▸ `, `! `, `  ● `) printed once and a body whose every wrapped line is indented by the
    lead's width. Wrapping happens at render time, at the width the widget really has."""

    def __init__(self, *parts: tuple[Text, Text]) -> None:
        self.parts = parts

    def lines(self, console: Console, width: int) -> list[Text]:
        out: list[Text] = []
        for lead, body in self.parts:
            pad = lead.cell_len
            wrapped = body.wrap(console, max(1, width - pad), overflow="fold") or [Text()]
            for i, line in enumerate(wrapped):
                row = lead.copy() if i == 0 else Text(" " * pad)
                row.append_text(line)
                row.end = "\n"
                out.append(row)
        return out

    def __str__(self) -> str:
        """The text before wrapping, one line per part (as str(Text) gives)."""
        return "\n".join(lead.plain + body.plain for lead, body in self.parts)

    def plain(self, width: int) -> str:
        """The wrapped lines as plain text (tests)."""
        console = Console(width=width, legacy_windows=False)
        return "\n".join(r.plain.rstrip() for r in self.lines(console, width))

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        yield from self.lines(console, options.max_width)

    def __rich_measure__(self, console: Console, options: ConsoleOptions) -> Measurement:
        widest = max((lead.cell_len + body.cell_len for lead, body in self.parts), default=0)
        return Measurement(min(widest, 1), min(widest, options.max_width))


class WorkerReceipt(Static):
    """How a worker's permission prompt closed, in the transcript where it was asked."""

    DEFAULT_CSS = "WorkerReceipt { height: auto; max-width: 76; padding: 0 0 0 2; }"

    def __init__(self, approval_id: str, at: int, text: Text) -> None:
        super().__init__(text)
        self.approval_id = approval_id
        self.at = at
        self.text = text


class BlockView(Widget):
    """One block of the transcript; re-renders from its Block when the model changes it."""

    DEFAULT_CSS = """
    BlockView { height: auto; max-width: 76; padding: 0 0 0 2; }
    BlockView.speaker { padding: 0; margin-top: 1; text-style: bold; }
    BlockView.speaker-you { color: $speaker-you; }
    BlockView.speaker-agent { color: $speaker-bot; }
    BlockView.tools { color: $speaker-tool; }
    BlockView.thinking { color: $text-disabled; text-style: italic; }
    BlockView.note { color: $text-muted; }
    BlockView.posted { color: $text-muted; }
    BlockView.source { margin-top: 1; padding: 0; }
    BlockView.steps { color: $speaker-tool; }
    BlockView.request { color: $text-muted; }
    BlockView.st-needs { color: $status-needs; }
    BlockView.st-failed { color: $status-failed; }
    BlockView.st-done { color: $status-done; }
    BlockView.st-interrupted { color: $status-needs; }
    """

    def __init__(self, block: Block, model: ChatModel | None = None) -> None:
        super().__init__(id=f"blk-{block.id}")
        self.block = block
        self.model = model
        self._sync_classes()

    def _sync_classes(self) -> None:
        b = self.block
        self.set_classes(b.kind)
        if b.kind == "speaker":
            self.add_class(f"speaker-{b.speaker}")
        if b.kind in ("note", "request") and b.style and b.style != "muted":
            self.add_class(f"st-{b.style}")

    def update_block(self) -> None:
        self._sync_classes()
        self.refresh(layout=True)

    def on_click(self, event: events.Click) -> None:
        if self.block.kind == "steps":
            cycle_steps(self.block)
            self.refresh(layout=True)
        elif self.block.kind in ("tools", "thinking"):
            self.block.expanded = not self.block.expanded
            self.refresh(layout=True)

    def render(self) -> Text | Hanging:
        b = self.block
        width = max(10, min(self.size.width or TEXT_WIDTH, TEXT_WIDTH + 2))
        if b.kind == "speaker":
            meta = clock(b.at)
            if b.queued:
                meta = (
                    f"{t('chat.queued')} {glyphs.g(glyphs.SEP)} {meta}"
                    if meta
                    else t("chat.queued")
                )
            return two_sided(Text(b.text), Text(meta, style="not bold dim"), width)
        if b.kind == "text":
            return Text(b.text)
        if b.kind == "source":
            return self._render_source(b, width)
        if b.kind == "steps":
            return self._render_steps(b)
        if b.kind == "posted":
            return Text(glyphs.sym(b.extra or b.text))
        if b.kind == "thinking":
            mark = glyphs.g(glyphs.NEXT)
            if b.expanded:
                return Text(f"{mark} {b.text}")
            return Text(f"{mark} {t('chat.thinking')}")
        if b.kind == "tools":
            return self._render_tools(b)
        if b.kind == "request":
            mark = glyphs.sym(NOTE_MARK.get(b.style, "!"))
            return Hanging((Text(f"{mark} "), Text(b.text)))
        return Text(glyphs.sym(b.text))

    def _render_source(self, b: Block, width: int) -> Text:
        """ "[GitHub · poor-code#2] you · 01:45": the chip says where the message came from."""
        src = b.source or {}
        chip = kind_label(src.get("kind"))
        place = src.get("place_label") or src.get("label")
        if place:
            chip += f" {glyphs.g(glyphs.SEP)} {place}"
        out = Text(f" {chip} ", style=Style(bgcolor=TOKENS["pane-bar"]))
        if b.text:
            out.append(f" {b.text}", style=Style(bold=True))
        meta = [clock(b.at)] if b.at else []
        if b.queued:
            meta.insert(0, t("chat.queued"))
        if meta:
            out.append(f" {glyphs.g(glyphs.SEP)} " + f" {glyphs.g(glyphs.SEP)} ".join(meta), "dim")
        return out

    def _render_steps(self, b: Block) -> Hanging:
        """Folded: "scout worked - 3 steps - 8m  > show". Expanded: a row per step, the
        permission record beside it, and (second level) the raw command under it."""
        assert self.model is not None
        fold = self.model.fold(b)
        name = self.model.agent_name
        sep = glyphs.g(glyphs.SEP)
        n = len(fold.steps)
        steps = t("chat.step_one") if n == 1 else t("chat.step_many", count=n)
        dur = short_duration(fold.duration_ms)
        if n == 0:
            line = t("chat.steps_thought", name=name, duration=dur)
        else:
            key = "chat.steps_running" if fold.running else "chat.steps_done"
            line = t(key, name=name, steps=steps, duration=dur)
        head = Text()
        head.append(name, style=name_style(name))
        head.append(glyphs.sym(line[len(name) :]))
        head.append(
            f"  {glyphs.g(glyphs.POINT)} {t('chat.hide' if b.expanded else 'chat.show')}",
            style="dim",
        )
        parts: list[tuple[Text, Text]] = [(Text(""), head)]
        if not b.expanded:
            return Hanging(*parts)
        for row in fold.steps:
            lead = Text(
                f"  {glyphs.g(STEP_MARK[row.state])} ",
                style=Style(color=TOKENS[STEP_STYLE[row.state]]),
            )
            body = Text(glyphs.plain(row.label))
            rec = _record_text(row.record, row.message)
            if rec:
                body.append(f" {sep} {rec}", style="dim")
            parts.append((lead, body))
            if b.detail and row.command:
                parts.append((Text("      "), Text(row.command, style="dim")))
        return Hanging(*parts)

    def _render_tools(self, b: Block) -> Hanging:
        """Folded: one head line (`▸ Bash  <summary>  running`); a long one wraps under its
        text. Expanded: each call and the first line of its result under it."""
        calls = b.calls
        running = any(c.result is None for c in calls)
        failed = any(c.is_error for c in calls)
        arrow = glyphs.g(glyphs.NEXT if b.expanded else glyphs.POINT)
        if len(calls) == 1:
            c = calls[0]
            head = Text(c.name)
            if c.summary:
                head.append(f"  {c.summary}", style="dim")
        else:
            names: list[str] = []
            for c in calls:
                if c.name not in names:
                    names.append(c.name)
            head = Text(f"{t('chat.tool_calls', count=len(calls))} · {', '.join(names)}")
        if running:
            head.append(f"  {t('chat.running')}", style="dim")
        elif failed:
            head.append(f"  {t('chat.tool_failed')}", style="red")
        parts: list[tuple[Text, Text]] = [(Text(f"{arrow} "), head)]
        if not b.expanded:
            return Hanging(*parts)
        for c in calls:
            call = Text(c.name)
            if c.summary:
                call.append(f"({c.summary})", style="dim")
            parts.append((Text(f"  {glyphs.g(glyphs.DOT)} "), call))
            if c.result is not None:
                lines = c.result.splitlines() or [""]
                first = lines[0] + (f"  (+{len(lines) - 1} lines)" if len(lines) > 1 else "")
                style = "red" if c.is_error else "dim"
                parts.append(
                    (Text(f"    {glyphs.g(glyphs.NEXT)} ", style=style), Text(first, style=style))
                )
        return Hanging(*parts)


def _record_text(record: str | None, message: str | None) -> str:
    """The permission record beside a step, in dim words."""
    if not record:
        return ""
    if record == "deny":
        return t("chat.rec.deny_why", message=message) if message else t("chat.rec.deny")
    key = f"chat.rec.{record}"
    return t(key) if record in ("allow_once", "allow_session", "canceled", "waiting") else record


def cycle_steps(b: Block) -> None:
    """folded -> the rows -> the rows with the raw commands -> folded."""
    if not b.expanded:
        b.expanded = True
    elif not b.detail:
        b.detail = True
    else:
        b.expanded = False
        b.detail = False


class ChatView(Vertical):
    DEFAULT_CSS = """
    ChatView { height: 1fr; background: $pane-main; }
    ChatView #chat-header { height: 1; background: $pane-bar; padding: 0 1; }
    ChatView.-bot #chat-header { height: 3; padding: 0 1; }
    ChatView #chat-head-text { width: 1fr; height: auto; }
    ChatView.-bot #chat-head-text { padding: 0 1; }
    ChatView #chat-title { width: 1fr; }
    ChatView #chat-sub { height: auto; color: $text-muted; }
    ChatView #chat-sub.-none { display: none; }
    ChatView #chat-status { width: auto; }
    ChatView #chat-body { height: 1fr; }
    ChatView #chat-main { width: 1fr; height: 1fr; }
    ChatView.-narrow ChatSide { display: none; }
    ChatView #chat-hint { height: 1; color: $text-disabled; padding: 0 2; }
    ChatView #chat-hint.-none { display: none; }
    ChatView #chat-log { height: 1fr; padding: 0 1; scrollbar-size-vertical: 1; }
    ChatView #chat-addons { height: auto; padding: 0 1; }
    ChatView #chat-cards { height: auto; padding: 0 1; }
    /* a low window: answering a worker's prompt takes the place of the other cards */
    ChatView.-low.-answering #chat-cards, ChatView.-low.-answering #dock-list { display: none; }
    ChatView #chat-input { margin: 1 1 0 1; max-width: 78; height: 1; border: none; padding: 0 1;
        background: $pane-sidebar; }
    ChatView #chat-input:focus { border: none; background: $pane-row-focus; }
    ChatView #chat-input-meta { height: 1; color: $text-muted; padding: 0 2; }
    ChatView .chat-empty { color: $text-muted; padding: 1 2; }
    """

    BINDINGS = [
        Binding("escape", "interrupt", t("chat.key_interrupt")),
        Binding("ctrl+o", "toggle_fold", t("chat.key_expand")),
        Binding("tab", "cycle_steps", t("chat.key_steps"), show=False),
        Binding("o", "open_source", t("chat.key_open", kind=""), show=False),
    ]

    def __init__(self, ctx: ext.ViewContext, kind: str = "agent-session") -> None:
        super().__init__(id="chat-view")
        self.ctx = ctx
        self.kind = kind
        self.chat_id = ctx.target
        self.chat: dict[str, Any] = {}
        self.model = ChatModel(bot_mode=kind == "bot-chat", now=ctx.now)
        self._card_lock = asyncio.Lock()
        self.loaded = False
        self._pending: list[dict[str, Any]] = []
        self._off: Any = None
        self._card_rid: str | None = None
        self._expanded = False
        self.bot_name: str | None = None
        self.bot_chat: dict[str, Any] = {}  # the BotChat row of this chat
        self.purpose: str | None = None
        self.items: list[dict[str, Any]] = []
        self._receipts: list[tuple[str, int, Text]] = []  # closed prompts of this chat's workers
        self._receipt_lock = asyncio.Lock()
        if kind == "bot-chat":
            self.add_class("-bot")

    # ------------------------------------------------------------------ compose

    def compose(self) -> ComposeResult:
        with Horizontal(id="chat-header"):
            if self.kind == "bot-chat":
                yield BotFace("bot", "resting", id="chat-face")
            with Vertical(id="chat-head-text"):
                yield Static(id="chat-title")
                yield Static(id="chat-sub", classes="-none")
            yield Static(id="chat-status")
        yield WorkerStrip(chat_id=self.chat_id)  # a chat worker's: when it closes
        with Horizontal(id="chat-body"):
            with Vertical(id="chat-main"):
                yield VerticalScroll(id="chat-log")
                with Vertical(id="chat-addons"):
                    for factory in ext.REGISTRY.chat_addons:
                        try:
                            w = factory(self.ctx, self.chat_id)
                        except Exception:
                            log.exception("chat addon failed")
                            continue
                        if w is not None:
                            yield w
                yield Vertical(id="chat-cards")
                yield Input(placeholder=t("chat.placeholder"), id="chat-input")
                yield Static(id="chat-hint", classes="-none")
                yield Static(id="chat-input-meta")
            if self.kind == "bot-chat":
                yield ChatSide()

    async def on_mount(self) -> None:
        self._off = self.ctx.on_event(["chat.event", ext.RECONNECTED], self._on_event)
        self.run_worker(self._load(), exclusive=True, group="chat-load")
        if self.kind == "bot-chat":
            self.set_interval(10, self._tick)

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.width < WIDE, "-narrow")
        self.set_class(self.app.size.height < LOW_BELOW, "-low")

    def _tick(self) -> None:
        """A turn in progress shows its time so far: redraw the steps lines."""
        log_area = self.query_one("#chat-log", VerticalScroll)
        for b in self.model.steps_blocks():
            if b.turn.get("duration_ms") is None:
                for w in log_area.query(f"#blk-{b.id}"):
                    if isinstance(w, BlockView):
                        w.update_block()

    def on_unmount(self) -> None:
        if self._off:
            self._off()

    async def _history(self, after: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """(chat, events after `after`). chat.history returns the oldest `limit` events after
        after_seq: page until the end, so a long chat shows its latest events, not a gap."""
        history: list[dict[str, Any]] = []
        while True:
            res = await self.ctx.client.call(
                "chat.history",
                {"chat_id": self.chat_id, "after_seq": after, "limit": HISTORY_LIMIT},
            )
            page = list(res.get("events") or [])
            history += page
            if len(page) < HISTORY_LIMIT or not page:
                return res.get("chat") or {}, history
            after = int(page[-1].get("seq") or 0)

    async def reconnected(self) -> None:
        """After a daemon reconnect: pushes sent while it was away are lost, so fetch what came
        after the last event shown (the model skips anything already applied)."""
        if not self.loaded:
            return
        try:
            chat, events_ = await self._history(self.model.last_seq)
        except Exception as e:
            log.warning("chat.history after reconnect failed: %s", e)
            return
        if chat:
            self.chat = chat
            self.model.status = chat.get("status", self.model.status)
        await self._apply(events_)

    async def _load(self) -> None:
        try:
            chat, history = await self._history(0)
        except Exception as e:
            log.warning("chat.history failed: %s", e)
            log_area = self.query_one("#chat-log", VerticalScroll)
            await log_area.mount(Static(t("chat.not_found", id=self.chat_id), classes="chat-empty"))
            self.loaded = True
            return
        self.chat = chat
        if self.kind == "bot-chat":
            self.bot_name = await self._bot_name()
            await self._load_bot()
            inp = self.query_one("#chat-input", Input)
            inp.placeholder = t("chat.placeholder_bot", name=self._agent_name())
        self.model.agent_name = self._agent_name()
        self.model.status = self.chat.get("status", "idle")
        events_ = history + self._pending
        self._pending = []
        await self._apply(events_)
        # Pushes that arrived while _apply awaited the mounts were buffered too: drain them before
        # going live, or they are lost (a permission card would never show).
        while self._pending:
            more, self._pending = self._pending, []
            await self._apply(more)
        self.loaded = True
        await self._place_receipts()

    async def _bot_name(self) -> str | None:
        """The bot whose folder this chat runs in (a bot chat's cwd is the bot's home folder)."""
        try:
            bots = (await self.ctx.client.call("bot.list", {})).get("bots", [])
        except Exception:
            return None
        cwd = str(self.chat.get("cwd", "")).rstrip("/")
        for b in bots:
            if b.get("folder") and os.path.basename(cwd) == b["folder"]:
                return str(b["name"])
        return None

    async def _load_bot(self) -> None:
        """The bot's purpose (bot.overview), this chat's BotChat row (bot.get) and its items
        (bot.item.list). Each is optional: a daemon without one just shows less."""
        ref = self.bot_name
        if not ref:
            return
        c = self.ctx.client
        try:
            ov = (await c.call("bot.overview", {"bot": ref})).get("bots") or []
            if ov:
                self.purpose = ov[0].get("purpose")
        except Exception as e:
            log.info("bot.overview unavailable: %s", e)
        try:
            detail = await c.call("bot.get", {"bot": ref})
            for bc in detail.get("chats") or []:
                if bc.get("chat_session_id") == self.chat_id:
                    self.bot_chat = bc
        except Exception as e:
            log.info("bot.get unavailable: %s", e)
        try:
            items = (await c.call("bot.item.list", {"bot": ref, "include_closed": True})).get(
                "items"
            )
            bc_id = self.bot_chat.get("id")
            self.items = [i for i in items or [] if bc_id and i.get("chat_id") == bc_id]
        except Exception as e:
            log.info("bot.item.list unavailable: %s", e)

    def _agent_name(self) -> str:
        if self.kind == "bot-chat":
            name = getattr(self, "bot_name", None) or self.chat.get("title")
            if name:
                return str(name)
        return str(self.chat.get("agent") or "claude")

    # ------------------------------------------------------------------ events

    async def _on_event(self, topic: str, data: dict[str, Any]) -> None:
        if topic == ext.RECONNECTED:
            await self.reconnected()
            return
        ev = data.get("event") or {}
        if ev.get("chat_id") != self.chat_id:
            return
        if not self.loaded:
            self._pending.append(ev)
            return
        if data.get("chat_status"):
            self.model.status = data["chat_status"]
        await self._apply([ev])

    async def _apply(self, evs: list[dict[str, Any]]) -> None:
        log_area = self.query_one("#chat-log", VerticalScroll)
        added: list[Block] = []
        changed: list[Block] = []
        for ev in evs:
            a, c = self.model.apply(ev)
            added += a
            changed += [b for b in c if b not in added]
        at_bottom = log_area.scroll_offset.y >= log_area.max_scroll_y - 1
        if added:
            await log_area.mount_all([BlockView(b, self.model) for b in added])
        for b in changed:
            for w in log_area.query(f"#blk-{b.id}"):
                if isinstance(w, BlockView):
                    w.update_block()
        self._render_header()
        await self._sync_card()
        if at_bottom:
            log_area.scroll_end(animate=False)

    # ------------------------------------------------------------------ workers' prompts

    async def on_worker_dock_receipts(self, event: WorkerDock.Receipts) -> None:
        event.stop()
        self._receipts = event.rows
        if self.loaded:
            await self._place_receipts()

    async def _place_receipts(self) -> None:
        """One line per closed prompt of this chat's workers, before the first message that came
        after it was asked (orca: NativeChatWorkerApprovalTimeline)."""
        async with self._receipt_lock:
            log_area = self.query_one("#chat-log", VerticalScroll)
            at_bottom = log_area.scroll_offset.y >= log_area.max_scroll_y - 1
            have = {w.approval_id: w for w in log_area.query(WorkerReceipt)}
            for gone in have.keys() - {aid for aid, _, _ in self._receipts}:
                await have[gone].remove()  # its records were deleted (orchestration reset)
            for aid, at, text in self._receipts:
                old = have.get(aid)
                if old is not None:
                    if old.text != text:
                        old.text = text
                        old.update(text)
                    continue
                after = None
                for w in log_area.children:
                    when = w.block.at if isinstance(w, BlockView) else getattr(w, "at", 0)
                    if when and when > at:
                        break
                    after = w
                line = WorkerReceipt(aid, at, text)
                if after is not None:
                    await log_area.mount(line, after=after)
                else:
                    await log_area.mount(line, before=0 if log_area.children else None)
            if at_bottom:
                log_area.scroll_end(animate=False)

    # ------------------------------------------------------------------ header, input meta

    def _bot_state(self) -> str:
        status = self.model.status
        if self.model.open or status in ("waiting", "blocked"):
            return "needs_you"
        return "working" if status == "working" else "resting"

    def _thread_line(self) -> str:
        """ "GitHub thread - example-dev/poor-code#2" (from the newest message source and the
        chat's title), or "Home Chat"."""
        src = self._outside_source()
        bc = self.bot_chat
        if bc.get("kind") == "home":
            return t("chat.home_chat")
        if src.get("kind") or bc.get("kind") == "thread":
            kind = kind_label(src.get("kind")) if src.get("kind") else ""
            ref = str(bc.get("title") or self.chat.get("title") or src.get("place_label") or "")
            if " · " in ref:  # "example-dev/poor-code#2 · GitHub": the kind is said before
                head, _, tail = ref.rpartition(" · ")
                kind = kind or tail
                ref = head
            return glyphs.sym(t("chat.thread_line", kind=kind, ref=ref)) if kind else ref
        return ""

    def _outside_source(self) -> dict[str, Any]:
        """The newest message source when it is a service (GitHub, Slack ...). pepo's own turns
        (automation, look_around, mail ...) also carry a source, but they are no thread. A thread
        chat whose messages predate contracts 2.6 (no source) still names its service: from the
        BotChat title, "#general · Slack" (hands-on check 2026-12-12: the column said Home Chat)."""
        src = self.model.source or {}
        if src.get("kind") in CONNECTOR_KINDS:
            return src
        if self.bot_chat.get("kind") == "thread":
            title = str(self.bot_chat.get("title") or self.chat.get("title") or "")
            place, _, tail = title.rpartition(" · ")
            kind = next((k for k in CONNECTOR_KINDS if kind_label(k) == tail), None)
            if kind and place:
                return {"kind": kind, "place_label": place}
        return {}

    def _kind_label(self) -> str:
        src = self._outside_source()
        if src.get("kind"):
            return kind_label(src["kind"])
        label = str(self.bot_chat.get("place_label") or "")
        return label.rpartition(" · ")[2] if " · " in label else ""

    def _render_header(self) -> None:
        status = self.model.status
        if self.kind == "bot-chat":
            name = self._agent_name()
            state = norm_state(self._bot_state())
            left = Text(name, style=name_style(name, state))
            if self.purpose:
                left.append(f"  {glyphs.plain(self.purpose)}", style="dim")
            face = self.query_one("#chat-face", BotFace)
            face.set_name(name)
            face.set_state(state)
            sub = self.query_one("#chat-sub", Static)
            line = self._thread_line()
            sub.update(Text(line))
            sub.set_class(not line, "-none")
            st = self.query_one("#chat-status", Static)
            if state == "working":
                words = glyphs.plain(self.model.current_step() or t("bots_ui.state.working"))
            else:
                words = t(f"bots_ui.state.{state}")
            st.set_classes({"working": "st-working", "needs_you": "st-needs"}.get(state, "st-idle"))
            mark = glyphs.g(glyphs.RING if state == "resting" else glyphs.DOT)
            st.update(Text(f"{mark} {words}"))
            self._render_side()
        else:
            name = self.chat.get("title") or os.path.basename(
                str(self.chat.get("cwd", "")).rstrip("/")
            )
            left = Text(str(name or self.chat_id), style="bold")
            left.append(f" · {self.chat.get('agent', 'claude')}", style="dim")
            mark = glyphs.g(STATUS_MARK.get(status, "○"))
            st = self.query_one("#chat-status", Static)
            st.set_classes(STATUS_CLASS.get(status, ""))
            st.update(f"{mark} {t('chat.status.' + status)}")
        self.query_one("#chat-title", Static).update(left)
        mode = self.chat.get("permission_mode") or "default"
        sep = glyphs.g(glyphs.SEP)
        meta = f"{t('chat.mode.' + mode)} {sep} {self.chat.get('model') or t('chat.default_model')}"
        meta += f"   esc {t('chat.key_stop' if self.kind == 'bot-chat' else 'chat.key_interrupt')}"
        if self.kind == "bot-chat":
            if self.model.steps_blocks():
                meta += f"   tab {t('chat.key_steps')}"
            url = (self.model.source or {}).get("url")
            if url:
                meta += f"   o {t('chat.key_open', kind=self._kind_label() or 'link')}"
            hint = self.query_one("#chat-hint", Static)
            kind = self._kind_label()
            thread = self.bot_chat.get("kind") != "home" and (
                bool(self._outside_source()) or self.bot_chat.get("kind") == "thread"
            )
            hint.update(t("chat.hint_thread", kind=kind) if thread and kind else "")
            hint.set_class(not (thread and kind), "-none")
        self.query_one("#chat-input-meta", Static).update(meta)

    def _render_side(self) -> None:
        try:
            side = self.query_one(ChatSide)
        except Exception:
            return
        home = self.bot_chat.get("kind") == "home" and not self.model.source
        src = self._outside_source() or self.model.source
        side.show(side_info(None if home else src, self.items))

    # ------------------------------------------------------------------ cards

    async def _sync_card(self) -> None:
        # serialized: overlapping calls (a push and a reconnect reload) would mount two cards
        async with self._card_lock:
            await self._sync_card_now()

    async def _sync_card_now(self) -> None:
        req = self.model.oldest_open()
        rid = req.request_id if req else None
        if rid == self._card_rid:
            return
        box = self.query_one("#chat-cards", Vertical)
        await box.remove_children()
        self._card_rid = rid
        if req is None:
            return
        source = self._agent_name()
        if req.kind == "permission":
            card: Widget = PermissionCard(rid, req.data, source, id="chat-card")
        elif req.kind == "connector":
            card = ConnectorCard(rid, req.data, source, id="chat-card")
        else:
            card = QuestionCard(rid, req.data, source, id="chat-card")
        await box.mount(card)
        inp = self.query_one("#chat-input", Input)
        if not inp.value and self._may_take_focus():
            card.focus()

    def _may_take_focus(self) -> bool:
        """A new card takes the focus only when this chat is on screen and the focus is already
        in it (or nowhere). A chat in a hidden tab, or one the user is not in, must not pull the
        keys away: in the hands-on check a bot's card in a hidden tab took them while the user
        typed elsewhere (lane A found the path)."""
        if not self.is_on_screen:
            return False
        focused = self.app.focused
        return focused is None or self in focused.ancestors_with_self

    async def on_permission_card_decided(self, msg: PermissionCard.Decided) -> None:
        msg.stop()
        await self._call(
            "chat.permission.respond",
            {"chat_id": self.chat_id, "request_id": msg.request_id, "decision": msg.decision},
        )
        self.query_one("#chat-input", Input).focus()

    async def on_question_card_answered(self, msg: QuestionCard.Answered) -> None:
        msg.stop()
        await self._call(
            "chat.question.answer",
            {"chat_id": self.chat_id, "request_id": msg.request_id, "answers": msg.answers},
        )
        self.query_one("#chat-input", Input).focus()

    async def on_connector_card_answered(self, msg: ConnectorCard.Answered) -> None:
        msg.stop()
        offer_id = msg.card.request_id

        async def resolve(outcome: str) -> None:
            await self._call("connectors.resolve-offer", {"offer_id": offer_id, "outcome": outcome})
            self.query_one("#chat-input", Input).focus()

        if not msg.connect:
            await resolve("skipped")
            return

        async def connected(connector_id: str | None) -> None:
            if connector_id is not None:  # closed without connecting: the card stays
                await resolve("connected")

        from pepo.tui.screens.connect import ConnectScreen

        bot = (self._agent_name(), str(self.bot_chat.get("bot_id") or self.bot_name or ""))
        data = msg.card.data
        self.app.push_screen(
            ConnectScreen(
                self.ctx.client,
                [bot],
                kind=str(data.get("kind")),
                connector_id=data.get("connector_id"),
            ),
            connected,
        )

    # ------------------------------------------------------------------ input and actions

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "chat-input":
            return
        event.stop()
        text = event.value.strip()
        if not text:
            blocks = self.model.steps_blocks()
            if blocks:  # Enter on an empty input opens the newest steps line
                self._cycle(blocks[-1])
            return
        event.input.value = ""
        await self._call("chat.send", {"chat_id": self.chat_id, "text": text})

    async def action_interrupt(self) -> None:
        await self._call("chat.interrupt", {"chat_id": self.chat_id})

    def action_cycle_steps(self) -> None:
        """Tab: open (or close) the newest folded steps line."""
        blocks = self.model.steps_blocks()
        if not blocks:
            self.screen.focus_next()
            return
        self._cycle(blocks[-1])

    def _cycle(self, b: Block) -> None:
        cycle_steps(b)
        self._redraw([b])

    def _redraw(self, blocks: list[Block]) -> None:
        """Redraw opened or closed blocks; a log that was at its end stays at its end (the
        newest answer must not drop out of view when steps open above it)."""
        log_area = self.query_one("#chat-log", VerticalScroll)
        at_bottom = log_area.scroll_offset.y >= log_area.max_scroll_y - 1
        for b in blocks:
            for w in log_area.query(f"#blk-{b.id}"):
                if isinstance(w, BlockView):
                    w.update_block()
        if at_bottom:
            log_area.call_after_refresh(log_area.scroll_end, animate=False)

    def action_open_source(self) -> None:
        url = (self.model.source or {}).get("url")
        if url:
            open_url(str(url))

    def action_toggle_fold(self) -> None:
        self._expanded = not self._expanded
        self._redraw(self.model.toggle_all(self._expanded))

    async def _call(self, method: str, params: dict[str, Any]) -> Any:
        try:
            return await self.ctx.client.call(method, params)
        except Exception as e:
            msg = getattr(e, "message", None) or str(e)
            self.app.notify(msg, severity="error")
            return None
