"""Who may ask a bot, and the rules for one bot (or anything acting for one) mailing another.

Ported from orca (MIT, see THIRD_PARTY_NOTICES.md):
- names and limits: tmp/orca/src/shared/bots/bot-record-schemas.ts:31-49,
  tmp/orca/src/shared/bot-types.ts:57-73, tmp/orca/src/main/bots/bot-free-name.ts:5-25
- who may ask: tmp/orca/cloud/packages/connector-contract/src/bot-askers.ts:14-26 (canAskBot);
  orca checks it in Orca Cloud, pepo in the daemon (docs/04 section 7)
- bot-to-bot requests: tmp/orca/src/main/bots/bot-request-policy.ts:9-133
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from pepo.contracts.models import Bot

BOT_NAME_MAX_LENGTH = 64  # orca: tmp/orca/src/shared/bots/bot-record-schemas.ts:31
BOT_MAX_MEMBERS = 200  # orca: tmp/orca/src/shared/bots/bot-record-schemas.ts:33
UNNAMED_BOT_NAME = "New bot"  # orca: tmp/orca/src/shared/bot-types.ts:60

OWNER = "owner"


class BotNameError(ValueError):
    pass


def _has_control(text: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in text)


def check_bot_name(name: str) -> str:
    """The trimmed name, or BotNameError. The name is written into the bot's files; a line break
    would forge their structure. # orca: tmp/orca/src/shared/bots/bot-record-schemas.ts:35-46"""
    name = name.strip()
    if not name:
        raise BotNameError("Missing bot name")
    if len(name) > BOT_NAME_MAX_LENGTH:
        raise BotNameError(f"Bot names are at most {BOT_NAME_MAX_LENGTH} characters")
    if _has_control(name):
        raise BotNameError("Bot names cannot contain control characters")
    return name


def new_bot_name(requested: str, names: Iterable[str]) -> str:
    """`requested`, or with none "New bot", else the first free "New bot 2", "New bot 3"...
    # orca: tmp/orca/src/shared/bot-types.ts:63-73"""
    if requested.strip():
        return requested.strip()
    used = {n.lower() for n in names}
    name, n = UNNAMED_BOT_NAME, 2
    while name.lower() in used:
        name = f"{UNNAMED_BOT_NAME} {n}"
        n += 1
    return name


def name_taken(bots: Iterable[Bot], name: str, except_bot_id: str | None = None) -> bool:
    """True when a bot other than `except_bot_id` holds `name`, in any case.
    # orca: tmp/orca/src/main/bots/bot-free-name.ts:16-25"""
    key = name.strip().lower()
    return any(b.id != except_bot_id and b.name.lower() == key for b in bots)


# ---------------------------------------------------------------------------------- who may ask


def can_ask(bot: Bot, asker: str) -> bool:
    """The owner always; anyone else only when listed in bot.members.

    `asker` is "owner", "<kind>:<id>" (e.g. "slack:U123", "github:octocat", "local:maya") matched
    against a member's kind and id, or a bare id matched against any member's id.
    # orca: tmp/orca/cloud/packages/connector-contract/src/bot-askers.ts:14-26 (canAskBot: owner,
    members; Orca-account shares have no pepo counterpart)
    """
    if asker == OWNER:
        return True
    kind, sep, ref = asker.partition(":")
    for m in bot.members:
        if sep and m.kind == kind and m.id == ref:
            return True
        if not sep and m.id == asker:
            return True
    return False


# ------------------------------------------------------------------------- bot-to-bot requests

# orca: tmp/orca/src/main/bots/bot-request-policy.ts:9
BOT_REQUEST_PURPOSES = ("status", "handoff", "question")


@dataclass(frozen=True)
class Refusal:
    code: str
    message: str


def awaits_answer(purpose: str) -> bool:
    """Status informs: nothing comes back. # orca: tmp/orca/src/main/bots/bot-request-policy.ts:13-15"""
    return purpose != "status"


def bot_not_found(name: str, bots: list[Bot]) -> Refusal:
    """# orca: tmp/orca/src/main/bots/bot-request-policy.ts:37-55 (no paired computers in pepo)"""
    if not bots:
        msg = (
            f"There is no bot named {name} and no other bot on this computer, so do the work "
            "yourself or tell the asker who could."
        )
    else:
        names = ", ".join(b.name for b in bots)
        msg = (
            f"There is no bot named {name} on this computer (its bots: {names}), so pick one of "
            "those or do the work yourself."
        )
    return Refusal("bot_not_found", msg)


# orca: tmp/orca/src/main/bots/bot-request-policy.ts:73-89
BOT_REQUEST_TYPE_REFUSAL = Refusal(
    "bot_request_type",
    "A bot takes --type question (it answers you), --type handoff (it takes over the job) or "
    "--type status (information with no job), so send it again as one of those. To answer a "
    "bot, reply to its message: pepo orchestration reply --id <msg>.",
)
BOT_REQUEST_WORKER_HANDOFF_REFUSAL = Refusal(
    "bot_request_worker",
    "Giving the job away is the call of the bot that started you, so report to it, or send "
    "--type question or --type status if you only need an answer or want to inform.",
)


def request_refusal(
    target: Bot,
    *,
    sender_bot_id: str | None,
    type: str | None,
    to_other_chat: bool = False,
    from_worker: bool = False,
) -> Refusal | None:
    """Whether one bot (or a worker acting for one, or the owner's own agents when sender_bot_id
    is None) may mail `target`. None when allowed.
    # orca: tmp/orca/src/main/bots/bot-request-policy.ts:106-133 (botRequestRefusal)"""
    if sender_bot_id == target.id and not to_other_chat:
        if from_worker:
            return Refusal(
                "bot_self", "That's the chat that started you, so report to it as usual."
            )
        return Refusal(
            "bot_self",
            "You are already in that chat; nothing was sent. Do the work here, or send it to "
            "another of your chats with --chat <id> (`pepo bot chats` lists them).",
        )
    if target.paused:
        return Refusal(
            "bot_paused",
            f"{target.name} is paused, so do the work yourself or tell the asker to try again "
            "once its owner unpauses it.",
        )
    if type not in BOT_REQUEST_PURPOSES:
        return BOT_REQUEST_TYPE_REFUSAL
    if from_worker and type == "handoff":
        return BOT_REQUEST_WORKER_HANDOFF_REFUSAL
    return None


_BOT_ADDRESS = re.compile(r"^bot:", re.IGNORECASE)


def strip_bot_address(ref: str) -> str:
    """`bot:<name>` (orchestration handles) and `<name>` name the same bot."""
    return _BOT_ADDRESS.sub("", ref.strip(), count=1)
