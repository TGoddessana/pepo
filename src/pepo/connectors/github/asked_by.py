"""The "asked by <name> via <Bot>" line an owner write ends with when a teammate asked.

Ported from orca (MIT, see THIRD_PARTY_NOTICES.md): tmp/orca/src/main/bots/bot-owner-writes.ts:
23-64 (askedByLine, clippedAskedBy, withAskedBy). orca reads the askers from its record of the
turn; pepo's polling connectors pass the names they saw ask at the place (polling.py).
"""

from __future__ import annotations

# tmp/orca/src/main/bots/bot-owner-writes.ts:39
ASKED_BY_MAX_CHARS = 140


def _line(shown: list[str], others: int, bot_name: str) -> str:
    tail = f" and {others} other{'' if others == 1 else 's'}" if others > 0 else ""
    return f"asked by {', '.join(shown)}{tail} via {bot_name}"


def asked_by_line(names: list[str], bot_name: str) -> str | None:
    """None when nobody but the owner asked. Names drop into "and N others" until the line fits;
    a long first name is cut, keeping the bot (bot-owner-writes.ts:41-56)."""
    uniq = list(dict.fromkeys(n for n in names if n))
    if not uniq:
        return None
    for shown in range(len(uniq), 0, -1):
        candidate = _line(uniq[:shown], len(uniq) - shown, bot_name)
        if len(candidate) <= ASKED_BY_MAX_CHARS:
            return candidate
    room = ASKED_BY_MAX_CHARS - len(_line([""], len(uniq) - 1, bot_name)) - 1
    return _line([uniq[0][: max(room, 0)] + "…"], len(uniq) - 1, bot_name)[:ASKED_BY_MAX_CHARS]


def with_asked_by(body: str, names: list[str], bot_name: str) -> str:
    """bot-owner-writes.ts:59-64: append the line unless the body already carries it."""
    line = asked_by_line(names, bot_name)
    if line and line.lower() not in body.lower():
        return f"{body.rstrip()}\n\n{line}"
    return body
