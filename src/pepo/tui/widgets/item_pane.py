"""The item view (center tab kind "item", target = item uid): what the bot is doing and what it
needs from you.

Top to bottom: title and owner, a stepper (Planned · In progress · Waiting · Needs you · Done),
description / done means / what it waits on, linked workers with their state, the ask step (one
card per question: numbered options, the recommended one in green, pick-several, your own words)
-> bot.item.answer, the Activity (item events), and a comment box -> bot.item.comment.
Looks follow docs/05 (question card: number badges, dim detail, recommended as a green word).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from pepo.contracts.models import BotItem, BotItemEvent, Question
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.status import ITEM_LOOKS, WORKER_LOOKS, ItemStatus
from pepo.tui import ext, glyphs
from pepo.tui.i18n import t
from pepo.tui.state import relative_time
from pepo.tui.theme import TOKENS

from .rows import two_sided

log = logging.getLogger("pepo.tui.item_pane")

DIM = TOKENS["section-label"]
STEPS = [
    ItemStatus.PLANNED,
    ItemStatus.WORKING,
    ItemStatus.WAITING,
    ItemStatus.NEEDS_YOU,
    ItemStatus.DONE,
]
SNOOZE_MS = 24 * 60 * 60_000
NBSP = "\u2800"  # blank braille: an indent OptionList keeps (it strips spaces)


def stepper(status: ItemStatus) -> Text:
    """Each step's glyph and word; the current one in its color, the rest dim."""
    out = Text()
    steps = [ItemStatus.CANCELED if s == ItemStatus.DONE and status == ItemStatus.CANCELED else s
             for s in STEPS]  # fmt: skip
    for i, s in enumerate(steps):
        look = ITEM_LOOKS[s]
        if i:
            out.append("  ")
        style = f"bold {TOKENS[look.color]}" if s == status else DIM
        out.append(f"{glyphs.sym(look.glyph)} {t(look.word)}", style)
    return out


def event_words(ev: BotItemEvent, bot_name: str) -> Text:
    """One Activity line: who, then what (orca: tmp/orca/src/cli/bots/bot-items-format.ts:184)."""
    d = ev.data
    who = {"bot": bot_name, "owner": t("items.pane.you"), "pepo": "pepo"}[ev.actor.kind]
    out = Text()
    out.append(f"{who}  ", "bold")
    k = ev.kind
    if k == "made":
        out.append(t("items.event.made", title=d.get("title", "")))
    elif k == "edited":
        out.append(t("items.event.edited", fields=", ".join((d.get("fields") or {}).keys())))
    elif k == "status":
        frm, to = d.get("from"), d.get("to")
        words = [
            t(ITEM_LOOKS[ItemStatus(x)].word) if x in ItemStatus._value2member_map_ else str(x)
            for x in (frm, to)
        ]
        out.append(f"{words[0]} {glyphs.g(glyphs.NEXT)} {words[1]}")
        if d.get("note"):
            out.append(f"  {d['note']}", DIM)
    elif k == "commented":
        out.append(str(d.get("text") or ""))
    elif k == "linked":
        out.append(t("items.event.linked", links=", ".join(d.get("links") or [])))
    elif k == "snoozed":
        out.append(t("items.event.snoozed"))
    elif k == "unsnoozed":
        out.append(t("items.event.unsnoozed"))
    else:
        out.append(k)
    return out


