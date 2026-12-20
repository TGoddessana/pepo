"""Who a room post reaches and who a member's reply hands the turn to (docs/02 section 2).

In contracts (v2.0) because both sides read it: the daemon routes posts with it and the TUI
highlights mentions with mention_segments. Pure functions, no I/O.

Near-verbatim port of orca's mention rules:
  tmp/orca/src/shared/bots/bot-group-mentions.ts      (botGroupMentions, botGroupAudience,
                                                       botGroupReplyMentions)
  tmp/orca/src/main/bots/bot-group-mention-handoffs.ts:34 (blankMarkdownCode)
Remote members (paired computers) are not ported. orca's regexes use \\p{L}\\p{N}_; Python's
unicode \\w is the same class for our purposes. Offsets are code points here (UTF-16 units in orca);
blanking keeps every offset either way.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from pepo.contracts.status import GroupReplyMode


class Named(Protocol):
    id: str
    name: str


@dataclass(frozen=True)
class NamedBot:
    id: str
    name: str


@dataclass(frozen=True)
class Room:
    """What the mention rules read of a group: member bot ids and the reply mode."""

    member_ids: tuple[str, ...]
    reply_mode: GroupReplyMode = GroupReplyMode.MENTIONS
    default_bot_id: str | None = None


@dataclass(frozen=True)
class Mention:
    start: int
    end: int
    leading: bool  # part of the address list the text opens with
    match: Literal["member", "everyone", "ambiguous", "none"]
    ids: tuple[str, ...]


class GroupMentionError(Exception):
    """orca's BotFailureError codes (tmp/orca/src/shared/bots/bot-failure-copy.ts)."""

    MESSAGES = {
        "groupMentionAmbiguous": "That @mention matches more than one bot in this group.",
        "groupMentionUnavailable": "A bot mentioned at the start is not in this group.",
        "groupReplierNotMember": "The room's default bot is no longer a member.",
    }

    def __init__(self, code: str):
        super().__init__(self.MESSAGES.get(code, code))
        self.code = code


# orca: tmp/orca/src/shared/bots/bot-group-mentions.ts:20-45
EVERYONE = "@everyone"
MENTION_START = re.compile(r"(^|[^\w.@])@")
MENTION_END = re.compile(r"(?:\Z|[\s,:;!?)]|\.(?:\s|\Z))")
LEADING_GAP = re.compile(r"[\s,:!?]*")
# A member's reply addresses `@Name` wherever the name is not run into more word characters.
REPLY_MENTION_END = re.compile(r"(?!\w)")
QUOTED_ROOM_HISTORY = re.compile(r"<quoted_room_history>[\s\S]*?(?:</quoted_room_history>|\Z)")
# A parsed reply's code and block quotes come blanked already; its quoted strings stay data.
_QUOTED_STRINGS = r"“[^”]*”|\"[^\"\n]*\""
# Code and quoted prose is data, never an address; blanked to keep every offset in place.
_UNADDRESSED_PROSE = (
    r"```[\s\S]*?(?:```|\Z)|~~~[\s\S]*?(?:~~~|\Z)|`[^`\n]*`|^[ \t]*>.*$|" + _QUOTED_STRINGS
)
# A file's `@path` is data too (tmp/orca/src/shared/native-chat/input/composer/agent-image-paste.ts:28)
QUOTED_FILE_REFERENCES = re.compile(r"@\"(?:\\\"|[^\"])*\"|@'[^']*'")
_ROOTED_FILE_REFERENCE = r"@(?:[\\/~]|[a-zA-Z]:[\\/])\S*|"
UNADDRESSED_TEXT = re.compile(_ROOTED_FILE_REFERENCE + _UNADDRESSED_PROSE, re.M)
UNADDRESSED_REPLY = re.compile(_ROOTED_FILE_REFERENCE + _QUOTED_STRINGS, re.M)


def _blank(m: re.Match[str]) -> str:
    return " " * len(m.group(0))


def format_file_reference(path: str) -> str:
    """orca's formatNativeChatFileReference (agent-image-paste.ts:30), for tests and drops."""
    if not re.search(r"[\s@]", path) and not re.match(r"[\"']", path):
        return f"@{path}"
    if '"' not in path:
        return f'@"{path}"'
    if "'" not in path:
        return f"@'{path}'"
    return '@"' + path.replace('"', '\\"') + '"'


