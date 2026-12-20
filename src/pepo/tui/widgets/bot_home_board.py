"""The Bots home board (v2.6 Bots UI, lane P): "Your bots today" as a center view.

Canvas: tmp/bots-ui-canvas/Main.dc.html (Hire.dc.html for the empty state). A summary line, a grid
of bot cards (a face, what it is doing, its steps, what it waits on, what it listens on) and
"JUST NOW", the newest lines of what the bots did.

Data: one bot.overview call for every bot and bot.activity.list {limit 20}; both refresh on pushed
events (debounced, about 300 ms). bot.activity.entry lines are added to Just now at once. A daemon
without the v2.6 methods (METHOD_NOT_FOUND) gets cards built from bot.list / bot.get /
needs_you.list and no activity.

Words come from i18n (bots_home.*). Someone else's words (a quote, a name) are drawn as plain Rich
Text, never parsed as markup, one line, shortened with "..." (glyphs.clip).

Keys: arrows / Tab move between cards, Enter opens the bot's chat, a / d answer the permission
card a bot waits on (chat.permission.respond), n opens New bot.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
import time
from typing import Any

from rich.cells import cell_len
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.timer import Timer
from textual.widgets import Static

from pepo.contracts.models import Bot, BotActivityEntry, BotOverview, BotStep
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.tui import ext, glyphs
from pepo.tui.i18n import t
from pepo.tui.state import RELATIVE_TIMES, relative_time
from pepo.tui.theme import TOKENS

from .bot_face import BotFace, name_style, norm_state
from .bot_intro import BotIntro

log = logging.getLogger("pepo.tui.bots_home")

DIM = TOKENS["section-label"]
TOPICS = [
    "bot.changed",
    "bot.activity",
    "bot.activity.entry",
    "needs_you.changed",
    "chat.event",
    "connector.status",
    "automation.changed",
    ext.RECONNECTED,
    ext.CONNECTED,
]
DEBOUNCE_S = 0.3
ACTIVITY_LIMIT = 20
QUOTE_WIDTH = 80
MIN_CARD = 28  # cells a card needs: the columns follow from the board's width
MAX_COLUMNS = 3

STATE_COLOR = {
    "working": TOKENS["status-working"],
    "needs_you": TOKENS["status-needs"],
    "resting": DIM,
    "paused": TOKENS["status-idle"],
}
STEP_LOOK = {
    "done": (glyphs.CHECK, TOKENS["status-working"]),
    "doing": (glyphs.POINT, TOKENS["status-waiting"]),
    "failed": (glyphs.CROSS, TOKENS["status-failed"]),
    "denied": (glyphs.CROSS, TOKENS["status-failed"]),
}


# ------------------------------------------------------------------ words


def inline(text: str | None, width: int = QUOTE_WIDTH) -> str:
    """Someone else's words: one printable line, shortened. Never markup (callers use Text)."""
    one = " ".join("".join(ch for ch in (text or "") if ch.isprintable() or ch.isspace()).split())
    return glyphs.clip(one, width)


def connector_label(kind: str | None) -> str:
    if not kind:
        return ""
    key = f"bots_home.connector.{kind}"
    word = t(key)
    return word if word != key else kind.title()


def where(kind: str | None, place: str | None) -> str:
    """ "Slack #general", "GitHub poor-code#3", "Telegram pepo group"."""
    return " ".join(x for x in (connector_label(kind), inline(place, 40)) if x)


def clock(ms: int) -> str:
    return time.strftime("%H:%M", time.localtime(ms / 1000))


def when(ms: int, now_ms: int) -> str:
    """ "16:00" today, "Fri 09:00" within a week, "12 Dec 09:00" later or earlier."""
    at, now = time.localtime(ms / 1000), time.localtime(now_ms / 1000)
    if at[:3] == now[:3]:
        return clock(ms)
    if 0 < ms - now_ms < 7 * 86_400_000:
        return time.strftime("%a %H:%M", at)
    return time.strftime("%d %b %H:%M", at)


def lower_first(text: str) -> str:
    return text[:1].lower() + text[1:]


