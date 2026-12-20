"""`send --to bot:<name>`: which of the bot's chats it lands in, the files that go with it, and a
bot's own status, which is written on an item and wakes no one.

Ported from orca (stablyai/orca @ 19f0a42, MIT), tmp/orca/src/main/runtime/rpc/methods/
orchestration/messaging/: bot-chat-address.ts (--chat, --chat new, --item), bot-chat-self-mail.ts
(toOtherChat), bot-item-mail-files.ts, bot-status-note.ts.
What pepo's bots cannot do yet, so it is not here:
- files are named in the body as `@path` (they are on this computer); orca also copies them into
  its attachment store and sends images as image blocks
- a status about another bot's item is delivered as mail: pepo's items take comments from their
  own bot only (ItemStore.comment)
- orca refuses a status while the other bot waits for an answer from this one
  (bot-status-waiting-ask.ts); pepo keeps no record of bot requests to ask"""

from __future__ import annotations

import os
import sqlite3
from typing import Any

from pepo.contracts.rpc import ErrorCode, RpcError, SendParams, Sent
from pepo.contracts.runtime import CallContext, registered_handlers

from . import text
from .mailbox import MailboxMixin

NEW_CHAT = "new"  # orca: bot-chat-address.ts:34
CANDIDATES_SHOWN = 6  # orca: bot-status-note.ts:43
OPEN_ITEM = "status NOT IN ('done','canceled')"


def _invalid(message: str) -> RpcError:
    return RpcError(ErrorCode.INVALID_PARAMS, message, {"effects_applied": False})