def bot_group_mentions(
    text: str,
    members: Sequence[Named],
    everyone: Sequence[str],
    name_end: re.Pattern[str] = MENTION_END,
) -> list[Mention]:
    """Every `@` in `text` that could address someone: the longest member name it spells,
    `@everyone`, or `none` with the unmatched `@word`. orca: bot-group-mentions.ts:49-100"""
    mentions: list[Mention] = []
    leading_end: int | None = 0
    for found in MENTION_START.finditer(text):
        start = found.start() + len(found.group(1))
        # Matches never overlap: an `@` inside a name already matched is part of that name.
        if mentions and start < mentions[-1].end:
            continue
        rest = text[start:]
        leading = leading_end is not None and bool(LEADING_GAP.fullmatch(text[leading_end:start]))
        named = [
            b
            for b in members
            if rest[1 : 1 + len(b.name)].lower() == b.name.lower()
            and name_end.match(rest[1 + len(b.name) :])
        ]
        longest = max([0, *(len(b.name) for b in named)])
        best = [b for b in named if len(b.name) == longest]
        broadcast = bool(re.match(r"@everyone", rest, re.I)) and bool(
            name_end.match(rest[len(EVERYONE) :])
        )
        # A member name spelled here (`Everyone Helper`) wins; one named exactly `Everyone` is
        # ambiguous.
        clash = broadcast and longest == len(EVERYONE) - 1
        if broadcast and not best:
            mention = Mention(start, start + len(EVERYONE), leading, "everyone", tuple(everyone))
        elif best:
            mention = Mention(
                start,
                start + 1 + longest,
                leading,
                "ambiguous" if len(best) > 1 or clash else "member",
                tuple(b.id for b in best),
            )
        else:
            # Up to the next `@`, so an unknown name never swallows a mention right after it.
            word = re.match(r"@[^\s@]*", rest)
            mention = Mention(
                start, start + (len(word.group(0)) if word else 1), leading, "none", ()
            )
        mentions.append(mention)
        leading_end = mention.end if leading else None
    return mentions


def _room_named(room: Room, bots: Sequence[Named]) -> list[Named]:
    return [b for b in bots if b.id in room.member_ids]


def _room_mentions(
    text: str,
    room: Room,
    bots: Sequence[Named],
    name_end: re.Pattern[str] = MENTION_END,
    unaddressed: re.Pattern[str] = UNADDRESSED_TEXT,
) -> list[Mention]:
    masked = unaddressed.sub(_blank, QUOTED_FILE_REFERENCES.sub(_blank, text))
    return bot_group_mentions(masked, _room_named(room, bots), list(room.member_ids), name_end)


def bot_group_reply_mentions(
    prose: str, room: Room, bots: Sequence[Named], speaker_id: str
) -> list[tuple[str, int]]:
    """The other members a member's reply hands off to, each with where it is first named: every
    `@Name` outside quoted strings and quoted history, in order. `prose` already has its Markdown
    code and block quotes blanked (blank_markdown_code). `@everyone` and an ambiguous name reach
    no one; the speaker never itself. orca: bot-group-mentions.ts:139-165"""
    unquoted = QUOTED_ROOM_HISTORY.sub(_blank, prose)
    named: dict[str, int] = {}
    for m in _room_mentions(unquoted, room, bots, REPLY_MENTION_END, UNADDRESSED_REPLY):
        if m.match != "member" or not m.ids:
            continue
        bot_id = m.ids[0]
        if bot_id in room.member_ids and bot_id != speaker_id and bot_id not in named:
            named[bot_id] = m.start
    return list(named.items())


def _reply_mode_audience(room: Room) -> list[str]:
    """Who the reply mode reaches when no one is mentioned. orca: bot-group-mentions.ts:168-177"""
    if room.reply_mode == GroupReplyMode.ALL:
        return list(room.member_ids)
    if room.reply_mode == GroupReplyMode.BOT and room.default_bot_id in room.member_ids:
        return [room.default_bot_id]  # type: ignore[list-item]
    return []


def bot_group_audience(text: str, room: Room, bots: Sequence[Named]) -> list[str]:
    """A leading address list must name members; a later member `@` also addresses it, and an
    unknown `@word` past the leading list stays plain text. With no member named, the reply mode
    decides: all, the default bot, or nobody. orca: bot-group-mentions.ts:198-216"""
    mentions = _room_mentions(text, room, bots)
    if any(m.match == "ambiguous" for m in mentions):
        raise GroupMentionError("groupMentionAmbiguous")
    if any(m.leading and m.match == "none" for m in mentions):
        raise GroupMentionError("groupMentionUnavailable")
    targets = list(dict.fromkeys(i for m in mentions for i in m.ids))
    if targets:
        return targets
    fallback = _reply_mode_audience(room)
    if room.reply_mode == GroupReplyMode.BOT and not fallback:
        raise GroupMentionError("groupReplierNotMember")
    return fallback