def phrase(e: BotActivityEntry) -> tuple[Text, str | None]:
    """One Just now line: the words (Text, with the quote dim) and the url [open] goes to."""
    plc = where(e.connector_kind, e.place_label)
    out = Text()
    quote = inline(e.quote)
    url = e.url if e.url and e.url.startswith(("http://", "https://")) else None
    kind = e.kind
    if kind == "asked":
        if e.is_owner or not e.who:
            key = "bots_home.act.asked_owner" if e.is_owner else "bots_home.act.asked"
            out.append(t(key, where=plc))
        else:
            out.append(t("bots_home.act.asked_who", who=inline(e.who, 30), where=plc))
        _quote(out, quote)
    elif kind == "posted":
        out.append(t("bots_home.act.posted", where=plc))
    elif kind == "post_failed":
        out.append(t("bots_home.act.post_failed", where=plc))
        _quote(out, inline(e.title, 60))
    elif kind == "suggested":
        n = e.count or 1
        out.append(
            t("bots_home.act.suggested_one")
            if n == 1
            else t("bots_home.act.suggested_many", count=n)
        )
        _quote(out, inline(e.title, 60))
    elif kind == "tidied":
        out.append(t("bots_home.act.tidied"))
        _quote(out, inline(e.title, 60))
    elif kind == "automation_done":
        key = (
            "bots_home.act.automation_failed" if e.ok is False else "bots_home.act.automation_done"
        )
        out.append(t(key, title=inline(e.title, 40)))
    elif kind == "needs_you":
        title = inline(e.title or e.quote, 60)
        out.append(
            t("bots_home.act.needs_you_title", title=title)
            if title
            else t("bots_home.act.needs_you")
        )
    elif kind == "access_requested":
        out.append(
            t("bots_home.act.access_requested", who=inline(e.who, 30) or t("bots_home.act.someone"))
        )
        if plc:
            out.append(" " + plc, DIM)
    else:
        out.append(inline(e.title or e.quote or kind))
    if url and kind in ("posted", "post_failed"):
        out.append(" ")
        out.append(t("bots_home.open"), TOKENS["status-waiting"])
    return out, (url if kind in ("posted", "post_failed") else None)


def _quote(out: Text, quote: str) -> None:
    if quote:
        out.append(f' "{quote}"', DIM)


def last_line(e: BotActivityEntry | None, now_ms: int) -> str:
    """A resting card's "what it did last", in words."""
    if e is None:
        return t("bots_home.doing.none")
    at = when(e.at, now_ms)  # "03:00" today, with the day before: "at 23:41" read as tonight
    plc = where(e.connector_kind, e.place_label)
    k = e.kind
    if k == "tidied":
        title = inline(e.title, 60)
        if title:
            return t("bots_home.last.tidied_and", when=at, summary=lower_first(title))
        return t("bots_home.last.tidied", when=at)
    if k == "suggested":
        n = e.count or 1
        key = "bots_home.last.suggested_one" if n == 1 else "bots_home.last.suggested_many"
        return t(key, when=at, count=n)
    if k == "automation_done":
        key = (
            "bots_home.last.automation_failed"
            if e.ok is False
            else "bots_home.last.automation_done"
        )
        return t(key, when=at, title=inline(e.title, 40))
    if k == "access_requested":
        return t(
            "bots_home.last.access_requested",
            when=at,
            who=inline(e.who, 30) or t("bots_home.act.someone"),
        )
    key = f"bots_home.last.{k}"
    return t(key, when=at, where=plc) if t(key) != key else inline(e.title or k)


def next_line(ov: BotOverview, now_ms: int) -> str | None:
    nr = ov.next_run
    if nr is None:
        return None
    line = t(f"bots_home.next.{nr.kind}", when=when(nr.at, now_ms), name=inline(nr.name, 40))
    return glyphs.sym(line).rstrip()


def listens_line(ov: BotOverview) -> str:
    places = [where(x.kind, x.label) for x in ov.listens_on]
    if not places:
        return t("bots_home.listens_none")
    return t("bots_home.listens", places=f" {glyphs.g(glyphs.SEP)} ".join(places))


