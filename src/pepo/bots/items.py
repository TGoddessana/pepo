"""Bot items: what a bot is doing for its owner and what it needs from them (lane G).

The store is the truth: bot_items, bot_item_links and bot_item_events (append-only; `mail` is the
outbox: 'owed' until the item's chat has been told, then 'sent'). Every write is one transaction
whose first event id is its `action`, so one write sends one mail.

Ported from stablyai/orca @ 19f0a42 (MIT, see THIRD_PARTY_NOTICES.md):
- shapes, stale, snooze:   tmp/orca/src/shared/bots/bot-items.ts:8-32,64-77,365-414
- groups:                  tmp/orca/src/shared/bots/bot-item-groups.ts:40-57,89-101
- input checks:            tmp/orca/src/main/bots/bot-items-input.ts:30-266
- add / set:               tmp/orca/src/main/bots/bot-items-edits.ts:36-267
- comment / close / link:  tmp/orca/src/main/bots/bot-items-writes.ts:37-216
- owner writes, outbox:    tmp/orca/src/main/bots/bot-items-owner.ts:52-344
- events, status, snooze:  tmp/orca/src/main/bots/bot-items-tables.ts:115-353
- open work on close:      tmp/orca/src/main/bots/bot-item-close-guard.ts:190-218

Differences from orca, all on purpose:
- one SQLite file (the daemon's), so no read-only/newer-file modes;
- no `--for` requests, teammates, images, skills, PR cache or usage-limit waits (P2 scope);
- the "waiting ask" is the open question event while the item is Needs you (orca keeps it past
  partial answers, bot-item-waiting-ask-keep.ts);
- `needs_you -> waiting` is refused for the owner too (contracts.status.ITEM_TRANSITIONS).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.items import (  # noqa: F401  (re-exported for the daemon side)
    CLOSED,
    activity_at,
    group_items,
    group_of,
    has_live_worker,
    is_snoozed,
    is_stale,
    stale_age_days,
)
from pepo.contracts.models import (
    BotItem,
    BotItemEvent,
    ItemActor,
    ItemAsk,
    ItemLink,
    NeedsYouEntry,
    Question,
)
from pepo.contracts.rpc import AskInput
from pepo.contracts.runtime import Store
from pepo.contracts.status import (
    DAY_MS,
    ITEM_DEFAULT_STALE_DAYS,
    ITEM_LIMITS,
    ITEM_REOPEN_STATUSES,
    ItemErrorCode,
    ItemEventKind,
    ItemLinkKind,
    ItemStatus,
    ItemWorkerState,
    is_open_item_status,
    item_transition_allowed,
)

from .items_ask import ask_text, normalize_ask, question_line
from .items_errors import ItemError, invalid

OWNER = ItemActor(kind="owner")

# orca: tmp/orca/src/shared/bots/bot-item-snooze.ts:5
SNOOZE_MAX_MS = 366 * DAY_MS

# orca: tmp/orca/src/main/bots/bot-items-edits.ts:27-30 (`orca` -> `pepo` in commands)
WAIT_WORDS = {
    "missing": "--status waiting needs --note '<what it waits on>'.",
    "too_long": (
        f"Keep the wait to one line (up to {ITEM_LIMITS['wait']} characters); "
        "put details in --comment."
    ),
}
# orca: tmp/orca/src/main/bots/bot-items-owner.ts:179-183
OWNER_WAIT_WORDS = {
    "missing": "Say what it waits on.",
    "too_long": f"Keep what it waits on to one line, up to {ITEM_LIMITS['wait']} characters.",
}

_TEXT_LIMITS = {
    "title": ITEM_LIMITS["title"],
    "description": ITEM_LIMITS["description"],
    "done_means": ITEM_LIMITS["done_means"],
    "note": ITEM_LIMITS["text"],
    "text": ITEM_LIMITS["text"],
}

# worker_dispatches.state -> what an item shows (bot-items.ts:86-92). The table is lane I's; it is
# read only to tell live workers from settled ones.
_WORKER_STATES = {
    "starting": ItemWorkerState.WORKING,
    "ready": ItemWorkerState.WORKING,
    "stopping": ItemWorkerState.WORKING,
    "start_unknown": ItemWorkerState.UNKNOWN,
    "stop_unknown": ItemWorkerState.UNKNOWN,
    "succeeded": ItemWorkerState.COMPLETED,
    "failed": ItemWorkerState.FAILED,
    "stopped": ItemWorkerState.STOPPED,
    "abandoned": ItemWorkerState.STOPPED,
}


def bot_actor(bot_id: str, chat_id: str) -> ItemActor:
    return ItemActor(kind="bot", bot_id=bot_id, chat_id=chat_id)


def pepo_actor(why: str) -> ItemActor:
    return ItemActor(kind="pepo", why=why)


def event_ref(event_id: int) -> str:
    """orca: bot-items.ts:327 botItemEventId."""
    return f"e{event_id}"


def parse_event_ref(value: str) -> int | None:
    v = value.strip()
    if v.startswith("e"):
        v = v[1:]
    return int(v) if v.isdigit() else None


# ------------------------------------------------------------------------------- input checks


def assert_text(name: str, value: str | None) -> None:
    """orca: bot-items-input.ts:162-173. Longer text is refused, never cut."""
    limit = _TEXT_LIMITS[name]
    if value is not None and len(value) > limit:
        raise invalid(
            f"{name} is {len(value)} characters; the limit is {limit}. "
            "Put the details in a file and link it."
        )


def wait_text(note: str | None, words: dict[str, str]) -> str:
    """orca: bot-items-input.ts:177-189. One line naming what a Waiting item waits on."""
    text = (note or "").strip()
    if not text:
        raise invalid(words["missing"])
    if len(text) > ITEM_LIMITS["wait"] or "\n" in text or "\r" in text:
        raise invalid(words["too_long"])
    return text


def assert_close_force_args(
    to: ItemStatus, note: str | None, reason: str | None, force: bool
) -> None:
    """orca: bot-items-input.ts:30-45."""
    if to == ItemStatus.CANCELED and not (reason or "").strip():
        raise invalid("Canceling needs a reason: --reason '...'")
    if to == ItemStatus.DONE and reason is not None and not force:
        raise invalid("--reason goes with --force; otherwise use --note.")
    if to == ItemStatus.DONE and force and not (reason or "").strip() and not (note or "").strip():
        raise invalid("Closing with --force needs a reason: --force --reason '...'")


def close_fields(
    to: ItemStatus, note: str | None, reason: str | None, force: bool
) -> tuple[str | None, str | None]:
    """(close note, force reason). orca: bot-items-input.ts:47-58."""
    if to == ItemStatus.CANCELED:
        close_note = reason if reason is not None else note
    else:
        close_note = note if (note or "").strip() else reason
    force_reason = (
        reason
        if to == ItemStatus.DONE
        and force
        and (reason or "").strip()
        and (note or "").strip()
        and reason.strip() != note.strip()  # type: ignore[union-attr]
        else None
    )
    return close_note, force_reason


@dataclass
class SetInput:
    """What `set` takes (rpc.ItemSetParams minus the item ref)."""

    status: ItemStatus | None = None
    title: str | None = None
    description: str | None = None
    done_means: str | None = None
    note: str | None = None
    reason: str | None = None
    comment: str | None = None
    ask: AskInput | None = None
    force: bool = False
    expected_version: int | None = None


def assert_set_input(ch: SetInput) -> None:
    """What `set` refuses from its input alone. orca: bot-items-edits.ts:229-267."""
    assert_text("title", ch.title)
    assert_text("description", ch.description)
    assert_text("done_means", ch.done_means)
    assert_text("note", ch.note)
    assert_text("note", ch.reason)
    assert_text("text", ch.comment)
    if ch.force and ch.status not in CLOSED:
        raise invalid("--force goes with --status done or --status canceled.")
    if ch.status in CLOSED:
        assert ch.status is not None
        assert_close_force_args(ch.status, ch.note, ch.reason, ch.force)
    elif ch.reason is not None:
        raise invalid("--reason goes with --status canceled, or with --status done --force.")
    if ch.status == ItemStatus.WAITING:
        wait_text(ch.note, WAIT_WORDS)
    if ch.ask is not None and ch.status != ItemStatus.NEEDS_YOU:
        raise invalid("--ask goes with --status needs-you.")
    if ch.comment is not None and ch.status is None:
        raise invalid("--comment goes with --status; otherwise use `pepo bot item comment`.")
    if ch.title is not None and not ch.title.strip():
        raise invalid("An item needs a title.")


def link_words(kind: str, ref: str) -> str:
    return f"{kind}:{ref}"


def parse_link(ref: str) -> tuple[ItemLinkKind, str]:
    """`dispatch:<id>`, `automation:<id>`, `pr:<owner/repo#n>` or a PR URL, a URL, or a file path
    (orca: tmp/orca/src/cli/specs/bot-items.ts:128 notes; bot-items.ts:338-360)."""
    r = ref.strip()
    if not r:
        raise invalid("A link needs its ref.")
    kind, sep, rest = r.partition(":")
    if sep and kind in ("dispatch", "automation", "pr", "file") and rest:
        return ItemLinkKind(kind), rest
    m = re.match(r"^https?://(?:www\.)?github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)", r, re.I)
    if m:
        return ItemLinkKind.PR, f"{m.group(1)}#{m.group(2)}"
    if re.match(r"^[\w.-]+/[\w.-]+#\d+$", r):
        return ItemLinkKind.PR, r
    if re.match(r"^[a-z][a-z0-9+.-]*://", r, re.I):
        return ItemLinkKind.URL, r
    if r.startswith(("terminal:", "term_")):
        raise invalid(
            "Terminal handles are not links: hand the task to that agent with "
            "`pepo orchestration worker-start --terminal <handle> --item <n>`."
        )
    return ItemLinkKind.FILE, r


# ------------------------------------------------------------------------------- the store


@dataclass
class WriteOutcome:
    uid: str
    event_id: int | None
    created: bool = False
    unchanged: bool = False


@dataclass
class Mail:
    """One owed write for one chat (orca: bot-items-owner.ts:300-332, BotItemMail)."""

    action: int
    owner_bot_id: str
    chat_id: str
    changes: list[tuple[BotItemEvent, BotItem]] = field(default_factory=list)

    @property
    def event_ids(self) -> list[int]:
        return [e.id for e, _ in self.changes]


WorkerStates = Callable[[list[str]], dict[str, ItemWorkerState]]


class ItemStore:
    def __init__(
        self,
        store: Store,
        *,
        now: Callable[[], int] = now_ms,
        worker_states: WorkerStates | None = None,
    ):
        self.store = store
        self.now = now
        self.worker_states = worker_states or self._read_worker_states
        self._action: int | None = None

    @property
    def conn(self) -> sqlite3.Connection:
        return self.store.conn

    # ------------------------------------------------------------ reads

    def row(self, uid: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM bot_items WHERE uid=?", (uid,)).fetchone()

    def uid_of(self, number: int) -> str | None:
        r = self.conn.execute("SELECT uid FROM bot_items WHERE number=?", (number,)).fetchone()
        return r[0] if r else None

    def require_number(self, number: int) -> str:
        uid = self.uid_of(number)
        if uid is None:
            raise ItemError(ItemErrorCode.NOT_FOUND, f"No item {number}.")
        return uid

    def _require(self, uid: str) -> sqlite3.Row:
        r = self.row(uid)
        if r is None:
            raise ItemError(ItemErrorCode.NOT_FOUND, "No such item.")
        return r

    def event_row(self, event_id: int | None) -> sqlite3.Row | None:
        if event_id is None:
            return None
        return self.conn.execute("SELECT * FROM bot_item_events WHERE id=?", (event_id,)).fetchone()

    def get(self, uid: str) -> BotItem:
        return self._item(self._require(uid))

    def events(self, uid: str, after: int = 0, limit: int | None = None) -> list[BotItemEvent]:
        sql = "SELECT * FROM bot_item_events WHERE item_uid=? AND id>? ORDER BY id"
        args: list[Any] = [uid, after]
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit)
        return [self._event(r) for r in self.conn.execute(sql, args).fetchall()]

    def list(
        self,
        *,
        bot_id: str | None = None,
        statuses: list[ItemStatus] | None = None,
        include_closed: bool = False,
        limit: int = ITEM_LIMITS["list_page"],
    ) -> list[BotItem]:
        """Open items by default, newest change first; --all adds closed ones; --status picks
        exact statuses and wins over --all (orca: tmp/orca/src/cli/specs/bot-items.ts:160)."""
        where: list[str] = []
        args: list[Any] = []
        if bot_id:
            where.append("owner_bot_id=?")
            args.append(bot_id)
        if statuses:
            where.append(f"status IN ({','.join('?' * len(statuses))})")
            args += [s.value for s in statuses]
        elif not include_closed:
            where.append("status NOT IN ('done','canceled')")
        sql = "SELECT * FROM bot_items"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY last_activity_at DESC, number DESC LIMIT ?"
        args.append(max(1, min(limit, 100)))
        return [self._item(r) for r in self.conn.execute(sql, args).fetchall()]

    def stale_days(self, bot_id: str) -> int | None:
        r = self.conn.execute("SELECT stale_days FROM bots WHERE id=?", (bot_id,)).fetchone()
        if r is None:
            return ITEM_DEFAULT_STALE_DAYS
        return r[0]

    def bot_name(self, bot_id: str) -> str | None:
        r = self.conn.execute("SELECT name FROM bots WHERE id=?", (bot_id,)).fetchone()
        return r[0] if r else None

    def waiting_ask(self, r: sqlite3.Row) -> int | None:
        """The open ask while the item is Needs you: its bot's question event carrying an ask."""
        if r["status"] != ItemStatus.NEEDS_YOU or r["question_event"] is None:
            return None
        ev = self.event_row(r["question_event"])
        if ev is None or json.loads(ev["actor"]).get("kind") != "bot":
            return None
        return ev["id"] if "ask" in json.loads(ev["data"]) else None

    def needs_you_entries(self) -> list[NeedsYouEntry]:
        """Attention source "items": every Needs you item not snoozed (docs/06 section 2)."""
        now = self.now()
        rows = self.conn.execute(
            "SELECT * FROM bot_items WHERE status='needs_you' "
            "AND (snoozed_until IS NULL OR snoozed_until <= ?)",
            (now,),
        ).fetchall()
        out = []
        for r in rows:
            item = self._item(r, with_links=False)
            line = ""
            if item.ask and item.ask.questions:
                line = question_line(item.ask.questions[0].text)
            elif r["question_event"] is not None:
                ev = self.event_row(r["question_event"])
                if ev is not None:
                    line = question_line(str(json.loads(ev["data"]).get("text") or ""))
            at = self.conn.execute(
                "SELECT MAX(created_at) FROM bot_item_events WHERE item_uid=? AND kind='status' "
                "AND json_extract(data,'$.to')='needs_you'",
                (item.uid,),
            ).fetchone()[0]
            out.append(
                NeedsYouEntry(
                    key=f"item:{item.uid}",
                    kind="item",
                    ref=item.uid,
                    title=f"#{item.number} {line or item.title}",
                    detail=item.title if line else None,
                    source=item.owner_name,
                    bot_id=item.owner_bot_id,
                    chat_id=item.chat_id,
                    at=at or item.updated_at,
                )
            )
        return out

    def next_snooze_end(self) -> int | None:
        """When the next snoozed Needs you item comes back (to recompute Needs you then)."""
        r = self.conn.execute(
            "SELECT MIN(snoozed_until) FROM bot_items WHERE status='needs_you' "
            "AND snoozed_until > ?",
            (self.now(),),
        ).fetchone()
        return r[0] if r and r[0] is not None else None

    # ------------------------------------------------------------ row -> model

    def _event(self, r: sqlite3.Row) -> BotItemEvent:
        return BotItemEvent(
            id=r["id"],
            item_uid=r["item_uid"],
            kind=ItemEventKind(r["kind"]),
            actor=ItemActor.model_validate(json.loads(r["actor"])),
            data=json.loads(r["data"]),
            at=r["created_at"],
        )

    def _links(self, uid: str) -> list[ItemLink]:
        rows = self.conn.execute(
            "SELECT kind, ref FROM bot_item_links WHERE item_uid=? ORDER BY added_event, ref",
            (uid,),
        ).fetchall()
        links = [ItemLink(kind=ItemLinkKind(r["kind"]), ref=r["ref"]) for r in rows]
        dispatches = [ln.ref for ln in links if ln.kind == ItemLinkKind.DISPATCH]
        if dispatches:
            states = self.worker_states(dispatches)
            for ln in links:
                if ln.kind == ItemLinkKind.DISPATCH:
                    ln.state = states.get(ln.ref, ItemWorkerState.MISSING)
        return links

    def _read_worker_states(self, dispatch_ids: list[str]) -> dict[str, ItemWorkerState]:
        marks = ",".join("?" * len(dispatch_ids))
        try:
            rows = self.conn.execute(
                # v2.8: a Dispatch to an already open terminal has no worker row; its own status
                # says how it stands. No row at all: the Dispatch was deleted (missing).
                "SELECT dc.id, COALESCE(wd.state, CASE dc.status WHEN 'completed' THEN 'succeeded'"
                " WHEN 'pending' THEN 'ready' WHEN 'dispatched' THEN 'ready'"
                " ELSE CASE WHEN dc.termination_reason IN ('stopped','abandoned')"
                " THEN dc.termination_reason ELSE 'failed' END END)"
                " FROM dispatch_contexts dc LEFT JOIN worker_dispatches wd ON wd.dispatch_id=dc.id"
                f" WHERE dc.id IN ({marks})",
                dispatch_ids,
            ).fetchall()
        except sqlite3.Error:
            return {d: ItemWorkerState.UNKNOWN for d in dispatch_ids}
        return {r[0]: _WORKER_STATES.get(r[1], ItemWorkerState.UNKNOWN) for r in rows}

    def _chat_kind(self, chat_id: str) -> str:
        try:
            r = self.conn.execute("SELECT kind FROM bot_chats WHERE id=?", (chat_id,)).fetchone()
        except sqlite3.Error:
            r = None
        return r[0] if r else "home"

    def _item(self, r: sqlite3.Row, with_links: bool = True) -> BotItem:
        ask = None
        if r["status"] == ItemStatus.NEEDS_YOU and r["question_event"] is not None:
            ev = self.event_row(r["question_event"])
            data = json.loads(ev["data"]) if ev is not None else {}
            if isinstance(data.get("ask"), dict):
                a = data["ask"]
                ask = ItemAsk(
                    event_id=r["question_event"],
                    context=a.get("context"),
                    questions=[Question.model_validate(q) for q in a.get("questions", [])],
                )
            else:
                ask = ItemAsk(event_id=r["question_event"], context=data.get("text") or None)
        wait_text_, wait_at = None, None
        if r["status"] == ItemStatus.WAITING and r["wait_event"] is not None:
            ev = self.event_row(r["wait_event"])
            if ev is not None:
                wait_text_ = json.loads(ev["data"]).get("note")
                wait_at = ev["created_at"]
        return BotItem(
            uid=r["uid"],
            number=r["number"],
            owner_bot_id=r["owner_bot_id"],
            owner_name=self.bot_name(r["owner_bot_id"]),
            assignee=r["assignee"],
            title=r["title"],
            description=r["description"],
            done_means=r["done_means"],
            status=ItemStatus(r["status"]),
            chat_id=r["chat_id"],
            chat_kind=self._chat_kind(r["chat_id"]),  # type: ignore[arg-type]
            ask=ask,
            close_note=r["close_note"],
            wait_text=wait_text_,
            wait_at=wait_at,
            links=self._links(r["uid"]) if with_links else [],
            version=r["version"],
            last_event_id=r["last_event_id"],
            others_last_event_id=r["others_last_event_id"],
            snoozed_until=r["snoozed_until"],
            last_activity_at=r["last_activity_at"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
            closed_at=r["closed_at"],
        )

    # ------------------------------------------------------------ write steps (tables.ts)

    def _write(self, fn: Callable[[], Any]) -> Any:
        with self.store.tx():
            self._action = None
            try:
                return fn()
            finally:
                self._action = None

    def _append(
        self,
        uid: str,
        kind: ItemEventKind,
        actor: ItemActor,
        data: dict[str, Any],
        mail: bool,
        now: int,
    ) -> int:
        """orca: bot-items-tables.ts:115-158. Pepo's own events and snoozes never reset the stale
        clock; the unseen mark tracks any event not by the owner."""
        cur = self.conn.execute(
            "INSERT INTO bot_item_events(item_uid, kind, actor, data, mail, action, created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                uid,
                kind.value,
                json.dumps(actor.model_dump(mode="json", exclude_none=True)),
                json.dumps(data, ensure_ascii=False),
                "owed" if mail else None,
                self._action or 0,
                now,
            ),
        )
        eid = int(cur.lastrowid or 0)
        if self._action is None:
            self._action = eid
            self.conn.execute("UPDATE bot_item_events SET action=? WHERE id=?", (eid, eid))
        resets = actor.kind != "pepo" and kind not in (
            ItemEventKind.SNOOZED,
            ItemEventKind.UNSNOOZED,
        )
        self.conn.execute(
            "UPDATE bot_items SET version=version+1, last_event_id=?, "
            "last_activity_at=CASE WHEN ? THEN ? ELSE last_activity_at END, updated_at=?, "
            "others_last_event_id=CASE WHEN ? THEN ? ELSE others_last_event_id END WHERE uid=?",
            (eid, int(resets), now, now, int(actor.kind != "owner"), eid, uid),
        )
        return eid

    def _require_owner_write(
        self, r: sqlite3.Row, actor: ItemActor, reopen_to: ItemStatus | None = None
    ) -> None:
        """orca: bot-items-tables.ts:182-198,309-353. The owning bot (or the owner) only, on an
        open item; a reopen to Planned or In progress is the one write a closed item takes, and a
        bot never reopens what its owner canceled."""
        n = r["number"]
        if actor.kind == "bot" and actor.bot_id != r["owner_bot_id"]:
            raise ItemError(
                ItemErrorCode.NOT_OWNER,
                f"Item {n} belongs to another bot. Read it, or ask its bot.",
            )
        if actor.kind not in ("bot", "owner"):
            raise ItemError(ItemErrorCode.NOT_OWNER, f"Only item {n}'s bot or its owner edits it.")
        status = ItemStatus(r["status"])
        if is_open_item_status(status):
            return
        if not reopen_allowed(status, reopen_to):
            closed = "done" if status == ItemStatus.DONE else "canceled"
            raise ItemError(
                ItemErrorCode.ITEM_CLOSED,
                f"Item {n} is {closed}; reopen it with `--status planned` or "
                "`--status in-progress`, or comment on it.",
            )
        if actor.kind == "bot" and status == ItemStatus.CANCELED and self._canceled_by_owner(r):
            raise ItemError(
                ItemErrorCode.ITEM_CLOSED,
                f"Your owner canceled item {n}, so ask them on the item "
                f"(`pepo bot item comment {n} --text '...'`) before reopening it.",
            )

    def _canceled_by_owner(self, r: sqlite3.Row) -> bool:
        ev = self.conn.execute(
            "SELECT actor FROM bot_item_events WHERE item_uid=? AND kind='status' "
            "ORDER BY id DESC LIMIT 1",
            (r["uid"],),
        ).fetchone()
        return ev is not None and json.loads(ev[0]).get("kind") == "owner"

    def _write_status(
        self,
        uid: str,
        status: ItemStatus,
        question: int | None,
        actor: ItemActor,
        now: int,
        close_note: str | None = None,
    ) -> None:
        """orca: bot-items-tables.ts:201-226. Keeps the question only while Needs you and the close
        note only while closed; any move ends a wait; a question or a close ends a snooze."""
        closed = not is_open_item_status(status)
        if closed or status == ItemStatus.NEEDS_YOU:
            self._end_snooze(uid, actor, now)
        self.conn.execute(
            "UPDATE bot_items SET status=?, question_event=?, close_note=?, closed_at=?, "
            "wait_event=NULL WHERE uid=?",
            (
                status.value,
                question if status == ItemStatus.NEEDS_YOU else None,
                close_note if closed else None,
                now if closed else None,
                uid,
            ),
        )

    def _move_to_wait(
        self, r: sqlite3.Row, note: str, actor: ItemActor, mail: bool, now: int
    ) -> int:
        """orca: bot-items-tables.ts:229-241."""
        self._write_status(r["uid"], ItemStatus.WAITING, None, actor, now)
        data = {"from": r["status"], "to": "waiting", "note": note}
        eid = self._append(r["uid"], ItemEventKind.STATUS, actor, data, mail, now)
        self.conn.execute("UPDATE bot_items SET wait_event=? WHERE uid=?", (eid, r["uid"]))
        return eid

    def _move_to_working(self, r: sqlite3.Row, actor: ItemActor, mail: bool, now: int) -> int:
        self._write_status(r["uid"], ItemStatus.WORKING, None, actor, now)
        data = {"from": r["status"], "to": "working"}
        return self._append(r["uid"], ItemEventKind.STATUS, actor, data, mail, now)

    def _wait_text(self, r: sqlite3.Row) -> str | None:
        if r["status"] != ItemStatus.WAITING or r["wait_event"] is None:
            return None
        ev = self.event_row(r["wait_event"])
        note = json.loads(ev["data"]).get("note") if ev is not None else None
        return note if isinstance(note, str) else None

    def _end_snooze(self, uid: str, actor: ItemActor, now: int) -> None:
        """orca: bot-items-tables.ts:251-262."""
        r = self.conn.execute("SELECT snoozed_until FROM bot_items WHERE uid=?", (uid,)).fetchone()
        until = r[0] if r else None
        if until is None:
            return
        self.conn.execute("UPDATE bot_items SET snoozed_until=NULL WHERE uid=?", (uid,))
        if until > now:
            self._append(uid, ItemEventKind.UNSNOOZED, actor, {"early": True}, False, now)

    def _held_links(self, uid: str) -> set[str]:
        rows = self.conn.execute(
            "SELECT kind, ref FROM bot_item_links WHERE item_uid=?", (uid,)
        ).fetchall()
        return {link_words(r[0], r[1]) for r in rows}

    def _insert_links(self, uid: str, links: list[tuple[str, str]], event_id: int) -> None:
        """orca: bot-items-tables.ts:265-283 (one bound for every path that adds links)."""
        held = self._held_links(uid)
        fresh = {link_words(k, r): (k, r) for k, r in links if link_words(k, r) not in held}
        if len(held) + len(fresh) > ITEM_LIMITS["links"]:
            raise invalid(f"An item takes up to {ITEM_LIMITS['links']} links.")
        for k, r in fresh.values():
            self.conn.execute(
                "INSERT INTO bot_item_links(item_uid, kind, ref, added_event) VALUES(?,?,?,?) "
                "ON CONFLICT(item_uid, kind, ref) DO NOTHING",
                (uid, k, r, event_id),
            )

    def _open_work(self, uid: str) -> list[str]:
        """Live workers linked to the item (orca also counts open PRs and active waits)."""
        rows = self.conn.execute(
            "SELECT ref FROM bot_item_links WHERE item_uid=? AND kind='dispatch'", (uid,)
        ).fetchall()
        refs = [r[0] for r in rows]
        if not refs:
            return []
        states = self.worker_states(refs)
        live = (ItemWorkerState.WORKING, ItemWorkerState.UNKNOWN)
        return [
            f"- Live worker: dispatch:{ref} ({states[ref].value})"
            for ref in refs
            if states.get(ref) in live
        ]

    def _assert_close_allowed(self, r: sqlite3.Row, to: ItemStatus, force: bool) -> None:
        """orca: bot-item-close-guard.ts:190-218."""
        if force:
            return
        blockers = self._open_work(r["uid"])
        if not blockers:
            return
        guidance = (
            "Wait for this work to finish, or pass `--force --reason '...'` if closing anyway is "
            "intentional (for example, a review-only audit on someone else's open PR)."
            if to == ItemStatus.DONE
            else "Finish or stop this work first, or pass `--force` with `--reason '...'` if "
            "dropping it is intentional."
        )
        raise ItemError(
            ItemErrorCode.ITEM_HAS_OPEN_WORK,
            "\n".join([f"Item {r['number']} still has open work attached:", *blockers, guidance]),
        )

    # ------------------------------------------------------------ writes (edits.ts, writes.ts)

    def add(
        self,
        *,
        owner_bot_id: str,
        chat_id: str,
        title: str,
        actor: ItemActor,
        description: str | None = None,
        done_means: str | None = None,
        status: ItemStatus = ItemStatus.WORKING,
        links: list[str] | None = None,
    ) -> WriteOutcome:
        """orca: bot-items-edits.ts:36-92 and assertBotItemAddable (bot-items-input.ts:226-241)."""
        parsed = list(dict.fromkeys(parse_link(x) for x in links or []))
        assert_text("title", title)
        assert_text("description", description)
        assert_text("done_means", done_means)
        if not title.strip():
            raise invalid("An item needs a title.")
        if status not in (ItemStatus.PLANNED, ItemStatus.WORKING):
            raise invalid("A new item is planned or in-progress.")
        if len(parsed) > ITEM_LIMITS["links"]:
            raise invalid(f"An item takes up to {ITEM_LIMITS['links']} links.")

        def run() -> WriteOutcome:
            now = self.now()
            uid = new_id("bot_item")
            nxt = self.conn.execute("SELECT COALESCE(MAX(number), 0) + 1 FROM bot_items")
            number = int(nxt.fetchone()[0])
            self.conn.execute(
                "INSERT INTO bot_items(uid, number, owner_bot_id, chat_id, made_by, title, "
                "description, done_means, status, version, last_event_id, last_activity_at, "
                "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,0,0,?,?,?)",
                (
                    uid,
                    number,
                    owner_bot_id,
                    chat_id,
                    json.dumps(actor.model_dump(mode="json", exclude_none=True)),
                    title,
                    description,
                    done_means,
                    status.value,
                    now,
                    now,
                    now,
                ),
            )
            data: dict[str, Any] = {"title": title, "status": status.value}
            if description is not None:
                data["description"] = description
            if done_means is not None:
                data["done_means"] = done_means
            if parsed:
                data["links"] = [link_words(k.value, r) for k, r in parsed]
            # An item the owner adds for a bot is news to that bot: it owes its chat a mail.
            mail = actor.kind == "owner"
            eid = self._append(uid, ItemEventKind.MADE, actor, data, mail, now)
            self._insert_links(uid, [(k.value, r) for k, r in parsed], eid)
            return WriteOutcome(uid, eid, created=True)

        return self._write(run)

    def set(self, uid: str, ch: SetInput, actor: ItemActor) -> WriteOutcome:
        if actor.kind == "owner" and ch.status == ItemStatus.CANCELED and ch.reason is None:
            # The owner cancels with or without a reason (bot-items-owner-cancel.test.ts).
            if not (ch.note or "").strip():
                return self._write(lambda: self._owner_cancel(uid, ch, actor))
            ch = replace(ch, reason=ch.note, note=None)
        assert_set_input(ch)
        return self._write(lambda: self._apply_set(uid, ch, actor))

    def _owner_cancel(self, uid: str, ch: SetInput, actor: ItemActor) -> WriteOutcome:
        r = self._require(uid)
        self._require_owner_write(r, actor, ch.status)
        assert_version(r, ch.expected_version)
        if r["status"] == ItemStatus.CANCELED:
            return WriteOutcome(uid, None, unchanged=True)
        now = self.now()
        self._end_snooze(uid, actor, now)
        self._write_status(uid, ItemStatus.CANCELED, None, actor, now, None)
        data = {"from": r["status"], "to": "canceled"}
        return WriteOutcome(uid, self._append(uid, ItemEventKind.STATUS, actor, data, True, now))

    def _apply_set(self, uid: str, ch: SetInput, actor: ItemActor) -> WriteOutcome:
        """orca: bot-items-edits.ts:94-215."""
        r = self._require(uid)
        self._require_owner_write(r, actor, ch.status)
        assert_version(r, ch.expected_version)
        now = self.now()
        frm = ItemStatus(r["status"])
        words = OWNER_WAIT_WORDS if actor.kind == "owner" else WAIT_WORDS
        wait_note = wait_text(ch.note, words) if ch.status == ItemStatus.WAITING else None
        # The owner's open question never hides behind a quieter status.
        if wait_note is not None and frm == ItemStatus.NEEDS_YOU:
            raise invalid(
                f"Item {r['number']} waits on your owner's answer. It stays Needs you; "
                "put the wait in a comment."
            )
        if (
            ch.status is not None
            and is_open_item_status(frm)
            and not item_transition_allowed(frm, ch.status)
        ):
            raise ItemError(
                ItemErrorCode.BAD_TRANSITION,
                f"Item {r['number']} can't move from {frm} to {ch.status}.",
            )
        mail = mails_item_chat(r, actor)
        fields: dict[str, dict[str, str | None]] = {}
        for name in ("title", "description", "done_means"):
            value = getattr(ch, name)
            if value is None:
                continue
            to = None if value == "" and name != "title" else value
            if to != r[name]:
                fields[name] = {"from": r[name], "to": to}
        edited = bool(fields)
        comment_text = ch.comment if ch.comment and ch.comment.strip() else None
        comment_data: dict[str, Any] | None = None
        if comment_text is not None or ch.ask is not None:
            comment_data = comment_data_of(comment_text, ch.ask)
        status = (
            ch.status
            if ch.status is not None
            and (
                ch.status != frm
                or (ch.status == ItemStatus.NEEDS_YOU and comment_data is not None)
                or (wait_note is not None and wait_note != self._wait_text(r))
            )
            else None
        )
        if not edited and status is None and comment_data is None:
            return WriteOutcome(uid, None, unchanged=True)
        closing = status in CLOSED
        close_note, force_reason = None, None
        if closing:
            assert status is not None
            if actor.kind == "bot":
                self._assert_close_allowed(r, status, ch.force)
            close_note, force_reason = close_fields(status, ch.note, ch.reason, ch.force)
        move_note = close_note if closing else (None if edited else ch.note)

        def move(question: int | None) -> int:
            assert status is not None
            if wait_note is not None:
                return self._move_to_wait(r, wait_note, actor, mail, now)
            self._write_status(uid, status, question, actor, now, close_note if closing else None)
            data: dict[str, Any] = {"from": frm.value, "to": status.value}
            if move_note:
                data["note"] = move_note
            if closing and ch.force:
                data["forced"] = True
            if force_reason:
                data["force_reason"] = force_reason
            return self._append(uid, ItemEventKind.STATUS, actor, data, mail, now)

        # A reopen comes first, so the edits it allows read after it.
        reopening = status is not None and not is_open_item_status(frm)
        event_id = move(None) if reopening else None
        if edited:
            sets = ", ".join(f"{k}=?" for k in fields)
            self.conn.execute(
                f"UPDATE bot_items SET {sets} WHERE uid=?",
                [*(f["to"] if k != "title" else f["to"] or r["title"] for k, f in fields.items()),
                 uid],
            )  # fmt: skip
            data = {"fields": fields}
            if ch.note and status != ItemStatus.DONE and wait_note is None:
                data["note"] = ch.note  # type: ignore[assignment]
            event_id = self._append(uid, ItemEventKind.EDITED, actor, data, mail, now)
        comment = (
            None
            if comment_data is None
            else self._append(uid, ItemEventKind.COMMENTED, actor, comment_data, mail, now)
        )
        event_id = comment or event_id
        if status is not None and not reopening:
            event_id = move(comment)
        return WriteOutcome(uid, event_id)

    def comment(self, uid: str, text: str, actor: ItemActor) -> WriteOutcome:
        """A bot's comment, on any status, closed included (orca: bot-items-writes.ts:39-65).
        The owner's goes through owner_comment."""
        assert_text("text", text)
        if not text.strip():
            raise invalid("A comment needs its text.")

        def run() -> WriteOutcome:
            r = self._require(uid)
            if actor.kind != "bot" or actor.bot_id != r["owner_bot_id"]:
                raise ItemError(
                    ItemErrorCode.NOT_OWNER,
                    f"Item {r['number']} belongs to another bot. Read it, or ask its bot.",
                )
            mail = mails_item_chat(r, actor)
            eid = self._append(
                uid, ItemEventKind.COMMENTED, actor, {"text": text}, mail, self.now()
            )
            return WriteOutcome(uid, eid)

        return self._write(run)

    def close(
        self,
        uid: str,
        to: ItemStatus,
        actor: ItemActor,
        *,
        note: str | None = None,
        reason: str | None = None,
        force: bool = False,
    ) -> WriteOutcome:
        """`done` with an optional note, `cancel` with a reason (orca: bot-items-writes.ts:68-94,
        prepareBotItemClose in bot-items-input.ts:60-76). The owner cancels without one."""
        if actor.kind == "owner":
            return self.set(uid, SetInput(status=to, note=note, reason=reason, force=force), actor)
        assert_text("note", note)
        assert_text("note", reason)
        if to == ItemStatus.CANCELED:
            assert_close_force_args(to, None, reason if reason is not None else note, force)
        else:
            assert_close_force_args(to, note, reason, force)

        def run() -> WriteOutcome:
            r = self._require(uid)
            self._require_owner_write(r, actor)
            self._assert_close_allowed(r, to, force)
            now = self.now()
            close_note, force_reason = close_fields(to, note, reason, force)
            self._write_status(uid, to, None, actor, now, close_note)
            data: dict[str, Any] = {"from": r["status"], "to": to.value}
            if close_note:
                data["note"] = close_note
            if force:
                data["forced"] = True
            if force_reason:
                data["force_reason"] = force_reason
            mail = mails_item_chat(r, actor)
            return WriteOutcome(
                uid, self._append(uid, ItemEventKind.STATUS, actor, data, mail, now)
            )

        return self._write(run)

    def link(self, uid: str, refs: list[str], actor: ItemActor) -> WriteOutcome:
        """orca: bot-items-writes.ts:97-135 and assertBotItemAttach (bot-items-tables.ts:309-332).
        Any agent links its own work to an open item; only the item's own bot links workers it
        did not start (pepo cannot tell who started a worker yet, so another bot's dispatch
        links are refused)."""
        parsed = list(dict.fromkeys(parse_link(x) for x in refs))
        if not parsed:
            raise invalid("Name what to link: `pepo bot item link <n> <ref>...`.")

        def run() -> WriteOutcome:
            r = self._require(uid)
            n = r["number"]
            mine = actor.kind == "bot" and actor.bot_id == r["owner_bot_id"]
            if actor.kind == "bot" and not mine:
                other = next((ref for k, ref in parsed if k == ItemLinkKind.DISPATCH), None)
                if other is not None:
                    raise ItemError(
                        ItemErrorCode.NOT_OWNER,
                        f"Item {n} belongs to another bot: link only workers you started, "
                        f"not dispatch:{other}.",
                    )
            if not is_open_item_status(ItemStatus(r["status"])):
                raise ItemError(ItemErrorCode.ITEM_CLOSED, f"Item {n} is closed. Ask its bot.")
            held = self._held_links(uid)
            fresh = [(k.value, ref) for k, ref in parsed if link_words(k.value, ref) not in held]
            if not fresh:
                return WriteOutcome(uid, None, unchanged=True)
            now = self.now()
            mail = mails_item_chat(r, actor)
            data = {"links": [link_words(k, ref) for k, ref in fresh]}
            eid = self._append(uid, ItemEventKind.LINKED, actor, data, mail, now)
            self._insert_links(uid, fresh, eid)
            # A worker its own bot links picks up Planned, Waiting, or unquestioned Needs you.
            if any(k == "dispatch" for k, _ in fresh) and mine and self._picks_up_on_worker(r):
                eid = self._move_to_working(r, actor, mail, now)
            return WriteOutcome(uid, eid)

        return self._write(run)

    def link_started_worker(
        self, uid: str, dispatch_id: str, bot_id: str | None, chat_id: str | None
    ) -> int | None:
        """`worker-start --item` (lane I calls this): linked once; the item's own bot's start
        moves Planned, Waiting or unquestioned Needs you to In progress (bot-items-writes.ts:142-170)."""

        def run() -> int | None:
            r = self.row(uid)
            if r is None or not is_open_item_status(ItemStatus(r["status"])):
                return None
            if link_words("dispatch", dispatch_id) in self._held_links(uid):
                return None
            actor = bot_actor(bot_id, chat_id) if bot_id and chat_id else pepo_actor("worker-start")
            now = self.now()
            mail = mails_item_chat(r, actor)
            data = {"links": [link_words("dispatch", dispatch_id)]}
            eid = self._append(uid, ItemEventKind.LINKED, actor, data, mail, now)
            self._insert_links(uid, [("dispatch", dispatch_id)], eid)
            if bot_id == r["owner_bot_id"] and self._picks_up_on_worker(r):
                eid = self._move_to_working(r, actor, mail, now)
            return eid

        return self._write(run)

    def _picks_up_on_worker(self, r: sqlite3.Row) -> bool:
        s = r["status"]
        return s in (ItemStatus.PLANNED, ItemStatus.WAITING) or (
            s == ItemStatus.NEEDS_YOU and self.waiting_ask(r) is None
        )

    # ------------------------------------------------------------ owner writes (owner.ts)

    def owner_comment(
        self,
        uid: str,
        text: str,
        actor: ItemActor = OWNER,
        *,
        question_event_id: int | None = None,
        plain: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> WriteOutcome:
        """orca: bot-items-owner.ts:52-133. While the bot asks, a comment not sent as plain is
        the answer; a reply moves a Needs you item to In progress, and owes the chat a mail."""
        assert_text("text", text)
        if not text.strip():
            raise invalid("A comment needs its text.")

        def run() -> WriteOutcome:
            r = self._require(uid)
            n = r["number"]
            status = ItemStatus(r["status"])
            question = (
                self._bot_question(r["question_event"])
                if status == ItemStatus.NEEDS_YOU and r["question_event"] is not None
                else None
            )
            waiting_ask = self.waiting_ask(r) if is_open_item_status(status) else None
            asking = question is not None or waiting_ask is not None
            if question_event_id is not None:
                if not is_open_item_status(status):
                    raise ItemError(ItemErrorCode.ITEM_CLOSED, f"Item {n} is closed.")
                if not asking:
                    raise ItemError(
                        ItemErrorCode.ITEM_CHANGED,
                        f"Item {n} is no longer waiting on that question.",
                    )
                if question_event_id not in (question, waiting_ask):
                    raise ItemError(
                        ItemErrorCode.ITEM_CHANGED,
                        f"Item {n} has a new question. Read it, then reply.",
                    )
            answering = (
                (question_event_id or waiting_ask or question) if asking and not plain else None
            )
            now = self.now()
            data: dict[str, Any] = {"text": text, **(extra or {})}
            if answering is not None:
                data["answers"] = event_ref(answering)
            if plain:
                data["plain"] = True
            eid = self._append(uid, ItemEventKind.COMMENTED, actor, data, True, now)
            self._end_snooze(uid, actor, now)
            # A reply hands the item back to the bot; a plain one leaves an open ask waiting.
            if status == ItemStatus.NEEDS_YOU and not (waiting_ask is not None and plain):
                self._write_status(uid, ItemStatus.WORKING, None, actor, now)
                moved: dict[str, Any] = {"from": status.value, "to": "working"}
                if answering is not None:
                    moved["cause"] = "answer"
                self._append(uid, ItemEventKind.STATUS, actor, moved, True, now)
            return WriteOutcome(uid, eid)

        return self._write(run)

    def _bot_question(self, event_id: int) -> int | None:
        """The bot's question event; the owner's own Needs you note is no question to answer."""
        ev = self.event_row(event_id)
        if ev is None or json.loads(ev["actor"]).get("kind") != "bot":
            return None
        return int(ev["id"])

    def snooze(
        self,
        uid: str,
        until: int | None,
        actor: ItemActor = OWNER,
        *,
        seen_others_event_id: int | None = None,
    ) -> WriteOutcome:
        """orca: bot-items-owner.ts:234-286. Hides an open item from its group until `until`
        (None brings it back); mails nobody. Refused when the bot moved the item after the
        owner's view read it, so a new question is never hidden unseen."""
        now = self.now()
        if until is not None and (until <= now or until > now + SNOOZE_MAX_MS):
            raise invalid("Snooze until a time within the next year.")

        def run() -> WriteOutcome:
            r = self._require(uid)
            n = r["number"]
            if not is_open_item_status(ItemStatus(r["status"])):
                raise ItemError(ItemErrorCode.ITEM_CLOSED, f"Item {n} is closed.")
            if until is not None and seen_others_event_id is not None:
                moved = self.conn.execute(
                    "SELECT 1 FROM bot_item_events WHERE item_uid=? AND id>? AND kind='status' "
                    "AND json_extract(actor,'$.kind') != 'owner' LIMIT 1",
                    (uid, seen_others_event_id),
                ).fetchone()
                if moved:
                    raise ItemError(
                        ItemErrorCode.ITEM_CHANGED,
                        f"Item {n} changed since you looked. Check it, then snooze it again.",
                    )
            cur = r["snoozed_until"]
            if until is None and (cur is None or cur <= now):
                return WriteOutcome(uid, None, unchanged=True)
            self.conn.execute("UPDATE bot_items SET snoozed_until=? WHERE uid=?", (until, uid))
            if until is None:
                eid = self._append(uid, ItemEventKind.UNSNOOZED, actor, {}, False, now)
            else:
                eid = self._append(uid, ItemEventKind.SNOOZED, actor, {"until": until}, False, now)
            return WriteOutcome(uid, eid)

        return self._write(run)

    # ------------------------------------------------------------ outbox (owner.ts:296-343)

    def owed_mail(self, after_action: int = 0, page: int = 50) -> list[Mail]:
        """Mail still owed, oldest write first: one per write and chat."""
        rows = self.conn.execute(
            "SELECT * FROM bot_item_events WHERE mail='owed' AND action IN ("
            " SELECT DISTINCT action FROM bot_item_events WHERE mail='owed' AND action>?"
            " ORDER BY action LIMIT ?) ORDER BY id",
            (after_action, page),
        ).fetchall()
        mails: dict[tuple[int, str, str], Mail] = {}
        items: dict[str, BotItem] = {}
        for row in rows:
            ev = self._event(row)
            if ev.item_uid not in items:
                r = self.row(ev.item_uid)
                if r is None:
                    continue
                items[ev.item_uid] = self._item(r)
            item = items[ev.item_uid]
            key = (row["action"], item.owner_bot_id, item.chat_id)
            m = mails.get(key)
            if m is None:
                m = mails[key] = Mail(row["action"], item.owner_bot_id, item.chat_id)
            m.changes.append((ev, item))
        return list(mails.values())

    def mark_mail_sent(self, event_ids: list[int]) -> None:
        if not event_ids:
            return
        marks = ",".join("?" * len(event_ids))
        with self.store.tx():
            self.conn.execute(
                f"UPDATE bot_item_events SET mail='sent' WHERE mail='owed' AND id IN ({marks})",
                event_ids,
            )


def assert_version(r: sqlite3.Row, expected: int | None) -> None:
    """orca: bot-items-edits.ts:217-227."""
    if expected is not None and r["version"] != expected:
        n = r["number"]
        raise ItemError(
            ItemErrorCode.ITEM_CHANGED,
            f"Item {n} changed since you looked. Read it with `pepo bot item show {n}` and decide "
            "whether your update still applies.",
        )


def mails_item_chat(r: sqlite3.Row, actor: ItemActor) -> bool:
    """orca: bot-items-input.ts:258-261. Any change the item's own chat didn't make mails it."""
    return actor.kind == "owner" or (actor.kind == "bot" and actor.chat_id != r["chat_id"])


def reopen_allowed(frm: ItemStatus, to: ItemStatus | None) -> bool:
    """orca lets a closed item reopen to Planned or In progress with `set --status`
    (tmp/orca/src/main/bots/bot-items-tables.ts:340-353, bot-items-edits.ts:196);
    contracts.status.ITEM_REOPEN_STATUSES since contracts 1.6."""
    return not is_open_item_status(frm) and to in ITEM_REOPEN_STATUSES


def comment_data_of(comment: str | None, ask: AskInput | None) -> dict[str, Any]:
    """orca: bot-items-input.ts:194-212. With an ask: the normalized ask and a readable `text`
    spelling it out; `comment` is its context when the ask has none."""
    if ask is None:
        return {"text": comment or ""}
    normalized = normalize_ask(ask.context if ask.context is not None else comment, ask.questions)
    text = ask_text(normalized)
    assert_text("text", text)
    return {"text": text, "ask": normalized}
