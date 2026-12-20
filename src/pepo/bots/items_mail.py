"""What item mail tells the bot: pepo's voice, workflow only. The owner's words are fenced so a
comment can't pose as pepo's instructions; each line names its event for `show --after`.

Near-verbatim port of stablyai/orca @ 19f0a42 (MIT, see THIRD_PARTY_NOTICES.md):
  tmp/orca/src/main/bots/bot-items-mail-text.ts:22-191,284-292 (botItemChangeMail,
  botItemRequestMail), tmp/orca/src/shared/quoted-text-fence.ts:5-33,
  tmp/orca/src/shared/bot-quiet-result.ts:4. "Orca" reads "pepo", `orca bot` reads `pepo bot`.
Left out with their features: images, skills, skipped questions, reassign, 3-day check-backs.
"""

from __future__ import annotations

import re
from typing import Any

from pepo.contracts.models import BotItem, BotItemEvent
from pepo.contracts.status import ItemEventKind, ItemStatus

QUIET_MARKER = "NO_REPLY"  # orca: tmp/orca/src/shared/bot-quiet-result.ts:4
MAIL_SENDER = "pepo:items"  # orca: tmp/orca/src/shared/bots/bot-item-mail-sender.ts:2

STATUS_WORDS = {
    ItemStatus.PLANNED: "Planned",
    ItemStatus.WORKING: "In progress",
    ItemStatus.WAITING: "Waiting",
    ItemStatus.NEEDS_YOU: "Needs you",
    ItemStatus.DONE: "Done",
    ItemStatus.CANCELED: "Canceled",
}

Change = tuple[BotItemEvent, BotItem]


def fence_quoted_text(text: str) -> str:
    """orca: quoted-text-fence.ts:5-14. Fenced with one more '>' than the longest run inside."""
    longest = max((len(m) for m in re.findall(r">+", text)), default=0)
    n = max(3, longest + 1)
    return "\n".join(["<" * n, text, ">" * n])


def inline_untrusted(text: str, limit: int = 200) -> str:
    """orca: quoted-text-fence.ts:25-33. Someone else's words on one line."""
    one = re.sub(r"\s+", " ", re.sub(r"[\[\]\r\n]+", " ", text)).strip()
    return one[:limit]


def _status(v: Any) -> ItemStatus:
    try:
        return ItemStatus(v)
    except ValueError:
        return ItemStatus.WORKING


def _closed(s: ItemStatus) -> bool:
    return s in (ItemStatus.DONE, ItemStatus.CANCELED)


def item_name(item: BotItem) -> str:
    return f'item {item.number} "{inline_untrusted(item.title)}"'


def _status_words(frm: ItemStatus, to: ItemStatus) -> str:
    if to == ItemStatus.DONE:
        return "marked it Done"
    if to == ItemStatus.CANCELED:
        return "canceled it"
    if _closed(frm):
        return f"reopened it as {STATUS_WORDS[to]}"
    return f"moved it to {STATUS_WORDS[to]}"


def _is_answer(ev: BotItemEvent) -> bool:
    return ev.kind == ItemEventKind.COMMENTED and isinstance(ev.data.get("answers"), str)


def _change_words(ev: BotItemEvent) -> str | None:
    if ev.kind == ItemEventKind.COMMENTED:
        return f"answered your question {ev.data['answers']}" if _is_answer(ev) else "commented"
    if ev.kind == ItemEventKind.STATUS:
        note = ev.data.get("note")
        words = _status_words(_status(ev.data.get("from")), _status(ev.data.get("to")))
        return (
            f'{words}: "{inline_untrusted(note, 400)}"' if isinstance(note, str) and note else words
        )
    if ev.kind == ItemEventKind.EDITED:
        return "edited it"
    if ev.kind == ItemEventKind.LINKED:
        return "linked to it"
    return None


def is_self_echo(bot_id: str, changes: list[Change]) -> bool:
    """Every change is the bot's own, from another of its chats: owed, but orca never mails or
    wakes the item's chat for it (only a passive chat note, not ported).
    orca: tmp/orca/src/main/runtime/rpc/methods/bots-items-mail.ts:109-117,144-146."""
    return bool(changes) and all(
        ev.kind != ItemEventKind.REASSIGNED and ev.actor.kind == "bot" and ev.actor.bot_id == bot_id
        for ev, _ in changes
    )


