"""bot.overview (contracts v2.6): everything a Bots home card shows, for every bot in one call.

Built from a handful of queries over all bots (no per-bot round trip, no RPC to other services):
the bots, the Needs you list (service "attention"), the chats with a turn running and their last
steps, the in-progress items, the automations' next runs, the connectors and their status, the
newest activity line and each bot's SOUL.md.

State, in this order: paused, needs_you (an open Needs you entry of the bot, which an item in
needs_you is), working (a turn runs in any of its chats), resting.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import tzinfo
from pathlib import Path
from typing import Any

from pepo.contracts.connectors import KIND_LABEL, ConnectorConfig
from pepo.contracts.ids import now_ms
from pepo.contracts.models import (
    Bot,
    BotListen,
    BotNextRun,
    BotOverview,
    BotStep,
    NeedsYouEntry,
)
from pepo.contracts.steps import step_label

from . import look_around, tidy_up
from .activity import needs_entries
from .home import starter_soul

log = logging.getLogger("pepo.bots.overview")

BUSY = ("working", "waiting", "blocked")
STEPS = 3
PURPOSE_MAX = 80
SOUL_READ = 4_000
LOOK_AGENTS = look_around.LOOK_AGENTS

_ASCII = str.maketrans(
    {
        "‘": "'",
        "’": "'",
        "“": '"',
        "”": '"',
        "–": "-",
        "—": "-",
        "…": "...",
        " ": " ",
    }
)
_ID_LIKE = re.compile(r"^[CGDTU][A-Z0-9]{7,}$")  # a Slack id, not a name


# ------------------------------------------------------------------ purpose


def purpose_of(soul: str | None, name: str) -> str | None:
    """One line from SOUL.md: its first real paragraph, as plain text, first sentence, at most
    PURPOSE_MAX chars. None for an empty file or the starter text pepo seeds (a prompt to the
    owner, not a purpose)."""
    if not soul or not soul.strip():
        return None
    starter = starter_soul(name).strip().splitlines()[-1]
    para: list[str] = []
    for raw in soul.splitlines():
        line = raw.strip()
        if not line:
            if para:
                break
            continue
        if line.startswith(("#", "<!--", "---", "```")):
            if para:
                break
            continue
        para.append(line)
    text = " ".join(para)
    if not text or text == starter or re.match(r"^Describe .{1,64} here:", text):
        return None
    text = re.sub(r"[*_`]+", "", text)
    text = re.sub(r"^[-+>]\s+|^\d+[.)]\s+", "", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = " ".join(text.translate(_ASCII).split())
    if not text:
        return None
    first = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0]
    if len(first) <= PURPOSE_MAX:
        return first
    cut = first[: PURPOSE_MAX - 3]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:-") + "..."


def _read_soul(path: Path) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(SOUL_READ)
    except OSError:
        return None


# ------------------------------------------------------------------ listens on


def _names(value: Any) -> list[str]:
    """A list setting, which may also be one string (`pepo connector add --set repos=acme/web`
    keeps a value that is not JSON as text, and the connectors take it as a list of one)."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [v.strip() for v in value if isinstance(v, str) and v.strip()]


def listen_label(cfg: ConnectorConfig) -> str:
    s = cfg.settings
    kind = cfg.kind
    if kind == "github":
        repos = [r.rsplit("/", 1)[-1] for r in _names(s.get("repos"))]
        if repos:
            return ", ".join(repos)
    elif kind == "slack":
        chans = [c for c in (x.lstrip("#") for x in _names(s.get("channels"))) if c]
        names = [f"#{c}" for c in chans if not _ID_LIKE.match(c)]
        if names:
            return ", ".join(names)
        if s.get("team_name"):
            return str(s["team_name"])
    elif kind == "telegram":
        if s.get("bot_username"):
            return "@" + str(s["bot_username"]).lstrip("@")
    elif kind == "linear":
        keys = [k.upper() for k in _names(s.get("team_keys"))]
        if keys:
            return ", ".join(keys)
    return cfg.label or KIND_LABEL.get(kind, kind)


# ------------------------------------------------------------------ the turn's steps


def _steps(conn: Any, chat_id: str) -> tuple[int | None, list[BotStep]]:
    """(when the running turn started, its last STEPS tool calls) for a chat session."""
    r = conn.execute(
        "SELECT seq, at FROM chat_events WHERE chat_id=? AND kind='turn_started'"
        " ORDER BY seq DESC LIMIT 1",
        (chat_id,),
    ).fetchone()
    if r is None:
        return None, []
    rows = conn.execute(
        "SELECT kind, data FROM chat_events WHERE chat_id=? AND seq>? AND kind IN"
        " ('tool_use','tool_result','permission_resolved')",
        (chat_id, r["seq"]),
    ).fetchall()
    uses: list[dict[str, Any]] = []
    errors: dict[str, bool] = {}
    denied: set[str] = set()
    for row in rows:
        try:
            data = json.loads(row["data"] or "{}")
        except ValueError:
            continue
        if row["kind"] == "tool_use":
            uses.append(data)
        elif row["kind"] == "tool_result":
            errors[str(data.get("tool_use_id"))] = bool(data.get("is_error"))
        elif str(data.get("decision")) == "deny":
            denied.add(str(data.get("request_id")))
    out = []
    for u in uses[-STEPS:]:
        tid = str(u.get("tool_use_id"))
        if tid in denied:
            state = "denied"
        elif tid in errors:
            state = "failed" if errors[tid] else "done"
        else:
            state = "doing"
        label = step_label(str(u.get("name") or ""), u.get("input"), u.get("summary"))
        out.append(BotStep(label=label, state=state))  # type: ignore[arg-type]
    return r["at"], out


