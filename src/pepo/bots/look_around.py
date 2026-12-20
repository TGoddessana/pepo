"""Look around (v2.3, lane N): a few times a day a bot reads what it can, read-only, and lists next
steps in Suggestions.

Ported from orca (MIT, see THIRD_PARTY_NOTICES.md):
- presets, defaults, the focus limit and turning-on stamps `since`:
  tmp/orca/src/shared/bots/bot-look-around.ts:17-105;
- when a slot is due: tmp/orca/src/main/bots/bot-look-around-schedule.ts:16-51 (lookAroundDueAt):
  the latest preset hour at or before now, today only, weekdays only when asked, never before
  `since`, never before one interval after the bot's first conversation (armedAt), and not when a
  look started less than an hour before the slot (a Look now stands in for it, LOOK_RECENT_MS),
  which also makes it at most once per slot;
- the prompt: tmp/orca/src/main/bots/bot-look-around-prompt.ts:12-99, with pepo's CLI and the
  reads pepo.chat.tool_policy allows.

pepo differences: no usage-limit or sleep catch-up bookkeeping; a run is a bot chat of kind "look"
whose chat session runs with tool_policy "read_only" and is closed after its turn. The scheduler
tick comes from service "automations" (lane J) when it exists, else from a timer of our own
(look_around_rpc.attach_ticks).
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, tzinfo
from typing import Any

from pepo.contracts.connectors import SUGGESTION_LIMITS
from pepo.contracts.ids import now_ms
from pepo.contracts.models import Bot, BotChat, LookAround
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import DaemonContext
from pepo.contracts.status import TurnOutcome

from .activity import record as record_activity
from .display import pepo_display
from .preamble import BOT_QUIET_MARKER
from .suggestions import SuggestionStore

log = logging.getLogger("pepo.bots.look_around")

HOUR_MS = 60 * 60_000
# orca: tmp/orca/src/shared/bots/bot-look-around.ts:25-31 (local hours; nothing runs at night)
EVERY_HOURS: dict[str, tuple[int, ...]] = {
    "every-4h": (8, 12, 16, 20),
    "every-2h": (8, 10, 12, 14, 16, 18, 20),
    "twice-daily": (8, 13),
    "mornings": (8,),
}
# orca: tmp/orca/src/shared/bots/bot-look-around.ts:33-39
EVERY_LABELS = {
    "every-4h": "Every 4 hours, 8 AM to 8 PM",
    "every-2h": "Every 2 hours, 8 AM to 8 PM",
    "twice-daily": "Twice a day, 8 AM and 1 PM",
    "mornings": "Each morning at 8 AM",
}
FOCUS_MAX = 500  # orca: tmp/orca/src/shared/bots/bot-look-around.ts:41
LOOK_RECENT_MS = HOUR_MS  # orca: tmp/orca/src/main/bots/bot-look-around-schedule.ts:17
# Only these agents have a place where pepo can hold a run to reads (orca: claude, codex;
# tmp/orca/src/shared/bots/bot-look-around.ts:10-15). v2.14: Codex too, through its app-server
# (a read-only sandbox, plugins, web search and MCP servers off, approvals answered by the tool
# policy). The "fake" agents are the token-free doubles in tests.
LOOK_AGENTS = ("claude", "fake", "codex", "fake-codex")


def tidy_supported(agent: str) -> bool:
    """Tidy up runs with no tools, so every agent with a chat runs it (orca tidyUpSupported,
    tmp/orca/src/shared/bot-types.ts:55-58: "Memory upkeep runs tool-free, so every bot agent
    runs it"). Claude gets an empty tool list, Codex a reply-only thread, an ACP agent a run that
    is stopped at its first tool call (pepo.chat.service.POLICIES_OF_KIND)."""
    from pepo.agents.catalog import has_chat

    return has_chat(agent)


LOOK_KIND = "look"
LOOK_TITLE = "Look around"
# Chats that count as conversations (arming), not background runs.
CONVERSATION_KINDS = ("home", "chat", "thread")


# ------------------------------------------------------------------ settings


def patch_look_around(setting: LookAround, patch: dict[str, Any], now: int) -> LookAround:
    """Only the fields a patch names change. Turning it on stamps `since`, so a slot from before
    is never caught up. # orca: tmp/orca/src/shared/bots/bot-look-around.ts:77-93"""
    allowed = {"on", "every", "weekdays_only", "focus"}
    unknown = set(patch) - allowed
    if unknown:
        raise RpcError(
            ErrorCode.INVALID_PARAMS,
            f"look_around takes {', '.join(sorted(allowed))}; not {', '.join(sorted(unknown))}",
        )
    every = patch.get("every", setting.every)
    if every not in EVERY_HOURS:
        raise RpcError(ErrorCode.INVALID_PARAMS, f"every must be one of {', '.join(EVERY_HOURS)}")
    focus = patch.get("focus", setting.focus)
    if not isinstance(focus, str) or len(focus) > FOCUS_MAX:
        raise RpcError(ErrorCode.INVALID_PARAMS, f"focus is text of at most {FOCUS_MAX} characters")
    for key in ("on", "weekdays_only"):
        if key in patch and not isinstance(patch[key], bool):
            # bool("false") is True: a loose value must not turn Look around on
            raise RpcError(ErrorCode.INVALID_PARAMS, f"{key} is true or false")
    on = patch.get("on", setting.on)
    since = now if on and not setting.on else setting.since
    return LookAround(
        on=on,
        every=every,
        weekdays_only=patch.get("weekdays_only", setting.weekdays_only),
        focus=focus,
        since=since,
        last_at=setting.last_at,
    )


def interval_ms(every: str) -> int:
    """Hours between looks. # orca: tmp/orca/src/shared/bots/bot-look-around.ts:100-105"""
    hours = EVERY_HOURS[every]
    gap = hours[1] - hours[0] if len(hours) > 1 else 24
    return gap * HOUR_MS


def _local(at_ms: int, tz: tzinfo | None) -> datetime:
    return datetime.fromtimestamp(at_ms / 1000).astimezone(tz)


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def due_slot(
    setting: LookAround,
    *,
    now: int,
    armed_at: int | None,
    last_at: int | None = None,
    tz: tzinfo | None = None,
) -> int | None:
    """The slot due now (ms), or None. `tz` None: the computer's local time zone.
    # orca: tmp/orca/src/main/bots/bot-look-around-schedule.ts:26-51 (lookAroundDueAt)"""
    if not setting.on or armed_at is None:
        return None
    local = _local(now, tz)
    if setting.weekdays_only and local.weekday() >= 5:
        return None
    hours = [h for h in EVERY_HOURS.get(setting.every, EVERY_HOURS["every-4h"]) if h <= local.hour]
    if not hours:
        return None  # before the first hour today; yesterday's slots are never caught up
    slot = _ms(local.replace(hour=hours[-1], minute=0, second=0, microsecond=0))
    if slot < armed_at + interval_ms(setting.every):
        return None
    if slot < (setting.since or 0):
        return None
    last = last_at if last_at is not None else setting.last_at
    if last is not None and slot - last < LOOK_RECENT_MS:
        return None  # looked in this slot already, or a Look now just before it stands in
    return slot


def next_slot(
    setting: LookAround,
    *,
    now: int,
    armed_at: int | None,
    last_at: int | None = None,
    tz: tzinfo | None = None,
) -> int | None:
    """The next slot after `now` (ms) that due_slot would take once it arrives, or None (v2.6,
    bot.overview). The same rules as due_slot: preset hours, weekdays only when asked, not before
    `since`, not before one interval after the first conversation, and not within LOOK_RECENT_MS
    of the last look. Looks a week ahead."""
    if not setting.on or armed_at is None:
        return None
    hours = EVERY_HOURS.get(setting.every, EVERY_HOURS["every-4h"])
    local = _local(now, tz)
    last = last_at if last_at is not None else setting.last_at
    for day in range(8):
        base = local + timedelta(days=day)
        if setting.weekdays_only and base.weekday() >= 5:
            continue
        for h in hours:
            slot = _ms(base.replace(hour=h, minute=0, second=0, microsecond=0))
            if slot <= now or slot < armed_at + interval_ms(setting.every):
                continue
            if slot < (setting.since or 0):
                continue
            if last is not None and slot - last < LOOK_RECENT_MS:
                continue
            return slot
    return None


# ------------------------------------------------------------------ prompt

# orca: tmp/orca/src/main/bots/bot-look-around-prompt.ts:12-13
DEFAULT_FOCUS = (
    "Anything waiting on your owner: reviews asked of them, failing checks on their work, "
    "questions put to them, follow-ups they promised."
)
# orca: tmp/orca/src/main/bots/bot-look-around-prompt.ts:52
PROMPT_OPENING = "Look around: find what is waiting on your owner"

# The reads pepo.chat.tool_policy allows a read_only run, as the prompt names them.
READS = (
    "`gh pr view|list|checks|diff|status`, `gh issue view|list|status`, `gh run view|list`, "
    "`gh repo view`, `gh search issues|prs|repos|code|commits`, "
    "`git log|show|diff|status|rev-parse|ls-files|branch|blame`, "
    "`pepo bot list|get|chats`, `pepo bot item list|show`, "
    "`pepo automations list|show|runs`, `pepo connectors list|threads`, `pepo worktree list`, "
    "`pepo orchestration worker-list|inbox|task-list`, and `ls`, `cat`, `head`, `tail`, `wc`, "
    "`find`, `grep`, `rg`"
)


def _titles(heading: str, titles: list[str]) -> list[str]:
    return [heading, *(f"- {t}" for t in titles)] if titles else []


def look_prompt(focus: str, history: dict[str, list[str]]) -> str:
    """What a look run is asked. # orca: tmp/orca/src/main/bots/bot-look-around-prompt.ts:54-99
    (pepo's CLI, pepo's read list and quoting rule; no Windows escalation line)."""
    per_run = SUGGESTION_LIMITS["per_run"]
    lines = [
        f"{PROMPT_OPENING} and suggest up to {per_run} next steps for their Suggestions list.",
        "",
        f"This run only reads. Read files, run read-only commands ({READS}), and suggest. "
        "You may chain reads with `;`, `&&` or `||` and end one with `2>&1`; pipes, `$(...)` and "
        "redirects are refused. Anything else is refused; do not retry it, suggest it instead. "
        "Do not edit MEMORY.md or any other file.",
        "",
        f"Look for: {focus.strip() or DEFAULT_FOCUS}",
        "",
        "Also look at `pepo worktree list` and `pepo orchestration worker-list` for work with an "
        "open agent that fits your purpose and the focus above and is not already under a bot. "
        "Suggest taking it over only when you can name a concrete next step and what your owner "
        "could stop keeping track of. Check `pepo bot list` for other bots' purposes and point to "
        "the right bot when that fits better.",
        "",
        *_titles(
            "Still listed (suggest again with the same title only if still true):",
            history.get("open", []),
        ),
        "",
        *_titles(
            "They started these recently, so they act on this kind:", history.get("started", [])
        ),
        "",
        *_titles(
            "They dismissed these: never suggest them again, in any wording:",
            history.get("dismissed", []),
        ),
        "",
        "For each suggestion run "
        "`pepo bot suggest --title '...' --why '...' --ask '...' [--link <url>]`:",
        f"- title: what to do, under {SUGGESTION_LIMITS['title']} characters.",
        "- why: one sentence on why now.",
        "- ask: the message your owner would send you to do it, written as them.",
        "- link: the thread, issue or pull request it is about.",
        "For idle or stale work in your items (`pepo bot item list`), check the item with "
        "`pepo bot item show <number>` first and skip it when it is no longer idle. Name the item "
        "number in the title or why; the ask is a first-person plan for that step, never a "
        "request for this run to take it over.",
        "Quote each value in straight single quotes, on one line, with no apostrophe inside and "
        "no `|`, `&`, `<`, `>`, backtick or `$(`; other quoting is refused. Suggest only things "
        "with a concrete next step; if nothing is worth it, suggest nothing.",
        "",
        f"When done, reply with only {BOT_QUIET_MARKER} to stay silent. If your owner needs a "
        "message, write it without the marker.",
    ]
    out: list[str] = []
    for line in lines:  # no two blank lines in a row (orca's filter, :97)
        if line == "" and out and out[-1] == "":
            continue
        out.append(line)
    return "\n".join(out).strip("\n")


# ------------------------------------------------------------------ run chats


class RunChats:
    """Background run chats (kind "look" / "tidy") of one kind: started through service "bots"
    with a tool policy, followed to their turn end, then closed (closed_at)."""

    kind = ""
    title = ""
    tool_policy = "default"

    def __init__(self, daemon: DaemonContext):
        self.daemon = daemon
        self.running: dict[str, BotChat] = {}  # bot id -> its open run chat
        self._hooked: Any = None
        self._releases: set[asyncio.Task[None]] = set()

    def bots(self) -> Any:
        return self.daemon.service("bots")

    def _hook(self) -> None:
        if not self.daemon.has_service("chat"):
            return
        chat = self.daemon.service("chat")
        if self._hooked is not chat:
            chat.on_turn_end(self._turn_end)
            self._hooked = chat

    def close_stale(self) -> int:
        """At daemon start: a run chat still open lost its turn with the old daemon."""
        now = now_ms()
        with self.daemon.store.tx() as c:
            cur = c.execute(
                "UPDATE bot_chats SET closed_at=? WHERE kind=? AND closed_at IS NULL",
                (now, self.kind),
            )
        return cur.rowcount

    source = ""  # MessageSource.kind of the run's prompt: "look_around" / "tidy_up"

    async def start(self, bot: Bot, prompt: str) -> BotChat:
        svc = self.bots()
        self._hook()
        bc = await svc.start_run_chat(
            bot.id, kind=self.kind, title=self.title, tool_policy=self.tool_policy
        )
        self.running[bot.id] = bc
        try:
            await svc.wake(
                bot.id,
                prompt,
                bot_chat_id=bc.id,
                author="pepo",
                display=pepo_display(self.source, self.title, self.title),
            )
        except BaseException:
            self.running.pop(bot.id, None)
            self.close(bc)
            raise
        return bc

    def close(self, bc: BotChat) -> None:
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE bot_chats SET closed_at=? WHERE id=? AND closed_at IS NULL",
                (now_ms(), bc.id),
            )
        # stop its agent process too, once the turn has wound down (ChatService.release, v2.4)
        chat = self.daemon.service("chat") if self.daemon.has_service("chat") else None
        release = getattr(chat, "release", None)
        if release is not None:
            try:
                task = asyncio.get_running_loop().create_task(release(bc.chat_session_id))
            except RuntimeError:
                task = None
            if task is not None:
                self._releases.add(task)
                task.add_done_callback(self._releases.discard)
        bot = self.bots().ctl.find(bc.bot_id)
        if bot is not None:
            self.bots().ctl.publish_changed(bot)

    async def _turn_end(self, chat_session_id: str, outcome: str) -> None:
        bc = next((c for c in self.running.values() if c.chat_session_id == chat_session_id), None)
        if bc is None:
            return
        self.running.pop(bc.bot_id, None)
        ok = str(outcome) == TurnOutcome.SUCCESS.value
        try:
            await self.finished(bc, ok)
        except Exception:
            log.exception("%s run of %s failed to finish", self.kind, bc.bot_id)
        finally:
            self.close(bc)

    async def finished(self, bc: BotChat, ok: bool) -> None:
        """Subclasses: what the run's end does."""

    def last_text(self, chat_session_id: str) -> str | None:
        """The last assistant text of the chat's newest turn (not `pepo bot reply` notes)."""
        rows = self.daemon.store.conn.execute(
            "SELECT kind, data FROM chat_events WHERE chat_id=? AND seq > COALESCE("
            "(SELECT MAX(seq) FROM chat_events WHERE chat_id=? AND kind IN "
            "('turn_started','user_message')), 0) ORDER BY seq",
            (chat_session_id, chat_session_id),
        ).fetchall()
        text = None
        for r in rows:
            if r["kind"] != "assistant_text":
                continue
            data = json.loads(r["data"])
            if data.get("via") == "bot.reply":
                continue
            if (data.get("text") or "").strip():
                text = data["text"]
        return text


