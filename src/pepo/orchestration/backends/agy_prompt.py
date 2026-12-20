"""Antigravity's permission dialog, read from its terminal screen (contracts v2.14,
docs/10-p5.html section 9). Ported from orca
(tmp/orca/src/main/runtime/terminal/wait/antigravity-permission-prompt.ts and
antigravity-permission-prompt-context.ts).

agy's hooks cannot answer a permission prompt, so orca answers it the way a person would: it
reads the dialog at the bottom of the screen and presses the digit of one option. Everything here
is about pressing that digit only when it is safe:

- the dialog must be the last thing on the screen: numbered options 1..N with exactly one cursor
  row, agy's footer hint under them, and one of agy's own permission questions right above
  (PERMISSION_QUESTION_RE, :22-23). Scrollback that merely looks like a dialog never matches;
- only single-use answers are ever offered: the exact "Yes, ..." and "No, ..." labels of agy's
  ToolConfirmationModel (:28-47). A standing rule ("always"), a mode switch or a free-form
  follow-up is a person's to choose;
- allowing is not offered when pepo cannot show the whole request: the dialog's opening is not
  on the screen, the detail was cut, or the question is administrator elevation (:211-215);
- a fingerprint of the question, the request and the options tells one prompt from the next.

Not ported: orca's row metadata (which screen rows are soft-wrapped) and its masking of its own
dispatch tokens split across wrapped rows. pepo's screen snapshot has plain rows; each row is a
line, and the text is cleaned and bounded the way every approval text is (approval_text.bounded).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from .. import approval_text

OPTION_LINE = re.compile(r"^([>\u276f]\s+)?([1-9])\.\s+(.+)$")
FOOTER_HINT = re.compile(r"\u2191/\u2193|esc to cancel|enter\s+confirm", re.I)
IDLE_COMPOSER_HINT = re.compile(r"^\? for shortcuts|^>$", re.I)
LEADING_NON_ASCII = re.compile(r"^[^\x20-\x7e]+\s*")
DECLINED_LINE = re.compile(r"User declined the tool call", re.I)
HORIZONTAL_RULE = re.compile(r"^\u2500{8,}$")
MAX_FOOTER_LINES = 5
MAX_WRAP_LINES_PER_OPTION = 4
DECLINED_TAIL_LINES = 10
PERMISSION_QUESTION = re.compile(
    r"^(?:Run this command\?|Allow sandbox bypass for command execution\?"
    r"|Allow access to this URL\?|Allow access to this file\?|Allow creation of this file\?"
    r"|Allow calling this tool\?|Accept this file edit\?|Grant requested permission\?"
    r"|Allow administrator elevation\?|Allow remote debugging\?)$",
    re.I,
)
# Elevation outlives the request it was asked for, so only a person grants it (:27)
ELEVATION_QUESTION = re.compile(r"^Allow administrator elevation\?$", re.I)
ALLOW_ONCE_LABELS = frozenset(
    {
        "yes, run command",
        "yes, allow access",
        "yes, allow creation",
        "yes, allow tool call",
        "yes, accept this change",
        "yes, grant permission",
        "yes, approve",
        "yes, proceed",
    }
)
REFUSE_ONCE_LABELS = frozenset(
    {
        "no, cancel",
        "no, deny",
        "no, deny access",
        "no, deny creation",
        "no, deny permission",
        "no, deny tool call",
        "no, reject this change",
    }
)
# antigravity-permission-prompt-context.ts:10-19
REASON_LINE = re.compile(r"^Reason:\s*(.+)$", re.I)
LEAD_IN_LINE = re.compile(
    r"^(?:Requesting permission for:|Requested Permission(?:\s*\(Editable\))?:)$", re.I
)
OPENING_BODY_LINE = re.compile(
    r"^(?:Requesting permission for:|Requested Permission(?:\s*\(Editable\))?:"
    r"|(?:Edit|New file):\s+\S)",
    re.I,
)
TOOL_HEADER_SKIP = re.compile(r"^[\u25cf\u25cb\u2514\u23bf>\u276f]")
MAX_SCAN_LINES = 40
MAX_DETAIL_LINES_WITHOUT_RULE = 12


@dataclass(frozen=True)
class Option:
    key: str  # the digit that selects and submits it
    label: str


@dataclass(frozen=True)
class Prompt:
    title: str
    tool: str | None
    detail: str | None
    reason: str | None
    fingerprint: str
    allow: Option | None
    deny: Option | None

    def option(self, decision: str) -> Option | None:
        return self.allow if decision == "allow" else self.deny


def _rows(lines: list[str]) -> tuple[list[str], list[str]]:
    raw = [line for line in lines if line.strip()]
    return raw, [line.strip() for line in raw]


def _label(text: str) -> str:
    return " ".join(text.split()).lower()


def _unique(options: list[tuple[str, str, bool]], labels: frozenset[str]) -> Option | None:
    found = [o for o in options if _label(o[1]) in labels]
    return Option(found[0][0], found[0][1]) if len(found) == 1 else None


def _option_block(
    rows: list[str], last: int, footer_start: int
) -> tuple[int, list[tuple[str, str, bool]]] | None:
    """:63-124. (index of option 1, [(key, label, has the cursor)]) walking up from the last
    option; numbering must be 1..N without a gap and exactly one row has the cursor."""
    entries: list[tuple[int, int, bool, str]] = []
    cursor, wraps = last, 0
    while cursor >= 0:
        row = rows[cursor]
        m = OPTION_LINE.match(row)
        if m:
            number = int(m.group(2))
            entries.append((cursor, number, bool(m.group(1)), m.group(3).strip()))
            wraps = 0
            if number == 1:
                break
            cursor -= 1
            continue
        if not entries or HORIZONTAL_RULE.match(row) or wraps >= MAX_WRAP_LINES_PER_OPTION:
            return None
        wraps += 1
        cursor -= 1
    if len(entries) < 2:
        return None
    entries.reverse()
    options: list[tuple[str, str, bool]] = []
    for i, (index, number, cursored, text) in enumerate(entries):
        if number != i + 1:
            return None
        nxt = entries[i + 1][0] if i + 1 < len(entries) else footer_start
        label = " ".join(" ".join([text, *rows[index + 1 : nxt]]).split())
        options.append((str(number), label, cursored))
    if sum(1 for o in options if o[2]) != 1:
        return None
    return entries[0][0], options


def _dialog(lines: list[str]) -> tuple[list[str], list[str], int, str, list] | None:
    """:137-193. (raw rows, trimmed rows, index of the question, its title, the options)."""
    raw, rows = _rows(lines)
    if len(rows) < 4:
        return None
    last = -1
    for i in range(len(rows) - 1, max(0, len(rows) - 1 - MAX_FOOTER_LINES) - 1, -1):
        if OPTION_LINE.match(rows[i]):
            last = i
            break
    if last < 2:
        return None
    tail = rows[last + 1 :]
    footer = next((i for i, line in enumerate(tail) if FOOTER_HINT.search(line)), -1)
    if (
        not tail
        or footer == -1
        or footer > MAX_WRAP_LINES_PER_OPTION
        or any(IDLE_COMPOSER_HINT.search(line) or HORIZONTAL_RULE.match(line) for line in tail)
    ):
        return None
    block = _option_block(rows, last, last + 1 + footer)
    if block is None or block[0] < 1:
        return None
    question = block[0] - 1
    title = LEADING_NON_ASCII.sub("", rows[question]).strip()
    if not PERMISSION_QUESTION.match(title):
        return None
    return raw, rows, question, title, block[1]


def _context(
    rows: list[str], raw: list[str], question: int
) -> tuple[str | None, str | None, str, str | None, bool]:
    """antigravity-permission-prompt-context.ts:49-147. (tool, detail, the whole request for the
    fingerprint, agy's reason, whether pepo is unsure it shows the whole request)."""

    def unindented(i: int) -> bool:
        return 0 <= i < len(raw) and not raw[i][:1].isspace()

    last_rule = max((i for i in range(question) if HORIZONTAL_RULE.match(rows[i])), default=-1)
    # a requested command can print a rule of its own, hiding the lines above it
    opening = next(
        (
            i
            for i in range(max(last_rule, 0))
            if HORIZONTAL_RULE.match(rows[i]) and LEAD_IN_LINE.match(rows[i + 1])
        ),
        -1,
    )
    rule = opening if opening != -1 else last_rule
    over_scan = rule != -1 and question - rule > MAX_SCAN_LINES
    header = rows[rule - 1] if rule > 0 and not over_scan else None
    tool = (
        header
        if header
        and len(header) <= 40
        and not TOOL_HEADER_SKIP.match(header)
        and not HORIZONTAL_RULE.match(header)
        else None
    )
    verified = (
        rule > 0
        and not over_scan
        and tool is not None
        and rule + 1 < question
        and bool(OPENING_BODY_LINE.match(rows[rule + 1]))
        and unindented(rule - 1)
        and unindented(rule)
        and unindented(rule + 1)
    )
    start = rule + 1 if verified else max(0, question - MAX_DETAIL_LINES_WITHOUT_RULE)
    clipped = not verified and start > 0
    full = "\n".join(rows[rule + 1 if verified else 0 : question])
    reason: str | None = None
    detail_lines: list[str] = []
    for line in rows[start:question]:
        m = REASON_LINE.match(line)
        if m:
            reason = f"{reason} {m.group(1).strip()}" if reason else m.group(1).strip()
            continue
        if LEAD_IN_LINE.match(line):
            continue
        detail_lines.append(line)
    text = "\n".join(detail_lines).strip()
    truncated = len(text) > approval_text.DETAIL_MAX
    detail = approval_text.bounded(text, approval_text.DETAIL_MAX)
    if detail and clipped:
        detail = "...\n" + detail
    unsure = opening != -1 or not verified or truncated
    return (
        approval_text.bounded(tool, 80, one_line=True) if tool else None,
        detail,
        full,
        approval_text.bounded(reason, approval_text.REASON_MAX, one_line=True),
        unsure,
    )


def parse(lines: list[str]) -> Prompt | None:
    """The permission prompt at the bottom of the screen, when one of its single-use answers can
    be given from here; else None (:196-241)."""
    found = _dialog(lines)
    if found is None:
        return None
    raw, rows, question, title, options = found
    tool, detail, full, reason, unsure = _context(rows, raw, question)
    # allowing a request pepo cannot show whole is a person's call, in the worker's terminal
    allow = (
        None if unsure or ELEVATION_QUESTION.match(title) else _unique(options, ALLOW_ONCE_LABELS)
    )
    deny = _unique(options, REFUSE_ONCE_LABELS)
    if allow is None and deny is None:
        return None
    seed = json.dumps([title, full, reason, [[o[0], o[1]] for o in options]], ensure_ascii=False)
    return Prompt(
        title=approval_text.bounded(title, approval_text.TITLE_MAX, one_line=True) or title,
        tool=tool,
        detail=detail,
        reason=reason,
        fingerprint=hashlib.sha256(seed.encode()).hexdigest(),
        allow=allow,
        deny=deny,
    )


def has_dialog(lines: list[str]) -> bool:
    """Any agy permission dialog, also one whose answers are all standing rules (:244-246)."""
    return _dialog(lines) is not None


def shows_declined(lines: list[str]) -> bool:
    """agy's decline notice near the bottom of an idle screen (:252-256)."""
    return any(DECLINED_LINE.search(line) for line in _rows(lines)[1][-DECLINED_TAIL_LINES:])