def state_line(ov: BotOverview, now_ms: int) -> Text:
    state = norm_state(ov.state)
    color = STATE_COLOR[state]
    word = t(f"bots_ui.state.{state}")
    if state == "working":
        since = relative_time(ov.since, now_ms)
        text = glyphs.sym(t("bots_home.since", state=word, since=since)) if since else word
        return Text(f"{glyphs.g(glyphs.DOT)} {text}", color)
    if state == "needs_you":
        extra = f" {glyphs.g(glyphs.SEP)} {ov.needs_count}" if ov.needs_count > 1 else ""
        return Text(f"{glyphs.g(glyphs.DOT)} {word}{extra}", color)
    if state == "resting":
        return Text(f"{glyphs.g(glyphs.RING)} {word}", color)
    return Text(word, color)


def steps_text(steps: list[BotStep]) -> Text:
    out = Text()
    for i, s in enumerate(steps):
        glyph, color = STEP_LOOK.get(s.state, STEP_LOOK["done"])
        if i:
            out.append("\n")
        out.append(glyphs.g(glyph), color)
        out.append(" " + inline(s.label, 60), DIM)
    return out


def summary_text(overviews: list[BotOverview]) -> Text:
    counts: dict[str, int] = {}
    for ov in overviews:
        s = norm_state(ov.state)
        counts[s] = counts.get(s, 0) + 1
    out = Text()
    for s in ("working", "needs_you", "resting", "paused"):
        n = counts.get(s, 0)
        if not n:
            continue
        if out.plain:
            out.append(f" {glyphs.g(glyphs.SEP)} ", DIM)
        out.append(
            f"{n} {t(f'bots_ui.state_short.{s}')}", STATE_COLOR[s] if s != "resting" else DIM
        )
    return out


def can_answer(ov: BotOverview) -> bool:
    n = ov.needs
    return n is not None and n.kind == "permission" and bool(n.chat_id)


# ------------------------------------------------------------------ widgets


class ActionButton(Static):
    """A key chip you can also click: "a Allow once" / "d Deny"."""

    DEFAULT_CSS = """
    ActionButton { width: auto; height: 1; padding: 0 1; margin-right: 1; }
    ActionButton.-allow { background: $status-needs; color: $pane-main; text-style: bold; }
    ActionButton.-deny { background: $badge-key; color: $foreground; }
    """

    def __init__(self, label: str, action: str, classes: str) -> None:
        super().__init__(Text(label), classes=classes)
        self.card_action = action

    async def on_click(self, event: events.Click) -> None:
        event.stop()
        card = next((a for a in self.ancestors if isinstance(a, BotCard)), None)
        if card is not None:
            card.focus()
            await card.run_action(self.card_action)