# ------------------------------------------------------------------ the whole thing


def build(
    daemon: Any, only: str | None = None, now: int | None = None, tz: tzinfo | None = None
) -> list[BotOverview]:
    now = now if now is not None else now_ms()
    svc = daemon.service("bots")
    conn = daemon.store.conn
    bots: list[Bot] = svc.list_bots()
    if only is not None:
        bots = [b for b in bots if b.id == only]
    if not bots:
        return []

    needs: dict[str, list[NeedsYouEntry]] = {}
    if daemon.has_service("attention"):
        for e in needs_entries(daemon):
            if e.bot_id:
                needs.setdefault(e.bot_id, []).append(e)
    else:
        for r in conn.execute(
            "SELECT owner_bot_id, uid, number, title, last_activity_at FROM bot_items"
            " WHERE status='needs_you'"
        ).fetchall():
            needs.setdefault(r["owner_bot_id"], []).append(
                NeedsYouEntry(
                    key=f"item:{r['uid']}",
                    kind="item",
                    ref=r["uid"],
                    title=f"#{r['number']} {r['title']}",
                    bot_id=r["owner_bot_id"],
                    at=r["last_activity_at"],
                )
            )

    busy: dict[str, list[Any]] = {}  # bot id -> chats with a turn running
    marks = ",".join("?" * len(BUSY))
    for r in conn.execute(
        "SELECT b.id AS bc, b.bot_id, b.chat_session_id AS cs FROM bot_chats b"
        f" JOIN chat_sessions c ON c.id=b.chat_session_id WHERE c.status IN ({marks})",
        BUSY,
    ).fetchall():
        busy.setdefault(r["bot_id"], []).append(r)

    doing_item: dict[
        str, tuple[str, int]
    ] = {}  # bot id -> (title, since) of the newest in progress
    for r in conn.execute(
        "SELECT owner_bot_id, title, last_activity_at FROM bot_items WHERE status='working'"
        " ORDER BY last_activity_at"
    ).fetchall():
        doing_item[r["owner_bot_id"]] = (r["title"], r["last_activity_at"])

    autos: dict[str, Any] = {}
    for r in conn.execute(
        "SELECT id, name, bot_id, next_run_at FROM automations WHERE enabled=1"
        " AND bot_id IS NOT NULL AND next_run_at IS NOT NULL ORDER BY next_run_at DESC"
    ).fetchall():
        autos[r["bot_id"]] = r  # the earliest wins: the loop ends on it

    listens: dict[str, list[BotListen]] = {}
    hub = daemon.service("connectors") if daemon.has_service("connectors") else None
    if hub is not None:
        try:
            for cfg in hub.list():
                if not cfg.enabled:
                    continue
                st = hub.status_of(cfg.id)
                listens.setdefault(cfg.bot_id, []).append(
                    BotListen(
                        connector_id=cfg.id,
                        kind=cfg.kind,
                        label=listen_label(cfg),
                        state=st.state if st is not None else "off",
                    )
                )
        except Exception:
            log.exception("reading connectors for the overview")

    last = {}
    if daemon.has_service("bot_activity"):
        last = daemon.service("bot_activity").last_by_bot()

    out = []
    for bot in bots:
        waiting = sorted(needs.get(bot.id, []), key=lambda e: (e.at, e.key))
        state = "resting"
        since: int | None = None
        doing: str | None = None
        doing_chat: str | None = None
        steps: list[BotStep] = []
        turn_at: int | None = None
        newest = -1
        for r in busy.get(bot.id, []):
            at, sts = _steps(conn, r["cs"])
            if at is not None and at > newest:
                newest, turn_at, steps, doing_chat = at, at, sts, r["bc"]
            elif doing_chat is None:
                doing_chat = r["bc"]
        if steps:
            doing = steps[-1].label
        elif bot.id in doing_item:
            doing = doing_item[bot.id][0]
        if bot.paused:
            state, since = "paused", bot.updated_at
        elif waiting:
            state, since = "needs_you", waiting[0].at
        elif busy.get(bot.id):
            state, since = "working", turn_at
        elif bot.id in last:
            since = last[bot.id].at
        out.append(
            BotOverview(
                bot_id=bot.id,
                name=bot.name,
                purpose=purpose_of(_read_soul(svc.ctl.folder_path(bot) / "SOUL.md"), bot.name),
                state=state,  # type: ignore[arg-type]
                since=since,
                doing=doing,
                doing_chat_id=doing_chat if doing is not None else None,
                steps=steps,
                needs=waiting[0] if waiting else None,
                needs_count=len(waiting),
                listens_on=listens.get(bot.id, []),
                next_run=next_run(bot, autos.get(bot.id), conn, now, tz),
                last=last.get(bot.id),
            )
        )
    return out


def next_run(bot: Bot, auto: Any, conn: Any, now: int, tz: tzinfo | None) -> BotNextRun | None:
    """The earliest of the bot's automations, Look around and Tidy up. A paused bot takes
    nothing, so it has none."""
    if bot.paused:
        return None
    best: BotNextRun | None = None
    if auto is not None:
        best = BotNextRun(
            kind="automation", at=auto["next_run_at"], name=auto["name"], automation_id=auto["id"]
        )
    if bot.agent in LOOK_AGENTS:
        armed = look_around.armed_at_conn(conn, bot.id)
        at = look_around.next_slot(bot.look_around, now=now, armed_at=armed, tz=tz)
        if at is not None and (best is None or at < best.at):
            best = BotNextRun(kind="look_around", at=at)
        at = tidy_up.next_slot(bot.tidy_up, now, tz)
        if at is not None and (best is None or at < best.at):
            best = BotNextRun(kind="tidy_up", at=at)
    return best
