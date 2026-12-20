"""The bots on this computer: records in the `bots` table, each homed in a folder under
PepoPaths.bots. Create, update, pause and delete; writes run one at a time so two creates never
write the same home folder.

Ported from orca (MIT, see THIRD_PARTY_NOTICES.md): tmp/orca/src/main/bots/bot-controller.ts
(create :152-164, makeBot :174-191, update :208-250, delete :297-339, serialize :351-356),
tmp/orca/src/main/bots/bot-new-record.ts:17-49, tmp/orca/src/main/bots/bot-home-workspace.ts:69-90.

pepo differences: no folder workspace (the folder is the bot's home, chats start there), no
avatars, connectors, automations, offers or templates. Delete keeps the folder unless asked to
remove it, as orca's `deleteFolder` (tmp/orca/src/shared/rpc-contract/bots-lifecycle-params.ts:233).
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from pepo.contracts.ids import new_id, now_ms
from pepo.contracts.models import Bot, BotChat, BotMember, ChatSession, LookAround, TidyUp
from pepo.contracts.rpc import BotChangedEvent, ErrorCode, RpcError
from pepo.contracts.runtime import DaemonContext

from . import home, policy, templates
from .look_around import patch_look_around
from .tidy_up import patch_tidy_up

BOT_COLUMNS = (
    "id, name, folder, agent, model, permission_mode, paused, members, stale_days, home_chat_id, "
    "created_at, updated_at, look_around, tidy_up, template_id"
)


def _settings(model: type[Any], raw: str | None) -> Any:
    """A JSON settings column (v2.3 look_around / tidy_up): NULL or unreadable = the defaults."""
    if not raw:
        return model()
    try:
        return model.model_validate(json.loads(raw))
    except ValueError:
        return model()


def bot_from_row(r: sqlite3.Row) -> Bot:
    return Bot(
        id=r["id"],
        name=r["name"],
        folder=r["folder"],
        agent=r["agent"],
        model=r["model"],
        permission_mode=r["permission_mode"],
        paused=bool(r["paused"]),
        members=[BotMember.model_validate(m) for m in json.loads(r["members"] or "[]")],
        stale_days=r["stale_days"],
        home_chat_id=r["home_chat_id"],
        look_around=_settings(LookAround, r["look_around"]),
        tidy_up=_settings(TidyUp, r["tidy_up"]),
        template_id=r["template_id"],
        created_at=r["created_at"],
        updated_at=r["updated_at"],
    )


CHAT_TITLE_MAX = 60


def bot_chat_from_row(r: sqlite3.Row) -> BotChat:
    return BotChat(
        id=r["id"],
        bot_id=r["bot_id"],
        chat_session_id=r["chat_session_id"],
        kind=r["kind"],
        title=r["title"],
        created_at=r["created_at"],
        closed_at=r["closed_at"],
    )


def not_found(ref: str) -> RpcError:
    return RpcError(ErrorCode.NOT_FOUND, f"no bot named {ref!r}", {"bot": ref})


class BotController:
    def __init__(self, daemon: DaemonContext):
        self.daemon = daemon
        # One change at a time: two creates must never write the same home folder.
        # orca: tmp/orca/src/main/bots/bot-controller.ts:72-73
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ reads

    @property
    def conn(self) -> sqlite3.Connection:
        return self.daemon.store.conn

    def folder_path(self, bot: Bot) -> Path:
        return self.daemon.paths.bot_home(bot.folder)

    def list(self) -> list[Bot]:
        rows = self.conn.execute(
            f"SELECT {BOT_COLUMNS} FROM bots ORDER BY created_at, name"
        ).fetchall()
        return [bot_from_row(r) for r in rows]

    def find(self, ref: str) -> Bot | None:
        """By id, or by name in any case (`bot:<name>` too)."""
        ref = ref.strip()
        r = self.conn.execute(f"SELECT {BOT_COLUMNS} FROM bots WHERE id=?", (ref,)).fetchone()
        if r is None:
            name = policy.strip_bot_address(ref)
            r = self.conn.execute(
                f"SELECT {BOT_COLUMNS} FROM bots WHERE name=? COLLATE NOCASE", (name,)
            ).fetchone()
        return bot_from_row(r) if r else None

    def get(self, ref: str) -> Bot:
        bot = self.find(ref)
        if bot is None:
            raise not_found(ref)
        return bot

    def chats(self, bot_id: str, include_closed: bool = True) -> list[BotChat]:
        sql = "SELECT * FROM bot_chats WHERE bot_id=?"
        if not include_closed:
            sql += " AND closed_at IS NULL"
        rows = self.conn.execute(sql + " ORDER BY created_at, id", (bot_id,)).fetchall()
        return [bot_chat_from_row(r) for r in rows]

    def bot_chat(self, bot_chat_id: str) -> BotChat | None:
        r = self.conn.execute("SELECT * FROM bot_chats WHERE id=?", (bot_chat_id,)).fetchone()
        return bot_chat_from_row(r) if r else None

    def bot_chat_of_session(self, chat_session_id: str) -> BotChat | None:
        r = self.conn.execute(
            "SELECT * FROM bot_chats WHERE chat_session_id=? ORDER BY created_at DESC LIMIT 1",
            (chat_session_id,),
        ).fetchone()
        return bot_chat_from_row(r) if r else None

    def chat_session(self, chat_session_id: str) -> ChatSession | None:
        r = self.conn.execute(
            "SELECT * FROM chat_sessions WHERE id=?", (chat_session_id,)
        ).fetchone()
        return ChatSession.model_validate(dict(r)) if r else None

    def has_messages(self, chat_session_id: str) -> bool:
        return (
            self.conn.execute(
                "SELECT 1 FROM chat_events WHERE chat_id=? AND kind='user_message' LIMIT 1",
                (chat_session_id,),
            ).fetchone()
            is not None
        )

    def chat_status(self, chat_session_id: str) -> str | None:
        r = self.conn.execute(
            "SELECT status FROM chat_sessions WHERE id=?", (chat_session_id,)
        ).fetchone()
        return r[0] if r else None

    def counts(self, bot_id: str) -> tuple[int, int]:
        """(items that need you, items in progress). Items are lane G's table; read only."""
        rows = self.conn.execute(
            "SELECT status, COUNT(*) FROM bot_items WHERE owner_bot_id=? "
            "AND status IN ('needs_you','working') GROUP BY status",
            (bot_id,),
        ).fetchall()
        by = {r[0]: r[1] for r in rows}
        return by.get("needs_you", 0), by.get("working", 0)

    # ------------------------------------------------------------------ writes

    def publish_changed(self, bot: Bot, removed: bool = False) -> None:
        """bot.changed with the bot's open chats, so the sidebar shows a new chat at once."""
        chats = [] if removed else self.chats(bot.id, False)
        self.daemon.publish("bot.changed", BotChangedEvent(bot=bot, removed=removed, chats=chats))

    async def create(
        self,
        *,
        name: str,
        soul: str | None = None,
        agent: str = "claude",
        model: str | None = None,
        permission_mode: str = "default",
        template: str | None = None,
        purpose: str | None = None,
    ) -> Bot:
        """# orca: tmp/orca/src/main/bots/bot-controller.ts:152-191, bot-new-record.ts:17-49
        v2.3 `template`: a built-in template id (pepo.bots.templates); an empty name becomes the
        template's (free among the bots), an empty soul its SOUL.md seed
        (orca: tmp/orca/src/main/bots/bot-template-create.ts:61-76)."""
        tpl = None
        if template:
            tpl = templates.get_template(template)
            if tpl is None:
                raise RpcError(
                    ErrorCode.INVALID_PARAMS, f"no template {template!r}", {"template": template}
                )
        async with self._lock:
            bots = self.list()
            if tpl is not None and not name.strip():
                name = templates.free_name(tpl.name, (b.name for b in bots))
            name = policy.new_bot_name(name, (b.name for b in bots))
            try:
                name = policy.check_bot_name(name)
            except policy.BotNameError as e:
                raise RpcError(ErrorCode.INVALID_PARAMS, str(e)) from None
            if policy.name_taken(bots, name):
                raise RpcError(ErrorCode.CONFLICT, "bot_name_taken", {"name": name})
            if not agent.strip():
                raise RpcError(ErrorCode.INVALID_PARAMS, "Missing agent")
            now = now_ms()
            bot_id = new_id("bot")
            root = self.daemon.paths.bots
            folder = home.reserve_folder(root, home.folder_name(name))
            bot = Bot(
                id=bot_id,
                name=name,
                folder=folder,
                agent=agent,
                model=model,
                permission_mode=permission_mode,  # type: ignore[arg-type]
                created_at=now,
                updated_at=now,
            )
            if tpl is not None:
                bot.template_id = tpl.id
                if not (soul and soul.strip()):
                    soul = templates.template_soul(name, tpl, purpose)
            path = root / folder
            try:
                home.write_bot_home(path, bot, soul)
                with self.daemon.store.tx() as c:
                    c.execute(
                        "INSERT INTO bots(id, name, folder, agent, model, permission_mode, paused,"
                        " members, stale_days, home_chat_id, created_at, updated_at, template_id)"
                        " VALUES (?,?,?,?,?,?,0,'[]',?,NULL,?,?,?)",
                        (
                            bot.id,
                            bot.name,
                            bot.folder,
                            bot.agent,
                            bot.model,
                            bot.permission_mode,
                            bot.stale_days,
                            now,
                            now,
                            bot.template_id,
                        ),
                    )
            except BaseException:
                # The freshly reserved folder holds nothing of the user's yet.
                # orca: tmp/orca/src/main/bots/bot-home-workspace.ts:84-89
                shutil.rmtree(path, ignore_errors=True)
                raise
            self.publish_changed(bot)
            return bot

    async def update(self, ref: str, **changes: Any) -> Bot:
        """Only the fields given (not None) change. A rename keeps the folder and rewrites the
        generated home files. # orca: tmp/orca/src/main/bots/bot-controller.ts:208-250"""
        async with self._lock:
            bot = self.get(ref)
            fields = {k: v for k, v in changes.items() if v is not None}
            if "name" in fields:
                try:
                    fields["name"] = policy.check_bot_name(fields["name"])
                except policy.BotNameError as e:
                    raise RpcError(ErrorCode.INVALID_PARAMS, str(e)) from None
                if policy.name_taken(self.list(), fields["name"], bot.id):
                    raise RpcError(ErrorCode.CONFLICT, "bot_name_taken", {"name": fields["name"]})
            if "members" in fields:
                members = [BotMember.model_validate(m) for m in fields["members"]]
                if len(members) > policy.BOT_MAX_MEMBERS:
                    raise RpcError(
                        ErrorCode.INVALID_PARAMS, f"at most {policy.BOT_MAX_MEMBERS} members"
                    )
                fields["members"] = members
            if "look_around" in fields:
                fields["look_around"] = patch_look_around(
                    bot.look_around, fields["look_around"], now_ms()
                )
            if "tidy_up" in fields:
                fields["tidy_up"] = patch_tidy_up(bot.tidy_up, fields["tidy_up"])
            if not fields:
                return bot
            updated = bot.model_copy(update={**fields, "updated_at": now_ms()})
            self._save(updated)
            if updated.name != bot.name or updated.members != bot.members:
                home.write_bot_home(self.folder_path(updated), updated)
            self.publish_changed(updated)
            return updated

    async def set_paused(self, ref: str, paused: bool) -> Bot:
        """Paused, a bot takes no turns; its home and chats stay."""
        async with self._lock:
            bot = self.get(ref)
            if bot.paused == paused:
                return bot
            updated = bot.model_copy(update={"paused": paused, "updated_at": now_ms()})
            self._save(updated)
            self.publish_changed(updated)
            return updated

    def set_home_chat(self, bot_id: str, bot_chat_id: str | None) -> Bot:
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE bots SET home_chat_id=?, updated_at=? WHERE id=?",
                (bot_chat_id, now_ms(), bot_id),
            )
        bot = self.get(bot_id)
        self.publish_changed(bot)
        return bot

    async def delete(self, ref: str, *, delete_folder: bool = False) -> Bot:
        """Remove the record (its chats, items, work and group seats go with it by cascade). The
        home folder stays unless `delete_folder`.
        # orca: tmp/orca/src/main/bots/bot-controller.ts:297-339"""
        async with self._lock:
            bot = self.get(ref)
            path = self.folder_path(bot)
            if delete_folder:
                try:
                    home.assert_owns_home(path, bot.id)
                except home.BotFolderNotOwned:
                    raise RpcError(
                        ErrorCode.REFUSED, "bot_folder_not_owned", {"folder": str(path)}
                    ) from None
                # Before the record goes, so a failed removal can be retried.
                home.remove_home(path, bot.id)
            with self.daemon.store.tx() as c:
                c.execute("DELETE FROM bots WHERE id=?", (bot.id,))
            self.publish_changed(bot, removed=True)
            return bot

    def _save(self, bot: Bot) -> None:
        members = json.dumps([m.model_dump(mode="json", exclude_none=True) for m in bot.members])
        with self.daemon.store.tx() as c:
            c.execute(
                "UPDATE bots SET name=?, agent=?, model=?, permission_mode=?, paused=?, members=?,"
                " stale_days=?, home_chat_id=?, updated_at=?, look_around=?, tidy_up=?"
                " WHERE id=?",
                (
                    bot.name,
                    bot.agent,
                    bot.model,
                    bot.permission_mode,
                    int(bot.paused),
                    members,
                    bot.stale_days,
                    bot.home_chat_id,
                    bot.updated_at,
                    bot.look_around.model_dump_json(),
                    bot.tidy_up.model_dump_json(),
                    bot.id,
                ),
            )

    def stamp_run(self, bot_id: str, column: str, at: int) -> Bot | None:
        """v2.3: set `last_at` in the look_around or tidy_up JSON in place, so a run finishing never
        undoes an edit the owner made meanwhile (NULL reads as the defaults). Publishes
        bot.changed."""
        if column not in ("look_around", "tidy_up"):
            raise ValueError(column)
        with self.daemon.store.tx() as c:
            c.execute(
                f"UPDATE bots SET {column}=json_set(COALESCE({column}, '{{}}'), '$.last_at', ?)"
                " WHERE id=?",
                (at, bot_id),
            )
        bot = self.find(bot_id)
        if bot is not None:
            self.publish_changed(bot)
        return bot

    def name_chat_after_first_message(self, chat: BotChat) -> BotChat | None:
        """Give an unnamed side chat the first line of its first message as its title. None when
        it keeps its name (or has no message yet)."""
        if chat.kind != "chat" or chat.title:
            return None
        row = self.conn.execute(
            "SELECT data FROM chat_events WHERE chat_id=? AND kind='user_message'"
            " ORDER BY seq LIMIT 1",
            (chat.chat_session_id,),
        ).fetchone()
        text = str(json.loads(row["data"]).get("text") or "").strip() if row else ""
        if not text:
            return None
        title = " ".join(text.splitlines()[0].split())
        if len(title) > CHAT_TITLE_MAX:
            title = title[: CHAT_TITLE_MAX - 3].rstrip() + "..."
        with self.daemon.store.tx() as c:
            c.execute("UPDATE bot_chats SET title=? WHERE id=?", (title, chat.id))
            c.execute(
                "UPDATE chat_sessions SET title=? WHERE id=? AND title IS NULL",
                (title, chat.chat_session_id),
            )
        return chat.model_copy(update={"title": title})

    def insert_bot_chat(self, chat: BotChat) -> None:
        with self.daemon.store.tx() as c:
            c.execute(
                "INSERT INTO bot_chats(id, bot_id, chat_session_id, kind, title, created_at,"
                " closed_at) VALUES (?,?,?,?,?,?,?)",
                (
                    chat.id,
                    chat.bot_id,
                    chat.chat_session_id,
                    chat.kind,
                    chat.title,
                    chat.created_at,
                    chat.closed_at,
                ),
            )