class BotCard(Vertical, can_focus=True):
    BINDINGS = [
        Binding("enter", "chat", show=False),
        Binding("a", "allow", show=False),
        Binding("d", "deny", show=False),
        Binding("left", "move(-1, 0)", show=False),
        Binding("right", "move(1, 0)", show=False),
        Binding("up", "move(0, -1)", show=False),
        Binding("down", "move(0, 1)", show=False),
    ]
    DEFAULT_CSS = """
    BotCard { height: 100%; width: 1fr; background: $pane-sidebar; border: round $badge-key;
              padding: 0 1; }
    BotCard:focus { background: $pane-row-focus; border: round $focus-bar; }
    BotCard.-needs { background: $status-needs 8%; border: round $status-needs; }
    BotCard.-needs:focus { background: $status-needs 18%; border: round $status-needs; }
    BotCard .card-head { height: auto; }
    BotCard .card-head > BotFace { margin-right: 1; }
    BotCard .card-who { height: auto; width: 1fr; }
    BotCard .card-name { text-style: bold; height: auto; }
    BotCard .card-purpose { color: $text-muted; height: auto; }
    BotCard .card-line { height: auto; }
    BotCard .card-steps { height: auto; }
    BotCard .card-detail { height: auto; background: $pane-main; padding: 0 1; margin-top: 1; }
    BotCard .card-actions { height: 1; margin-top: 1; }
    BotCard .card-more { height: auto; color: $text-muted; }
    BotCard .card-foot { height: auto; margin-top: 1; color: $text-muted;
                         border-top: solid $badge-key; }
    """

    def __init__(self, ov: BotOverview, host: BotsBoard) -> None:
        super().__init__()
        self.ov = ov
        self.board = host
        self.add_class("-needs") if norm_state(ov.state) == "needs_you" else None

    def compose(self) -> ComposeResult:
        with Horizontal(classes="card-head"):
            yield BotFace(self.ov.name, self.ov.state)
            with Vertical(classes="card-who"):
                yield Static("", classes="card-name", markup=False)
                yield Static("", classes="card-purpose", markup=False)
        yield Static("", classes="card-state", markup=False)
        yield Static("", classes="card-line card-doing", markup=False)
        yield Static("", classes="card-steps", markup=False)
        yield Static("", classes="card-detail", markup=False)
        with Horizontal(classes="card-actions"):
            yield ActionButton(f"a {t('bots_home.allow')}", "allow", "-allow")
            yield ActionButton(f"d {t('bots_home.deny')}", "deny", "-deny")
        yield Static("", classes="card-more", markup=False)
        yield Static("", classes="card-foot", markup=False)

    def on_mount(self) -> None:
        self.paint(self.board.now())

    def _q(self, cls: str) -> Static:
        return self.query_one(f".{cls}", Static)

    def set_overview(self, ov: BotOverview, now_ms: int) -> None:
        self.ov = ov
        self.paint(now_ms)

    def paint(self, now_ms: int) -> None:
        ov = self.ov
        state = norm_state(ov.state)
        self.set_class(state == "needs_you", "-needs")
        face = self.query_one(BotFace)
        face.set_name(ov.name)
        face.set_state(state)
        self._q("card-name").update(Text(inline(ov.name, 30), style=name_style(ov.name, state)))
        self._q("card-name").styles.text_style = "bold"
        self._q("card-purpose").update(Text(inline(ov.purpose, 80)))
        self._q("card-state").update(state_line(ov, now_ms))
        steps = ov.steps if state == "working" else []
        detail = self._q("card-detail")
        actions = self.query_one(".card-actions")
        more = self._q("card-more")
        doing = self._q("card-doing")
        more_lines: list[str] = []
        doing_text = ""
        if state == "resting":
            doing_text = last_line(ov.last, now_ms)
            nxt = next_line(ov, now_ms)
            if nxt:
                more_lines.append(nxt)
        elif ov.doing:
            doing_text = inline(ov.doing, 200)
        elif state == "needs_you":
            doing_text = t("bots_home.doing.needs")
        doing.update(Text(doing_text))
        doing.display = bool(doing_text)
        steps_w = self._q("card-steps")
        steps_w.update(steps_text(steps))
        steps_w.display = bool(steps)
        needs = ov.needs if state == "needs_you" else None
        detail_text = inline((needs.detail or needs.title) if needs else "", 200)
        detail.update(Text(detail_text))
        detail.display = bool(detail_text)
        answerable = state == "needs_you" and can_answer(ov)
        actions.display = answerable
        if state == "needs_you" and not answerable:
            more_lines.append(f"Enter {t('bots_home.open_chat')}")
        more.update(Text("\n".join(more_lines)))
        more.display = bool(more_lines)
        self._q("card-foot").update(Text(listens_line(ov)))

    # ---- actions

    async def action_chat(self) -> None:
        await self.board.open_chat(self.ov)

    async def action_allow(self) -> None:
        await self.board.answer(self.ov, "allow_once")

    async def action_deny(self) -> None:
        await self.board.answer(self.ov, "deny")

    def action_move(self, dx: int, dy: int) -> None:
        self.board.move_focus(self, dx, dy)