class BotMailMixin(MailboxMixin):
    def _speaks_for(self, frm: str, worker: sqlite3.Row | None) -> str:
        """A worker speaks for the bot chat that started it."""
        if worker is not None and (worker["creator_handle"] or "").startswith("bot-chat:"):
            return worker["creator_handle"]
        return frm

    def _to_other_chat(self, sender: str, bot: Any, chat_id: str | None) -> bool:
        """Whether mail to this bot lands in a chat other than the sending one; with no chat named
        it lands in the Home Chat (orca: bot-chat-self-mail.ts:9-25)."""
        found = self._svc("bots").bot_of_caller(sender)
        if not found or found[0].id != bot.id:
            return False
        mine = found[1]
        if chat_id is not None:
            return chat_id != mine.id
        return mine.kind != "home" if bot.home_chat_id is None else bot.home_chat_id != mine.id

    def _check_bot_request(
        self,
        frm: str,
        to_h: str,
        mtype: str,
        worker: sqlite3.Row | None,
        chat_id: str | None = None,
    ) -> None:
        """Mail to bot:<name> follows orca's bot request policy (BotService.request_refusal;
        orca: tmp/orca/src/main/bots/bot-request-policy.ts:106-133). The owner and pepo's own
        senders (item mail) are not asking a bot for work. A worker speaks for the chat that
        started it."""
        kind, _, ref = to_h.partition(":")
        if kind != "bot" or frm == "owner" or frm.startswith("pepo:"):
            return
        bots = self._svc("bots")
        if bots is None:
            return
        sender = self._speaks_for(frm, worker)
        try:
            other = self._to_other_chat(sender, bots.get_bot(ref), chat_id)
        except RpcError:
            other = False  # no such bot: the policy names the ones there are
        refusal = bots.request_refusal(
            ref,
            sender=sender,
            type=mtype,
            to_other_chat=other,
            from_worker=worker is not None,
        )
        if refusal is not None:
            raise RpcError(ErrorCode.REFUSED, refusal.message, {"code": refusal.code})

    async def _send_to_bot(self, caller: str, p: SendParams) -> Sent:
        bots = self._svc("bots")
        if bots is None:
            raise RpcError(ErrorCode.UNAVAILABLE, "bots service not running")
        ref = p.to.strip().split(":", 1)[1]
        worker = self.worker_dispatch_of(caller)
        mtype = p.type.value
        try:
            bot = bots.get_bot(ref)
        except RpcError:
            self._check_bot_request(caller, f"bot:{ref}", mtype, worker)
            raise
        if p.item is not None and p.chat is not None:
            raise _invalid("Pass --item or --chat, not both. Nothing was sent.")
        sender = self._speaks_for(caller, worker)
        acting = bots.bot_of_caller(sender)
        if acting and mtype == "status":
            noted = await self._status_note(acting, worker, bot, p)
            if noted is not None:
                return noted
        chat = p.chat.strip() if p.chat is not None else None
        chat_id: str | None = None
        if chat == NEW_CHAT:
            if mtype not in ("handoff", "question"):
                raise _invalid(
                    "--chat new starts a new chat on a bot, yours included, so send it with --to"
                    " bot:<name> and --type handoff or --type question."
                )
            self._check_bot_request(caller, f"bot:{ref}", mtype, worker, NEW_CHAT)
            body = _with_files(p.body, p.files)
            chat_id = (await bots.ensure_chat(bot.id, kind="chat")).id
        else:
            if chat is not None:
                chat_id = self._bot_chat(bot, chat)
            elif p.item is not None:
                chat_id = self._chat_of_item(bot, p.item)
            body = _with_files(p.body, p.files)
        payload = dict(p.payload or {})
        if chat_id is not None:
            payload["bot_chat_id"] = chat_id
        stored = self._store_mail(
            frm=caller,
            to=f"bot:{ref}",
            subject=p.subject,
            body=body,
            mtype=mtype,
            priority=p.priority.value,
            run_id=p.run_id,
            payload=payload,
            thread_id=p.thread_id,
        )
        return await self._finish_send(stored)

    def _bot_chat(self, bot: Any, chat: str) -> str:
        """`--chat <id>`: one of this bot's open chats, by its id or its chat session's."""
        ref = chat.split(":", 1)[1] if chat.startswith(("chat:", "bot-chat:")) else chat
        row = self.conn.execute(
            "SELECT id, closed_at FROM bot_chats WHERE bot_id=?1 AND (id=?2 OR chat_session_id=?2)",
            (bot.id, ref),
        ).fetchone()
        if row is None or row["closed_at"] is not None:
            what = "has no chat" if row is None else "closed its chat"
            raise RpcError(
                ErrorCode.NOT_FOUND,
                f"{bot.name} {what} {chat}, so pick one that `{text.CLI} bot chats --bot"
                f' "{bot.name}"` lists.',
                {"code": "bot_chat_not_found"},
            )
        return row["id"]

    def _chat_of_item(self, bot: Any, number: int) -> str | None:
        """`--item <n>`: the chat that owns the item while it takes mail, else None (Home)."""
        row = self.conn.execute(
            "SELECT i.owner_bot_id, i.chat_id, c.id AS open_chat FROM bot_items i"
            " LEFT JOIN bot_chats c ON c.id = i.chat_id AND c.closed_at IS NULL WHERE i.number=?",
            (number,),
        ).fetchone()
        if row is None:
            raise RpcError(ErrorCode.NOT_FOUND, f"No item {number} on this computer.")
        if row["owner_bot_id"] != bot.id:
            raise _invalid(
                f"Item {number} is not {bot.name}'s, so pick one that `{text.CLI} bot item list"
                f' --bot "{bot.name}"` lists.'
            )
        return row["open_chat"]

    # ------------------------------------------------------------------ a bot's status

    async def _status_note(
        self, acting: Any, worker: sqlite3.Row | None, target: Any, p: SendParams
    ) -> Sent | None:
        """Where a bot's work stands lives on an item: the status is a comment there, and the
        other bot reads it when it needs it. None: deliver it as mail after all."""
        handler = registered_handlers().get("bot.item.comment")
        if handler is None or not self.daemon.has_service("items"):
            return None
        bot, chat = acting
        self._check_bot_request(
            f"bot-chat:{chat.id}" if worker is None else worker["assignee_handle"],
            f"bot:{target.id}",
            "status",
            worker,
        )
        if p.item is not None:
            item = self.conn.execute(
                f"SELECT *, {OPEN_ITEM} AS open FROM bot_items WHERE number=?", (p.item,)
            ).fetchone()
            if item is None:
                raise RpcError(
                    ErrorCode.NOT_FOUND,
                    f"No item {p.item} on this computer, so nothing was recorded."
                    f" `{text.CLI} bot item list` lists yours.",
                )
            if item["owner_bot_id"] != bot.id:
                return None
            if not item["open"]:
                raise RpcError(
                    ErrorCode.BAD_STATE,
                    f"Item {p.item} is closed, so nothing was recorded."
                    + self._others(bot.id, chat.id),
                )
        else:
            item = self._one_open_item(bot.id, chat.id, worker)
        if p.files:
            raise _invalid(
                "A status is recorded on an item, which takes no files this way. Nothing was sent."
            )
        words = f"Status from {bot.name} for {target.name}: {p.subject}"
        if p.body.strip():
            words += f"\n\n{p.body}"
        await handler(
            CallContext(daemon=self.daemon, caller=f"bot-chat:{chat.id}"),
            _comment_params(item["number"], words),
        )
        n = item["number"]
        reader = "your other chat" if target.id == bot.id else target.name
        return Sent(
            message=None,
            next=f"Recorded on item {n}; NOT delivered, {reader} won't see it until it reads that"
            f" item (`{text.CLI} bot item show {n}`). If {reader} must act on this (an approval, a"
            " stop, an instruction), send it as a handoff instead.",
        )

    def _open_items(self, bot_id: str, chat_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            f"SELECT number, title FROM bot_items WHERE owner_bot_id=? AND chat_id=? AND {OPEN_ITEM}"
            " ORDER BY last_activity_at DESC",
            (bot_id, chat_id),
        ).fetchall()

    def _others(self, bot_id: str, chat_id: str) -> str:
        items = self._open_items(bot_id, chat_id)
        return f" Open items in this chat: {_listed(items)}." if items else ""

    def _one_open_item(self, bot_id: str, chat_id: str, worker: sqlite3.Row | None) -> sqlite3.Row:
        """The worker's own item, else the chat's one open item; never a guess between several.
        orca: bot-status-note.ts:168-236"""
        items: list[sqlite3.Row] = []
        if worker is not None:
            items = self.conn.execute(
                "SELECT i.number, i.title FROM bot_items i JOIN bot_item_links l"
                " ON l.item_uid = i.uid AND l.kind='dispatch' AND l.ref=?"
                f" WHERE i.owner_bot_id=? AND i.{OPEN_ITEM} ORDER BY i.last_activity_at DESC",
                (worker["id"], bot_id),
            ).fetchall()
        items = items or self._open_items(bot_id, chat_id)
        if len(items) == 1:
            return items[0]
        if not items:
            raise _invalid(
                "No open item to record this status on, so nothing was sent. If the other bot needs"
                " to act, use --type question or --type handoff; if it is waiting on your answer,"
                f" reply to its message with `{text.CLI} orchestration reply --id <msg>`; to record"
                f" status on your own item, pass --item <n> or run `{text.CLI} bot item comment <n>"
                " --text '...'`; otherwise there is nothing to send, so tell your owner that, and"
                " don't make an item to hold it or offer to send it as a message."
            )
        raise _invalid(
            "A status is recorded on the item it is about, and this chat has several open items:"
            f" {_listed(items)}. Nothing was sent. To answer a bot waiting on you, reply to its"
            f" message (`{text.CLI} orchestration reply --id <msg>`). Otherwise send it again once,"
            " with --item <n> for the one item it is about; if it is about none of them, there is"
            " nothing to record, so don't make an item to hold it or offer to send it as a message."
        )

    # implemented in mail.py
    async def _finish_send(
        self, stored: Any, name: str | None = None, interrupt: str | None = None
    ) -> Sent:
        raise NotImplementedError


def _comment_params(number: int, words: str) -> Any:
    from pepo.contracts.rpc import METHODS

    return METHODS["bot.item.comment"][0].model_validate({"number": number, "text": words})


def _listed(items: list[sqlite3.Row]) -> str:
    names = ", ".join(f"{i['number']} ({i['title']})" for i in items[:CANDIDATES_SHOWN])
    if len(items) > CANDIDATES_SHOWN:
        return f"{names} (showing {CANDIDATES_SHOWN} of {len(items)})"
    return names


def _with_files(body: str, files: list[str]) -> str:
    """orca: bot-item-mail-files.ts:51-54, 83-87 (each file as `@path` under the body)."""
    for f in files:
        if not os.path.isabs(f) or not os.path.isfile(f):
            raise _invalid(f"No file {f} on this computer. Nothing was sent.")
    if not files:
        return body
    return "\n\n".join(x for x in (body.rstrip(), "\n".join(f"@{f}" for f in files)) if x)