def mention_segments(text: str, names: Sequence[str]) -> list[tuple[str, bool]]:
    """Text split at the `@Name` / `@everyone` mentions sending would read, for display.
    orca: bot-group-mentions.ts:290-314 (botGroupMentionSegments)."""
    named = [NamedBot(n, n) for n in names if n]
    out: list[tuple[str, bool]] = []
    cursor = 0
    for m in bot_group_mentions(text, named, []):
        if m.match == "none":
            continue
        if m.start > cursor:
            out.append((text[cursor : m.start], False))
        out.append((text[m.start : m.end], True))
        cursor = m.end
    if cursor < len(text):
        out.append((text[cursor:], False))
    return out


# ---------------------------------------------------------------- Markdown code and quotes

_FENCE_OPEN = re.compile(r" {0,3}(`{3,}|~{3,})")
_QUOTE_LINE = re.compile(r" {0,3}>")
_INDENTED = re.compile(r"(?: {4}|\t)")
_TICKS = re.compile(r"`+")


def _code_spans(text: str, base: int) -> list[tuple[int, int]]:
    """CommonMark inline code: a backtick run opens a span that the next run of the same length
    closes; an unmatched run is literal."""
    runs = [(m.start(), m.end()) for m in _TICKS.finditer(text)]
    out: list[tuple[int, int]] = []
    i = 0
    while i < len(runs):
        s, e = runs[i]
        n = e - s
        close = next((j for j in range(i + 1, len(runs)) if runs[j][1] - runs[j][0] == n), None)
        if close is None:
            i += 1
            continue
        out.append((base + s, base + runs[close][1]))
        i = close + 1
    return out


def blank_markdown_code(reply: str) -> str:
    """`reply` with its Markdown code (fenced, indented, inline) and block quotes blanked in place,
    lines and offsets kept. orca parses with remark (GFM); this is a line-based reading of the same
    blocks. orca: tmp/orca/src/main/bots/bot-group-mention-handoffs.ts:30-62"""
    if "@" not in reply:
        return reply
    lines = reply.split("\n")
    offsets: list[int] = []
    pos = 0
    for line in lines:
        offsets.append(pos)
        pos += len(line) + 1
    ranges: list[tuple[int, int]] = []
    para: list[int] = []  # line indexes of the paragraph being read

    def flush_para() -> None:
        if para:
            a, b = offsets[para[0]], offsets[para[-1]] + len(lines[para[-1]])
            ranges.extend(_code_spans(reply[a:b], a))
            para.clear()

    i = 0
    prev_blank = True
    while i < len(lines):
        line = lines[i]
        fence = _FENCE_OPEN.match(line)
        if fence:
            flush_para()
            mark = fence.group(1)
            close = re.compile(r" {0,3}" + re.escape(mark[0]) + "{" + str(len(mark)) + r",}\s*$")
            j = i + 1
            while j < len(lines) and not close.match(lines[j]):
                j += 1
            last = min(j, len(lines) - 1)
            ranges.append((offsets[i], offsets[last] + len(lines[last])))
            i, prev_blank = last + 1, False
            continue
        if _QUOTE_LINE.match(line):
            flush_para()
            j = i
            # lazy continuation: a quote runs until a blank line
            while j < len(lines) and lines[j].strip() and not _FENCE_OPEN.match(lines[j]):
                j += 1
            ranges.append((offsets[i], offsets[j - 1] + len(lines[j - 1])))
            i, prev_blank = j, False
            continue
        if _INDENTED.match(line) and line.strip() and prev_blank and not para:
            j = i
            last = i
            while j < len(lines) and (_INDENTED.match(lines[j]) or not lines[j].strip()):
                if lines[j].strip():
                    last = j
                j += 1
            ranges.append((offsets[i], offsets[last] + len(lines[last])))
            i, prev_blank = last + 1, False
            continue
        if not line.strip():
            flush_para()
            prev_blank = True
        else:
            para.append(i)
            prev_blank = False
        i += 1
    flush_para()
    if not ranges:
        return reply
    chars = list(reply)
    for a, b in ranges:
        for k in range(a, b):
            if chars[k] != "\n":
                chars[k] = " "
    return "".join(chars)