def request_mail(item: BotItem) -> tuple[str, str]:
    """An item added for the bot by someone else (orca: bot-items-mail-text.ts:284-292)."""
    done = f"\nDone means: {inline_untrusted(item.done_means, 400)}" if item.done_means else ""
    return (
        f"New item: {inline_untrusted(item.title)}",
        f'An item was added for you: "{inline_untrusted(item.title)}".{done}\n'
        f"Read it with `pepo bot item show {item.number}`, then do it and keep the item current.",
    )


def change_mail(changes: list[Change]) -> tuple[str, str] | None:
    """The one mail a write sends the chat whose items it changed; None when nothing in it is
    worth a mail (orca: bot-items-mail-text.ts:54-153)."""
    made = next(
        (it for ev, it in changes if ev.kind == ItemEventKind.MADE and ev.actor.kind == "owner"),
        None,
    )
    if made is not None:
        return request_mail(made)
    lead = (
        next(((ev, it) for ev, it in changes if ev.actor.kind == "owner"), None)
        or next(
            (
                (ev, it)
                for ev, it in changes
                if ev.actor.kind == "bot" and ev.actor.bot_id != it.owner_bot_id
            ),
            None,
        )
        or next(((ev, it) for ev, it in changes if ev.actor.kind == "bot"), None)
        or (changes[0] if changes else None)
    )
    actor = lead[0].actor if lead else None
    if actor is None:
        who = None
    elif actor.kind == "owner":
        who = "Your owner"
    elif actor.kind == "bot":
        who = (
            "Your other chat" if lead and actor.bot_id == lead[1].owner_bot_id else "Another agent"
        )
    else:
        who = "pepo"
    lines = [(ev, it, w) for ev, it in changes if (w := _change_words(ev))]
    if not who or not lines:
        return None
    items = {it.uid: it for _, it, _ in lines}
    first = lines[0]
    named = item_name(first[1]) if len(items) == 1 else f"{len(items)} items"
    body = []
    for ev, it, what in lines:
        said = ""
        if ev.kind == ItemEventKind.COMMENTED:
            text = str(ev.data.get("text") or "")
            said = f":\n{fence_quoted_text(text)}" if text.strip() else ""
        body.append(f"- {item_name(it)}: {what} (event e{ev.id}){said}")

    def commented_on(answers: bool) -> set[str]:
        return {
            it.uid
            for ev, it, _ in lines
            if ev.kind == ItemEventKind.COMMENTED and _is_answer(ev) == answers
        }

    replied_on, answered_on = commented_on(False), commented_on(True)

    def moved_with(on: set[str], ev: BotItemEvent, it: BotItem) -> bool:
        return (
            ev.actor.kind == "owner"
            and it.uid in on
            and ev.kind == ItemEventKind.STATUS
            and _status(ev.data.get("from")) == ItemStatus.NEEDS_YOU
            and _status(ev.data.get("to")) == ItemStatus.WORKING
        )

    replied = any(moved_with(replied_on, ev, it) for ev, it, _ in lines)
    tos = [
        _status(ev.data.get("to"))
        for ev, it, _ in lines
        if ev.kind == ItemEventKind.STATUS
        and not (moved_with(replied_on, ev, it) or moved_with(answered_on, ev, it))
    ]
    answered = any(_is_answer(ev) for ev, _, _ in lines)
    again = (
        "A new set of questions replaces any earlier ones still unanswered, so include an "
        "earlier question again only if it still matters."
    )
    nxt = [
        line
        for line in [
            f"{who} answered your question, and the item is In progress again: carry on with "
            f"that answer. {again}"
            if answered
            else None,
            f"{who} replied on the item, so it moved to In progress. {again}" if replied else None,
            "If something linked to a closed item is still running, stop or redirect it."
            if any(_closed(t) for t in tos)
            else None,
            "A Waiting item waits on what its note says: leave it until that happens, and don't "
            "start work on it."
            if ItemStatus.WAITING in tos
            else None,
            "Pick a moved item up from there."
            if any(not _closed(t) and t != ItemStatus.WAITING for t in tos)
            else None,
        ]
        if line is not None
    ]
    subject_what = first[2] if len(lines) == 1 else ("updated" if len(items) == 1 else "changed")
    parts = [f"{who} changed {named}:", *body, ""]
    if nxt:
        parts += [" ".join(nxt), ""]
    parts.append(
        "Check with `pepo bot item show <n>` before acting: items may have changed since, and "
        f"mail can repeat after a crash. If nothing needs doing, stay silent with {QUIET_MARKER}."
    )
    return f"{who} {subject_what} ({named})", "\n".join(parts)