def armed_at(daemon: DaemonContext, bot_id: str) -> int | None:
    """When the bot first had a conversation (orca's armedAt); None before any."""
    return armed_at_conn(daemon.store.conn, bot_id)


def armed_at_conn(conn: Any, bot_id: str) -> int | None:
    marks = ",".join("?" * len(CONVERSATION_KINDS))
    r = conn.execute(
        f"SELECT MIN(created_at) FROM bot_chats WHERE bot_id=? AND kind IN ({marks})",
        (bot_id, *CONVERSATION_KINDS),
    ).fetchone()
    return r[0] if r and r[0] is not None else None


class LookAroundRunner(RunChats):
    kind = LOOK_KIND
    title = LOOK_TITLE
    source = "look_around"
    tool_policy = "read_only"

    def __init__(
        self, daemon: DaemonContext, suggestions: SuggestionStore, tz: tzinfo | None = None
    ):
        super().__init__(daemon)
        self.suggestions = suggestions
        self.tz = tz

    def due(self, bot: Bot, now: int) -> int | None:
        if bot.paused or bot.agent not in LOOK_AGENTS or bot.id in self.running:
            return None
        return due_slot(
            bot.look_around, now=now, armed_at=armed_at(self.daemon, bot.id), tz=self.tz
        )

    async def tick(self, now: int | None = None) -> list[str]:
        """One scheduler pass: start a look for every bot whose slot is due. Returns their ids."""
        now = now if now is not None else now_ms()
        started = []
        for bot in self.bots().list_bots():
            if self.due(bot, now) is None:
                continue
            try:
                await self.run(bot, now)
                started.append(bot.id)
            except Exception:
                log.exception("look around for %s did not start", bot.name)
        return started

    async def run(self, bot: Bot, now: int | None = None) -> BotChat:
        """Start a look now (also `bot.look-around.run`, orca's Look now)."""
        now = now if now is not None else now_ms()
        if bot.paused:
            raise RpcError(ErrorCode.REFUSED, f"{bot.name} is paused", {"code": "bot_paused"})
        if bot.agent not in LOOK_AGENTS:
            raise RpcError(
                ErrorCode.REFUSED,
                f"Look around runs on Claude and Codex; {bot.name} runs {bot.agent}",
                {"code": "agent"},
            )
        if bot.id in self.running:
            raise RpcError(ErrorCode.CONFLICT, "a look is already running", {"code": "running"})
        history = self.suggestions.history(bot.id, now)
        prompt = look_prompt(bot.look_around.focus, history)
        self.bots().ctl.stamp_run(bot.id, "look_around", now)
        return await self.start(bot, prompt)

    def is_look_chat(self, bot_chat_id: str) -> bool:
        return any(c.id == bot_chat_id for c in self.running.values())

    async def finished(self, bc: BotChat, ok: bool) -> None:
        # v2.6 "suggested": once per run, at its end, with what the run itself suggested
        mine = [self.suggestions.get(i) for i in self.suggestions.runs.get(bc.id, [])]
        left = [s for s in mine if s is not None]
        self.suggestions.end_run(bc.bot_id, bc.id, ok=ok)
        if left:
            record_activity(
                self.daemon,
                bc.bot_id,
                "suggested",
                count=len(left),
                title=left[0].title,
                bot_chat_id=bc.id,
            )


__all__ = [
    "EVERY_HOURS",
    "LookAroundRunner",
    "RunChats",
    "due_slot",
    "look_prompt",
    "patch_look_around",
]