class ActivityWords(Static):
    """The words of one Just now line; "[open]" in it opens the url."""

    def __init__(self, words: Text, url: str | None) -> None:
        super().__init__(words, markup=False)
        self.url = url

    def on_click(self, event: events.Click) -> None:
        if not self.url:
            return
        # the [open] chip is at the end of the line; a click anywhere on a line with a url opens it
        event.stop()
        self.run_worker(open_in_browser(self.app, self.url), group="bots-board-open")


async def open_in_browser(app: Any, url: str) -> None:
    """The system's opener in its own process, never waited on in the event loop. Not
    App.open_url: webbrowser.open waits for osascript on macOS and, with no display (ssh + tmux),
    runs a console browser such as lynx inside the terminal pepo draws in."""
    cmd = ("open", url) if sys.platform == "darwin" else ("xdg-open", url)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        log.debug("could not start %s", cmd[0], exc_info=True)
        app.notify(t("bots_home.open_failed", url=url), severity="warning", markup=False)
        return
    await proc.wait()  # reaps it; the worker waits, the app does not


class ActivityRow(Horizontal):
    DEFAULT_CSS = """
    ActivityRow { height: auto; }
    ActivityRow > .act-time { width: 7; color: $status-idle; height: auto; }
    ActivityRow > .act-name { height: auto; }
    ActivityRow > ActivityWords { width: 1fr; height: auto; }
    """

    def __init__(self, e: BotActivityEntry, bot_name: str, state: str, name_w: int) -> None:
        super().__init__()
        self.entry = e
        words, url = phrase(e)
        self._parts = (
            Static(Text(clock(e.at)), classes="act-time", markup=False),
            Static(
                Text(glyphs.clip(bot_name, name_w - 1), style=name_style(bot_name, state)),
                classes="act-name",
                markup=False,
            ),
            ActivityWords(words, url),
        )
        self._parts[1].styles.width = name_w

    def compose(self) -> ComposeResult:
        yield from self._parts


class BoardScroll(VerticalScroll, can_focus=False):
    """Scrolls the board; the cards take the focus, not the scroll area."""