class QuestionCard(Vertical):
    """One question of the ask: numbered options (Enter or 1-9 picks; pick-several toggles) and
    an input for your own words."""

    DEFAULT_CSS = """
    QuestionCard { height: auto; background: $pane-panel; padding: 1 2; margin: 1 0 0 0; }
    QuestionCard .q-head { color: $text-muted; height: auto; }
    QuestionCard .q-text { text-style: bold; height: auto; margin: 1 0 0 0; }
    QuestionCard .q-context { color: $text-muted; height: auto; }
    QuestionCard OptionList { border: none; background: $pane-panel; height: auto;
        margin: 1 0 0 0; padding: 0; }
    QuestionCard OptionList:focus { border: none; }
    QuestionCard OptionList > .option-list--option-highlighted { background: $pane-row-focus; }
    QuestionCard Input { border: none; background: $pane-main; height: 1; margin: 1 0 0 0;
        padding: 0 1; }
    QuestionCard Input:focus { border: none; background: $pane-row-focus; }
    """
    BINDINGS = [Binding(str(n), f"pick({n})", show=False) for n in range(1, 10)]

    def __init__(self, q: Question, index: int, count: int, head: str, context: str | None):
        super().__init__(classes="question-card")
        self.q = q
        self.index = index
        self.count = count
        self.head = head
        self.context = context
        self.picked: list[str] = []

    def compose(self) -> ComposeResult:
        yield Static(
            glyphs.sym(
                t("items.pane.question_of", head=self.head, n=self.index + 1, count=self.count)
            ),
            classes="q-head",
        )
        yield Static(self.q.text, classes="q-text")
        if self.context and self.index == 0:
            yield Static(self.context, classes="q-context")
        yield OptionList(*self._options(), id=f"q-{self.index}")
        yield Input(placeholder=t("items.pane.own_words"), id=f"q-{self.index}-words")

    def _options(self) -> list[Option]:
        out = []
        for i, o in enumerate(self.q.options):
            row = Text()
            mark = ("[x] " if o.label in self.picked else "[ ] ") if self.q.multi else ""
            on = o.label in self.picked
            row.append(f" {i + 1} ", f"on {TOKENS['badge-key']}")
            row.append(f"  {mark}{o.label}", "bold" if on else "")
            if o.recommended:
                row.append(f"  {t('items.pane.recommended')}", TOKENS["status-working"])
            if on and not self.q.multi:
                row.append(f"  {t('items.pane.picked')}", TOKENS["status-waiting"])
            if o.description:
                row.append(f"\n{NBSP * 6}{o.description}", DIM)
            out.append(Option(row, id=f"o{i}"))
        return out

    def _redraw(self) -> None:
        ol = self.query_one(OptionList)
        hl = ol.highlighted
        ol.clear_options()
        ol.add_options(self._options())
        if hl is not None:
            ol.highlighted = hl

    def pick(self, i: int) -> None:
        if not 0 <= i < len(self.q.options):
            return
        label = self.q.options[i].label
        if self.q.multi:
            self.picked = (
                [x for x in self.picked if x != label]
                if label in self.picked
                else [o.label for o in self.q.options if o.label in self.picked or o.label == label]
            )
        else:
            self.picked = [label]
        self._redraw()

    def action_pick(self, n: int) -> None:
        self.pick(n - 1)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.pick(event.option_index)

    def pick_recommended(self) -> None:
        rec = next((i for i, o in enumerate(self.q.options) if o.recommended), None)
        if rec is not None and not self.picked:
            self.pick(rec)

    def answer(self) -> str | list[str] | None:
        words = self.query_one(Input).value.strip()
        if self.q.multi:
            got = list(self.picked) + ([words] if words else [])
            return got or None
        return words or (self.picked[0] if self.picked else None)


