"""bot_groups, bot_group_members and bot_group_messages (contracts sql/001_init.sql).

orca keeps a group as one JSON record (tmp/orca/src/main/bots/bot-group-store-tables.ts:82-98);
pepo's contract splits it into rows, so this module maps rows <-> models.BotGroup /
BotGroupMessage. Message seq is the table's AUTOINCREMENT, so it only grows (orca's `sequence`).
"""

from __future__ import annotations

import json
import sqlite3

from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.models import BotGroup, BotGroupMember, BotGroupMessage
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import Store
from pepo.contracts.status import GroupReplyMode

NAME_MAX = 64  # BotNameSchema (bot-record-schemas.ts)
MEMBERS_MAX = 32  # BotGroupCreate botIds max (bot-group-command-schemas.ts:19)


class GroupStore:
    def __init__(self, store: Store):
        self.store = store

    @property
    def conn(self) -> sqlite3.Connection:
        return self.store.conn

    # ---------------------------------------------------------------- groups

    def create(
        self,
        name: str,
        bot_ids: list[str],
        reply_mode: GroupReplyMode,
        default_bot_id: str | None,
    ) -> BotGroup:
        name = name.strip()
        if not name or len(name) > NAME_MAX:
            raise RpcError(ErrorCode.INVALID_PARAMS, f"group name must be 1-{NAME_MAX} characters")
        if not bot_ids:
            raise RpcError(ErrorCode.INVALID_PARAMS, "a group needs at least one bot")
        if len(bot_ids) > MEMBERS_MAX:
            raise RpcError(ErrorCode.INVALID_PARAMS, f"a group takes at most {MEMBERS_MAX} bots")
        gid = new_id("bot_group")
        at = now_ms()
        try:
            with self.store.tx() as c:
                c.execute(
                    "INSERT INTO bot_groups(id, name, reply_mode, default_bot_id, created_at) "
                    "VALUES(?,?,?,?,?)",
                    (gid, name, str(reply_mode), default_bot_id, at),
                )
                for bid in bot_ids:
                    c.execute(
                        "INSERT INTO bot_group_members(group_id, bot_id) VALUES(?,?)", (gid, bid)
                    )
        except sqlite3.IntegrityError as e:
            if "UNIQUE" in str(e) and "bot_groups.name" in str(e):
                raise RpcError(ErrorCode.CONFLICT, f"a group named {name!r} exists") from None
            raise RpcError(ErrorCode.NOT_FOUND, f"unknown bot: {e}") from None
        return self.get(gid)

    def find(self, ref: str) -> BotGroup | None:
        row = self.conn.execute(
            "SELECT * FROM bot_groups WHERE id=? OR name=? COLLATE NOCASE ORDER BY id=? DESC",
            (ref, ref, ref),
        ).fetchone()
        return self._group(row) if row else None

    def get(self, ref: str) -> BotGroup:
        g = self.find(ref)
        if g is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"no group {ref!r}")
        return g

    def list(self) -> list[BotGroup]:
        rows = self.conn.execute("SELECT * FROM bot_groups ORDER BY created_at, id").fetchall()
        return [self._group(r) for r in rows]

    def _group(self, row: sqlite3.Row) -> BotGroup:
        members = self.conn.execute(
            "SELECT bot_id, chat_session_id, stopped_through_seq, seen_through_seq, turn "
            "FROM bot_group_members WHERE group_id=? ORDER BY rowid",
            (row["id"],),
        ).fetchall()
        return BotGroup(
            id=row["id"],
            name=row["name"],
            reply_mode=GroupReplyMode(row["reply_mode"]),
            default_bot_id=row["default_bot_id"],
            members=[BotGroupMember(**dict(m)) for m in members],
            created_at=row["created_at"],
        )

    # ---------------------------------------------------------------- members

    def add_member(self, group_id: str, bot_id: str) -> None:
        with self.store.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO bot_group_members(group_id, bot_id, seen_through_seq) "
                "VALUES(?,?,?)",
                # A bot that joins sees no earlier history (a member's life is its session).
                (group_id, bot_id, self.latest_seq(group_id)),
            )

    def remove_member(self, group_id: str, bot_id: str) -> None:
        with self.store.tx() as c:
            c.execute(
                "DELETE FROM bot_group_members WHERE group_id=? AND bot_id=?", (group_id, bot_id)
            )

    def set_member(self, group_id: str, bot_id: str, **fields: object) -> None:
        allowed = {"chat_session_id", "stopped_through_seq", "seen_through_seq", "turn"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"unknown member fields {bad}")
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.store.tx() as c:
            c.execute(
                f"UPDATE bot_group_members SET {cols} WHERE group_id=? AND bot_id=?",
                (*fields.values(), group_id, bot_id),
            )

    def member_of_chat(self, chat_session_id: str) -> tuple[str, str] | None:
        row = self.conn.execute(
            "SELECT group_id, bot_id FROM bot_group_members WHERE chat_session_id=?",
            (chat_session_id,),
        ).fetchone()
        return (row["group_id"], row["bot_id"]) if row else None

    def stop(self, group_id: str, bot_id: str | None = None) -> int:
        """A person's Stop: members' stopped_through_seq becomes the room's newest line, so every
        mention chain rooted at or before it ends. orca: tmp/orca/src/main/bots/bot-group-stop.ts:21-26"""
        seq = self.latest_seq(group_id)
        with self.store.tx() as c:
            if bot_id is None:
                c.execute(
                    "UPDATE bot_group_members SET stopped_through_seq=? WHERE group_id=?",
                    (seq, group_id),
                )
            else:
                c.execute(
                    "UPDATE bot_group_members SET stopped_through_seq=? "
                    "WHERE group_id=? AND bot_id=?",
                    (seq, group_id, bot_id),
                )
        return seq

    def reset_turns(self) -> None:
        """After a daemon restart no member turn is live."""
        with self.store.tx() as c:
            c.execute("UPDATE bot_group_members SET turn='idle' WHERE turn != 'idle'")

    # ---------------------------------------------------------------- messages

    def append(
        self,
        group_id: str,
        author: str,
        text: str,
        bot_id: str | None = None,
        mentions: list[str] | None = None,
    ) -> BotGroupMessage:
        at = now_ms()
        with self.store.tx() as c:
            cur = c.execute(
                "INSERT INTO bot_group_messages(group_id, author, bot_id, text, mentions, "
                "created_at) VALUES(?,?,?,?,?,?)",
                (group_id, author, bot_id, text, json.dumps(mentions or []), at),
            )
            seq = int(cur.lastrowid or 0)
        return BotGroupMessage(
            seq=seq,
            group_id=group_id,
            author=author,  # type: ignore[arg-type]
            bot_id=bot_id,
            text=text,
            mentions=list(mentions or []),
            at=at,
        )

    def message(self, seq: int) -> BotGroupMessage | None:
        row = self.conn.execute("SELECT * FROM bot_group_messages WHERE seq=?", (seq,)).fetchone()
        return self._message(row) if row else None

    def messages(
        self, group_id: str, limit: int = 40, through_seq: int | None = None
    ) -> list[BotGroupMessage]:
        """The room's newest `limit` lines (up to `through_seq`), oldest first."""
        rows = self.conn.execute(
            "SELECT * FROM bot_group_messages WHERE group_id=? AND seq<=? "
            "ORDER BY seq DESC LIMIT ?",
            (group_id, through_seq if through_seq is not None else 2**62, limit),
        ).fetchall()
        return [self._message(r) for r in reversed(rows)]

    def latest_seq(self, group_id: str) -> int:
        row = self.conn.execute(
            "SELECT max(seq) AS s FROM bot_group_messages WHERE group_id=?", (group_id,)
        ).fetchone()
        return int(row["s"] or 0)

    @staticmethod
    def _message(row: sqlite3.Row) -> BotGroupMessage:
        return BotGroupMessage(
            seq=row["seq"],
            group_id=row["group_id"],
            author=row["author"],
            bot_id=row["bot_id"],
            text=row["text"],
            mentions=json.loads(row["mentions"] or "[]"),
            at=row["created_at"],
        )

    # ---------------------------------------------------------------- chat events (lane E's table)

    def turn_events(self, chat_id: str) -> list[tuple[str, dict]]:
        """The events of the chat's last finished turn (from its turn_started to its
        turn_finished), oldest first; with no turn_finished yet, everything since the last
        turn_started. Reads the contract table chat_events, so it works with any ChatService that
        stores there.

        Anchored on turn_finished because the chat service starts a queued next turn (and stores
        its turn_started) right after it schedules the on_turn_end callbacks, and this callback
        may wait on the room lock before it reads."""
        rows = self.conn.execute(
            "WITH fin AS (SELECT max(seq) AS s FROM chat_events"
            "  WHERE chat_id=:c AND kind='turn_finished'),"
            " st AS (SELECT max(seq) AS s FROM chat_events WHERE chat_id=:c"
            "  AND kind='turn_started' AND seq < coalesce((SELECT s FROM fin), 9e18))"
            " SELECT seq, kind, data FROM chat_events WHERE chat_id=:c"
            " AND seq >= coalesce((SELECT s FROM st), 0)"
            " AND seq <= coalesce((SELECT s FROM fin), 9e18) ORDER BY seq",
            {"c": chat_id},
        ).fetchall()
        out = []
        for r in rows:
            try:
                data = json.loads(r["data"]) if r["data"] else {}
            except ValueError:
                data = {}
            out.append((r["kind"], data if isinstance(data, dict) else {}))
        return out