class BotsBoard(Vertical):
    DEFAULT_CSS = """
    BotsBoard { height: 1fr; width: 1fr; background: $pane-main; padding: 1 2 0 2; }
    BotsBoard .board-head { height: 1; margin-bottom: 1; }
    BotsBoard .board-title { text-style: bold; width: auto; }
    BotsBoard .board-summary { width: 1fr; text-align: right; }
    BotsBoard #board-scroll { height: 1fr; background: $pane-main; }
    BotsBoard #board-grid { layout: grid; grid-size: 3; grid-gutter: 1 2; grid-rows: auto;
                            height: auto; }
    BotsBoard #board-empty { height: auto; display: none; }
    BotsBoard #board-empty > .empty-hint { margin-top: 1; height: auto; }
    BotsBoard .just-label { text-style: bold; color: $text-muted; margin-top: 1; height: 1; }
    BotsBoard #board-activity { height: auto; }
    """
    BINDINGS = [Binding("n", "new_bot", show=False)]

    def __init__(self, ctx: ext.ViewContext, **kw: Any) -> None:
        super().__init__(**kw)
        self.ctx = ctx
        self.overviews: list[BotOverview] = []
        self.activity: list[BotActivityEntry] = []
        self.cards: dict[str, BotCard] = {}
        self.columns = MAX_COLUMNS
        self._off: Any = None
        self._timer: Timer | None = None
        self._due: float | None = None  # time.monotonic() the pending load starts at
        self._lock = asyncio.Lock()
        self._activity_lock = asyncio.Lock()
        self._loaded = False
        self.legacy = False  # a daemon without bot.overview
        self._order: tuple[str, ...] = ()
        self._activity_ids: tuple[str, ...] = ()
        self._bot_chat_sessions: set[str] | None = None

    # ---- layout

    def compose(self) -> ComposeResult:
        with Horizontal(classes="board-head"):
            yield Static(t("bots_home.title"), classes="board-title", markup=False)
            yield Static("", classes="board-summary", markup=False)
        with BoardScroll(id="board-scroll"):
            with Vertical(id="board-empty"):
                yield BotIntro()
                yield Static("", classes="empty-hint", markup=False)
            yield Vertical(id="board-grid")
            yield Static(t("bots_home.just_now"), classes="just-label", markup=False)
            yield Vertical(id="board-activity")

    def on_mount(self) -> None:
        self._off = self.ctx.on_event(TOPICS, self._on_event)
        self.set_interval(30, self._repaint_times)
        self.query_one(".empty-hint", Static).update(self._new_bot_hint())
        self.query_one(".just-label").display = False
        if self.ctx.connected:
            self.schedule(0)

    def on_unmount(self) -> None:
        if self._off is not None:
            self._off()
            self._off = None

    def on_resize(self, event: events.Resize) -> None:
        width = max(1, self.size.width - 4)
        cols = max(1, min(MAX_COLUMNS, width // MIN_CARD))
        if cols != self.columns or self.query_one("#board-grid").styles.grid_size_columns != cols:
            self.columns = cols
            self.query_one("#board-grid").styles.grid_size_columns = cols

    @staticmethod
    def _new_bot_hint() -> Text:
        out = Text()
        out.append(" n ", f"bold on {TOKENS['badge-key']}")
        out.append(f" {t('bots_ui.new_bot')}")
        return out

    def now(self) -> int:
        return self.ctx.now()

    # ---- status bar

    def status_hints(self) -> list[tuple[str, str]]:
        return [
            ("Enter", t("bots_home.keys.chat")),
            ("a", t("bots_home.keys.allow")),
            ("n", t("bots_home.keys.new_bot")),
            ("^K", t("bots_home.keys.search")),
            ("?", t("bots_home.keys.help")),
        ]

    # ---- events and loading

    async def _on_event(self, topic: str, data: dict[str, Any]) -> None:
        if topic == "bot.activity.entry":
            try:
                entry = BotActivityEntry.model_validate(data["entry"])
            except Exception:
                log.debug("bad bot.activity.entry", exc_info=True)
                entry = None
            if entry is not None:
                self.add_entry(entry)
            self.schedule()
            return
        if topic == "chat.event" and not self._is_bot_chat(data):
            return
        if topic in (ext.RECONNECTED, ext.CONNECTED):
            self.schedule(0)
            return
        self.schedule()

    def _is_bot_chat(self, data: dict[str, Any]) -> bool:
        sessions = self._chat_sessions()
        if sessions is None:
            return True
        return (data.get("event") or {}).get("chat_id") in sessions

    def _chat_sessions(self) -> set[str] | None:
        from pepo.tui.plugins.bots import section_of

        sec = section_of(self.ctx.host)
        if sec is None or not sec.loaded:
            return None
        return {c.chat_session_id for chats in sec.chats.values() for c in chats}

    def schedule(self, delay: float = DEBOUNCE_S) -> None:
        """Load once, `delay` after the first of a burst of events. A load already on its way
        stays (an earlier one is only brought forward): restarting the timer on every event kept
        a working bot's card still for as long as its chat sent events."""
        due = time.monotonic() + max(delay, 0.01)
        if self._timer is not None and self._due is not None and self._due <= due:
            return
        if self._timer is not None:
            self._timer.stop()
        self._due = due
        self._timer = self.set_timer(max(delay, 0.01), self._start_load)

    def _start_load(self) -> None:
        self._timer = None
        self._due = None
        self.run_worker(self.load(), exclusive=True, group="bots-board")

    async def load(self) -> None:
        async with self._lock:
            try:
                overviews = await self._fetch_overviews()
                activity = await self._fetch_activity()
            except Exception:
                log.exception("bots home failed to load")
                return
            self.overviews = overviews
            if activity is not None:
                self.activity = activity
            self._loaded = True
            await self.render_all()

    async def _fetch_overviews(self) -> list[BotOverview]:
        client = self.ctx.client
        try:
            res = await client.call("bot.overview", {})
            self.legacy = False
            return [BotOverview.model_validate(b) for b in res.get("bots", [])]
        except RpcError as e:
            if e.code != ErrorCode.METHOD_NOT_FOUND:
                raise
        self.legacy = True
        return await self._overviews_from_bot_list()

    async def _overviews_from_bot_list(self) -> list[BotOverview]:
        """A daemon before v2.6: state from bot.get chat status, needs_you.list and paused."""
        client = self.ctx.client
        res = await client.call("bot.list", {})
        bots = [Bot.model_validate(b) for b in res.get("bots", [])]
        try:
            needs = (await client.call("needs_you.list", {})).get("entries", [])
        except RpcError:
            needs = []
        from pepo.contracts.models import NeedsYouEntry

        entries = [NeedsYouEntry.model_validate(e) for e in needs]
        out: list[BotOverview] = []
        for b in bots:
            mine = [e for e in entries if e.bot_id == b.id]
            busy = False
            try:
                detail = await client.call("bot.get", {"bot": b.id})
                busy = any(
                    s in ("working", "waiting", "blocked")
                    for s in (detail.get("chat_status") or {}).values()
                ) or bool(detail.get("working"))
            except RpcError:
                pass
            state = (
                "paused" if b.paused else "needs_you" if mine else "working" if busy else "resting"
            )
            out.append(
                BotOverview(
                    bot_id=b.id,
                    name=b.name,
                    state=state,  # type: ignore[arg-type]
                    since=b.updated_at if state == "working" else None,
                    needs=mine[0] if mine else None,
                    needs_count=len(mine),
                )
            )
        return out

    async def _fetch_activity(self) -> list[BotActivityEntry] | None:
        if self.legacy:
            return []
        try:
            res = await self.ctx.client.call("bot.activity.list", {"limit": ACTIVITY_LIMIT})
        except RpcError as e:
            if e.code == ErrorCode.METHOD_NOT_FOUND:
                return []
            raise
        return [BotActivityEntry.model_validate(x) for x in res.get("entries", [])]

    def add_entry(self, entry: BotActivityEntry) -> None:
        """A new activity line (bot.activity.entry): newest first, no duplicates."""
        if any(e.id == entry.id for e in self.activity):
            return
        self.activity = sorted([entry, *self.activity], key=lambda e: e.at, reverse=True)[
            :ACTIVITY_LIMIT
        ]
        if self.is_mounted:
            self.run_worker(self.render_activity(), group="bots-board-activity")

    # ---- drawing

    async def render_all(self) -> None:
        if not self.is_mounted:
            return
        now = self.now()
        self.query_one(".board-summary", Static).update(summary_text(self.overviews))
        empty = not self.overviews
        self.query_one("#board-empty").display = empty
        self.query_one("#board-grid").display = not empty
        self.query_one(".just-label").display = bool(self.activity) and not empty
        self.can_focus = empty
        order = tuple(ov.bot_id for ov in self.overviews)
        grid = self.query_one("#board-grid")
        if order != self._order or any(b not in self.cards for b in order):
            # forget the old order first: a load cancelled (exclusive worker) before the mount
            # ends must not leave an order that names cards which are gone
            self._order = ()
            await grid.remove_children()
            self.cards = {}
            cards = []
            for ov in self.overviews:
                card = BotCard(ov, self)
                self.cards[ov.bot_id] = card
                cards.append(card)
            if cards:
                await grid.mount(*cards)
            self._order = order
        else:
            for ov in self.overviews:
                self.cards[ov.bot_id].set_overview(ov, now)
        self.on_resize(events.Resize(self.size, self.size))
        await self.render_activity()

    async def render_activity(self) -> None:
        # one redraw at a time: a live entry's worker and a load both redraw Just now, and two
        # interleaved remove/mount pairs left both sets of rows
        async with self._activity_lock:
            await self._render_activity()

    async def _render_activity(self) -> None:
        if not self.is_mounted:
            return
        names = {ov.bot_id: ov for ov in self.overviews}
        rows = [e for e in self.activity if e.bot_id in names][:ACTIVITY_LIMIT]
        ids = tuple(e.id for e in rows)
        self.query_one(".just-label").display = bool(rows)
        if ids == self._activity_ids:
            return
        self._activity_ids = ids
        box = self.query_one("#board-activity")
        await box.remove_children()
        if not rows:
            return
        name_w = min(16, max(cell_len(names[e.bot_id].name) for e in rows) + 2)
        await box.mount(
            *(ActivityRow(e, names[e.bot_id].name, names[e.bot_id].state, name_w) for e in rows)
        )

    def _repaint_times(self) -> None:
        now = self.now()
        for card in self.cards.values():
            card.paint(now)
        for w in self.query(f".{RELATIVE_TIMES}"):
            w.refresh_times()  # type: ignore[attr-defined]

    # ---- focus and keys

    def move_focus(self, card: BotCard, dx: int, dy: int) -> None:
        cards = list(self.cards.values())
        if card not in cards:
            return
        at = cards.index(card)
        i = at + dx + dy * self.columns
        if dy > 0 and i >= len(cards) and at // self.columns < (len(cards) - 1) // self.columns:
            i = len(cards) - 1  # the last row is shorter: its last card is the one below
        if 0 <= i < len(cards):
            cards[i].focus()
            return
        # no card that way: the scroll area takes no focus, so Down past the last row is how
        # the keys reach Just now below the cards (100x30), and Up past the first goes back
        scroll = self.query_one("#board-scroll", BoardScroll)
        if dy > 0:
            scroll.scroll_end(animate=False)
        elif dy < 0:
            scroll.scroll_home(animate=False)

    def action_new_bot(self) -> None:
        from pepo.tui.plugins.bots import open_new_bot

        open_new_bot(self.ctx.host)

    async def answer(self, ov: BotOverview, decision: str) -> None:
        """a / d on a card that waits on a permission request."""
        if not can_answer(ov) or ov.needs is None:
            return
        try:
            await self.ctx.client.call(
                "chat.permission.respond",
                {
                    "chat_id": ov.needs.chat_id,
                    "request_id": ov.needs.ref,
                    # a PermissionDecision object, as the chat card sends it (chat_cards.py)
                    "decision": {"decision": decision},
                },
            )
        except Exception as e:  # RpcError, or the daemon gone (DaemonNotRunning): never raise
            msg = getattr(e, "message", None) or str(e)
            self.app.notify(t("bots_home.allow_failed", error=msg), severity="error", markup=False)
            return
        self.schedule(0.05)

    async def open_chat(self, ov: BotOverview) -> None:
        """Enter on a card: the chat it is working in, else its Home Chat."""
        try:
            await self._open_chat(ov)
        except Exception as e:  # the daemon gone (DaemonNotRunning): an action must not raise
            log.debug("opening %s's chat failed", ov.bot_id, exc_info=True)
            msg = getattr(e, "message", None) or str(e)
            self.app.notify(
                t("bots_home.open_chat_failed", error=msg), severity="error", markup=False
            )

    async def _open_chat(self, ov: BotOverview) -> None:
        from pepo.tui.plugins.bots import open_bot, section_of

        host = self.ctx.host
        sec = section_of(host)
        if sec is not None and ov.bot_id in sec.bots:
            bot = sec.bots[ov.bot_id]
            for c in sec.chats.get(ov.bot_id, []):
                if ov.doing_chat_id and c.id == ov.doing_chat_id:
                    await self.ctx.open(sec.open_view_for(bot, c))
                    return
        if ov.doing_chat_id:
            try:
                detail = await self.ctx.client.call("bot.get", {"bot": ov.bot_id})
            except RpcError:
                detail = {}
            for c in detail.get("chats", []):
                if c.get("id") == ov.doing_chat_id:
                    title = ov.name
                    if c.get("kind") != "home" and c.get("title"):
                        title = f"{ov.name} · {c['title']}"
                    await self.ctx.open(ext.OpenView("bot-chat", c["chat_session_id"], title=title))
                    return
        await open_bot(host, ov.bot_id)


def make_board(ctx: ext.ViewContext) -> BotsBoard:
    return BotsBoard(ctx)