class ItemPane(VerticalScroll):
    DEFAULT_CSS = """
    ItemPane { background: $pane-main; padding: 1 2; height: 1fr; }
    ItemPane .item-head { height: auto; width: 1fr; }
    ItemPane #item-meta { height: auto; width: auto; color: $text-muted; }
    ItemPane #item-top { height: auto; }
    ItemPane .item-steps { height: auto; margin: 1 0 0 0; }
    ItemPane .item-text { height: auto; margin: 1 0 0 0; }
    ItemPane .item-label { color: $section-label; text-style: bold; height: auto;
        margin: 1 0 0 0; }
    ItemPane .item-rows { height: auto; }
    ItemPane .item-hint { color: $text-muted; height: auto; margin: 1 0 0 0; }
    ItemPane .item-error { color: $status-failed; height: auto; }
    ItemPane #item-comment { border: none; background: $pane-panel; height: 1; margin: 1 0 0 0;
        padding: 0 1; }
    ItemPane #item-comment:focus { border: none; background: $pane-row-focus; }
    """
    BINDINGS = [
        Binding("ctrl+s", "send", show=False),
        Binding("A", "recommended", show=False),
        Binding("s", "snooze", show=False),
    ]

    def __init__(self, ctx: ext.ViewContext, **kw: Any) -> None:
        super().__init__(id="item-pane", **kw)
        self._ask_lock = asyncio.Lock()
        self.ctx = ctx
        self.uid = ctx.target
        self.number: int | None = int(ctx.target) if ctx.target.isdigit() else None
        self.item: BotItem | None = None
        self.events: list[BotItemEvent] = []
        self._off: Any = None
        self._ask_id: int | None = None

    def compose(self) -> ComposeResult:
        with Horizontal(id="item-top"):
            yield Static(t("items.pane.loading"), classes="item-head", id="item-head")
            yield Static("", id="item-meta")
        yield Static("", classes="item-steps", id="item-steps")
        yield Static("", classes="item-text", id="item-text")
        yield Static("", classes="item-error", id="item-error")
        yield Vertical(id="item-ask", classes="item-rows")
        yield Static(t("items.pane.links").upper(), classes="item-label", id="item-links-label")
        yield Static("", classes="item-rows", id="item-links")
        yield Static(t("items.pane.activity").upper(), classes="item-label")
        yield Static("", classes="item-rows", id="item-activity")
        yield Input(placeholder=glyphs.sym(t("items.pane.comment")), id="item-comment")

    async def on_mount(self) -> None:
        self._off = self.ctx.on_event(["bot.item.changed"], self._on_event)
        self.call_after_refresh(self._load_safe)

    def on_unmount(self) -> None:
        if self._off:
            self._off()

    async def _load_safe(self) -> None:
        try:
            await self.load()
        except RpcError as e:
            self.query_one("#item-head", Static).update(Text(e.message, TOKENS["status-failed"]))
        except Exception:
            log.exception("item view failed to load")

    async def load(self) -> None:
        # A view opened from Needs you has the uid (ItemRef.uid), one from a list the number.
        ref: dict[str, Any] = {"number": self.number} if self.number is not None else {}
        if not ref and self.uid:
            ref = {"uid": self.uid}
        if not ref:
            self.query_one("#item-head", Static).update(t("items.pane.missing"))
            return
        try:
            res = await self.ctx.client.call("bot.item.show", ref)
        except RpcError as e:
            if e.code != ErrorCode.NOT_FOUND:
                raise
            self.query_one("#item-head", Static).update(t("items.pane.missing"))
            return
        self.item = BotItem.model_validate(res["item"])
        self.uid = self.item.uid
        self.number = self.item.number
        self.events = [BotItemEvent.model_validate(e) for e in res["events"]]
        await self.render_item()

    async def _on_event(self, topic: str, data: dict[str, Any]) -> None:
        if data.get("item", {}).get("uid") == self.uid:
            await self._load_safe()

    # ------------------------------------------------------------ render

    async def render_item(self) -> None:
        it = self.item
        assert it is not None
        now = self.ctx.now()
        width = max(30, (self.content_region.width or self.size.width or 80) - 2)
        look = ITEM_LOOKS[it.status]
        left = Text()
        left.append(f"#{it.number} ", DIM)
        left.append(it.title, "bold")
        right = Text(
            f"{it.owner_name or it.owner_bot_id} {glyphs.g(glyphs.SEP)} {t('items.pane.version', v=it.version)}"
        )
        self.query_one("#item-head", Static).update(left)
        self.query_one("#item-meta", Static).update(right)
        steps = stepper(it.status)
        if it.snoozed_until and it.snoozed_until > now:
            steps.append(f"   {t('items.group.snoozed').lower()}", TOKENS["status-idle"])
        self.query_one("#item-steps", Static).update(steps)
        body = Text()
        if it.description:
            body.append(it.description + "\n")
        if it.done_means:
            body.append(f"{t('items.pane.done_means')} ", DIM)
            body.append(it.done_means + "\n")
        if it.wait_text:
            body.append(
                f"{glyphs.sym(look.glyph)} {t('items.pane.waits_on')} ", TOKENS["status-waiting"]
            )
            body.append(it.wait_text + "\n")
        if it.close_note:
            body.append(f"{t('items.pane.closed')} ", DIM)
            body.append(it.close_note + "\n")
        body.rstrip()
        text = self.query_one("#item-text", Static)
        text.update(body)
        text.display = bool(body.plain)
        self.query_one("#item-error", Static).update("")

        links = Text()
        for i, ln in enumerate(it.links):
            if i:
                links.append("\n")
            if ln.kind == "dispatch":
                wl = WORKER_LOOKS.get(ln.state) if ln.state else None
                row = Text()
                if wl:
                    row.append(f"{glyphs.sym(wl.glyph)} ", TOKENS[wl.color])
                row.append(ln.title or f"dispatch:{ln.ref}")
                links.append_text(two_sided(row, Text(t(wl.word) if wl else "", DIM), width))
            else:
                links.append(f"{ln.kind}  ", DIM)
                links.append(ln.ref)
        self.query_one("#item-links", Static).update(links)
        self.query_one("#item-links", Static).display = bool(it.links)
        self.query_one("#item-links-label", Static).display = bool(it.links)

        act = Text()
        name = it.owner_name or "bot"
        for i, ev in enumerate(self.events):
            if i:
                act.append("\n")
            act.append_text(two_sided(event_words(ev, name), Text(relative_time(ev.at, now), DIM),
                                      width))  # fmt: skip
        self.query_one("#item-activity", Static).update(act)
        await self._render_ask()

    async def _render_ask(self) -> None:
        # serialized: an event reload and a local answer can render at once (duplicate cards)
        async with self._ask_lock:
            await self._render_ask_now()

    async def _render_ask_now(self) -> None:
        it = self.item
        box = self.query_one("#item-ask", Vertical)
        ask = it.ask if it and it.status == ItemStatus.NEEDS_YOU else None
        ask_id = ask.event_id if ask else None
        if ask_id == self._ask_id and box.children:
            return
        self._ask_id = ask_id
        await box.remove_children()
        if ask is None or it is None:
            return
        head = t("items.pane.needs_you", bot=it.owner_name or "bot", n=it.number)
        if ask.questions:
            cards = [
                QuestionCard(q, i, len(ask.questions), head, ask.context)
                for i, q in enumerate(ask.questions)
            ]
            await box.mount(*cards)
            hint = t("items.pane.ask_keys")
        else:
            await box.mount(Static(Text(ask.context or "", "bold"), classes="item-text"))
            hint = t("items.pane.reply_keys")
        await box.mount(Static(glyphs.sym(hint), classes="item-hint"))

    # ------------------------------------------------------------ actions

    def cards(self) -> list[QuestionCard]:
        return list(self.query(QuestionCard))

    def answers(self) -> dict[str, str | list[str]]:
        out: dict[str, str | list[str]] = {}
        for c in self.cards():
            a = c.answer()
            if a:
                out[c.q.text] = a
        return out

    async def action_send(self) -> None:
        if self.item is None or self.number is None:
            return
        answers = self.answers()
        comment = self.query_one("#item-comment", Input).value.strip()
        if not answers and not comment:
            self._error(t("items.pane.pick_first"))
            return
        params: dict[str, Any] = {"number": self.number, "answers": answers}
        if comment:
            params["comment"] = comment
        await self._call("bot.item.answer", params)
        self.query_one("#item-comment", Input).value = ""

    async def action_recommended(self) -> None:
        for c in self.cards():
            c.pick_recommended()
        await self.action_send()

    async def action_snooze(self) -> None:
        if self.item is None or self.number is None:
            return
        until = self.ctx.now() + SNOOZE_MS
        await self._call("bot.item.answer", {"number": self.number, "snooze_until": until})

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        if event.input.id == "item-comment":
            text = event.value.strip()
            if not text or self.number is None:
                return
            if self.item is not None and self.item.status == ItemStatus.NEEDS_YOU and self.cards():
                await self.action_send()
                return
            await self._call("bot.item.comment", {"number": self.number, "text": text})
            event.input.value = ""
        else:
            await self.action_send()

    async def _call(self, method: str, params: dict[str, Any]) -> None:
        try:
            await self.ctx.client.call(method, params)
        except RpcError as e:
            self._error(e.message)
            return
        await self._load_safe()

    def _error(self, message: str) -> None:
        self.query_one("#item-error", Static).update(message)
