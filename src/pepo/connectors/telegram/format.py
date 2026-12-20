"""Markdown to Telegram HTML, phone-friendly table cards, and a tag-balancing 4,096 chunker.

Ported nearly as-is from tmp/orca/src/main/telegram/telegram-format.ts (MIT, see
THIRD_PARTY_NOTICES.md). One change: orca measures JavaScript string length (UTF-16 code units);
Python strings count code points, so lengths here are measured in UTF-16 units (`u16len`) to keep
the same limit, and there is no surrogate pair to protect when cutting.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

TELEGRAM_MAX_MESSAGE_CHARS = 4096  # tmp/orca/src/main/telegram/telegram-format.ts:3

_SAFE_LINK_PROTOCOL = re.compile(r"^(?:https?:|tg:)", re.I)


def u16len(text: str) -> int:
    """Length in UTF-16 code units (what Telegram and orca count)."""
    return len(text) + sum(1 for ch in text if ord(ch) > 0xFFFF)


def escape_telegram_html(text: str) -> str:
    """tmp/orca/src/main/telegram/telegram-format.ts:10-12"""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _escape_attr(url: str) -> str:
    return escape_telegram_html(url).replace('"', "&quot;")


def _format_inline_emphasis(raw: str) -> str:
    """tmp/orca/src/main/telegram/telegram-format.ts:46-53"""
    out = escape_telegram_html(raw)
    out = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", out)
    out = re.sub(r"~~(.+?)~~", r"<s>\1</s>", out)
    out = re.sub(r"(^|[\s(])\*([^*\n]+)\*(?=$|[\s).,!?:;])", r"\1<i>\2</i>", out)
    out = re.sub(r"(^|[\s(])_([^_\n]+)_(?=$|[\s).,!?:;])", r"\1<i>\2</i>", out)
    return out


def _format_inline_markdown(raw: str) -> str:
    """tmp/orca/src/main/telegram/telegram-format.ts:18-44"""
    code: list[str] = []

    def _code(m: re.Match[str]) -> str:
        code.append(f"<code>{escape_telegram_html(m.group(1))}</code>")
        return f"CODE{len(code) - 1}"

    text = re.sub(r"`([^`\n]+)`", _code, raw)
    links: list[str] = []

    def _link(m: re.Match[str]) -> str:
        label, url = m.group(1), m.group(2)
        if not _SAFE_LINK_PROTOCOL.search(url):
            return f"{label} ({url})"
        links.append(f'<a href="{_escape_attr(url)}">{_format_inline_emphasis(label)}</a>')
        return f"LINK{len(links) - 1}"

    # The URL may not hold a code placeholder (orca's class has literal U+E000 U+E001 in it,
    # tmp/orca/src/main/telegram/telegram-format.ts:26).
    text = re.sub(r"\[([^\]]+)\]\(([^)\s\ue000\ue001]+)\)", _link, text)
    text = _format_inline_emphasis(text)
    text = re.sub(
        r"LINK(\d+)",
        lambda m: links[int(m.group(1))] if int(m.group(1)) < len(links) else "",
        text,
    )
    text = re.sub(
        r"CODE(\d+)",
        lambda m: code[int(m.group(1))] if int(m.group(1)) < len(code) else "",
        text,
    )
    return text


def _parse_table_row(line: str) -> list[str]:
    """tmp/orca/src/main/telegram/telegram-format.ts:55-58"""
    trimmed = re.sub(r"\|$", "", re.sub(r"^\|", "", line.strip()))
    return [cell.strip().replace("\\|", "|") for cell in re.split(r"(?<!\\)\|", trimmed)]


def _is_table_separator_line(line: str) -> bool:
    cells = _parse_table_row(line)
    return len(cells) >= 2 and all(re.fullmatch(r":?-{3,}:?", c) for c in cells)


def _format_table_as_cards(header_line: str, body_lines: list[str]) -> str:
    """tmp/orca/src/main/telegram/telegram-format.ts:65-91"""
    headers = _parse_table_row(header_line)
    cards: list[str] = []
    for row_line in body_lines:
        cells = _parse_table_row(row_line)
        lines: list[str] = []
        for i, key in enumerate(headers):
            value = cells[i] if i < len(cells) else ""
            if not value:
                continue
            formatted = _format_inline_markdown(value)
            if i == 0:
                lines.append(f"• <b>{formatted}</b>")
            elif key:
                lines.append(f"  {escape_telegram_html(key)}: {formatted}")
            else:
                lines.append(f"  {formatted}")
        if lines:
            cards.append("\n".join(lines))
    return "\n\n".join(cards)


def markdown_to_telegram_html(markdown: str) -> str:
    """tmp/orca/src/main/telegram/telegram-format.ts:93-156"""
    lines = re.sub(r"\r\n?", "\n", markdown).split("\n")
    blocks: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        fence = re.fullmatch(r"```([a-zA-Z0-9_+-]*)(?:\s.*)?", line.strip())
        if fence:
            lang = fence.group(1) or ""
            code_lines: list[str] = []
            i += 1
            while i < len(lines) and not re.fullmatch(r"```+", lines[i].strip()):
                code_lines.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1
            body = escape_telegram_html("\n".join(code_lines))
            blocks.append(
                f'<pre><code class="language-{_escape_attr(lang)}">{body}</code></pre>'
                if lang
                else f"<pre><code>{body}</code></pre>"
            )
            continue
        if "|" in line and i + 1 < len(lines) and _is_table_separator_line(lines[i + 1]):
            body_lines: list[str] = []
            j = i + 2
            while j < len(lines) and "|" in lines[j] and lines[j].strip() != "":
                body_lines.append(lines[j])
                j += 1
            blocks.append(_format_table_as_cards(line, body_lines))
            i = j
            continue
        if re.match(r"^\s*>\s?", line):
            quote: list[str] = []
            while i < len(lines) and re.match(r"^\s*>\s?", lines[i]):
                quote.append(_format_inline_markdown(re.sub(r"^\s*>\s?", "", lines[i], count=1)))
                i += 1
            blocks.append(f"<blockquote>{chr(10).join(quote)}</blockquote>")
            continue
        heading = re.fullmatch(r"#{1,6}\s+(.+)", line)
        if heading:
            blocks.append(f"<b>{_format_inline_markdown(heading.group(1))}</b>")
            i += 1
            continue
        bullet = re.fullmatch(r"(\s*)[-*]\s+(.+)", line)
        if bullet:
            indent = " " * min(len(bullet.group(1)), 4)
            blocks.append(f"{indent}• {_format_inline_markdown(bullet.group(2))}")
            i += 1
            continue
        blocks.append(_format_inline_markdown(line))
        i += 1
    return "\n".join(blocks).strip()


# ------------------------------------------------------------------ chunking


@dataclass
class _OpenTag:
    name: str
    open_tag: str


def _scan_open_tags(html: str) -> list[_OpenTag]:
    """tmp/orca/src/main/telegram/telegram-format.ts:160-179"""
    stack: list[_OpenTag] = []
    for m in re.finditer(r"<(/?)([a-z]+)(?:\s[^>]*)?>", html, re.I):
        closing = m.group(1) == "/"
        name = m.group(2).lower()
        if not closing:
            stack.append(_OpenTag(name, m.group(0)))
        else:
            for k in range(len(stack) - 1, -1, -1):
                if stack[k].name == name:
                    del stack[k]
                    break
    return stack


def _closing_tags_for(stack: list[_OpenTag]) -> str:
    return "".join(f"</{t.name}>" for t in reversed(stack))


def _opening_tags_for(stack: list[_OpenTag]) -> str:
    return "".join(t.open_tag for t in stack)


def _prefix_within(text: str, max_u16: int) -> int:
    """The largest code point index whose prefix fits in `max_u16` UTF-16 units."""
    used = 0
    for idx, ch in enumerate(text):
        used += 2 if ord(ch) > 0xFFFF else 1
        if used > max_u16:
            return idx
    return len(text)


def _find_safe_split_index(text: str, max_len: int) -> int:
    """tmp/orca/src/main/telegram/telegram-format.ts:193-221 (indices in code points, the limit
    in UTF-16 units)."""
    if u16len(text) <= max_len:
        return len(text)
    limit = _prefix_within(text, max_len)
    min_split = int(limit * 0.4)
    cut = text.rfind("\n\n", 0, limit + 2)
    if cut < min_split:
        cut = text.rfind("\n", 0, limit + 1)
    if cut < min_split:
        cut = text.rfind(" ", 0, limit + 1)
    if cut < min_split:
        cut = limit
    cut = min(cut, limit)
    # Never split inside an HTML tag or entity.
    last_open_lt = text.rfind("<", 0, cut)
    last_close_gt = text.rfind(">", 0, cut)
    if last_open_lt > last_close_gt:
        cut = last_open_lt
    last_amp = text.rfind("&", 0, cut)
    last_semi = text.rfind(";", 0, cut)
    if last_amp > last_semi and cut - last_amp <= 10 and last_amp > 0:
        cut = last_amp
    return cut  # 0 means an opening tag longer than the limit


def strip_telegram_html(html: str) -> str:
    """tmp/orca/src/main/telegram/telegram-format.ts:272-278"""
    no_tags = re.sub(r"<[^>]+>", "", html)
    names = {"lt": "<", "gt": ">", "quot": '"', "amp": "&"}
    return re.sub(r"&(lt|gt|quot|amp);", lambda m: names[m.group(1)], no_tags)


def _chunk_plain_html_fallback(html: str, max_chars: int) -> list[str]:
    """tmp/orca/src/main/telegram/telegram-format.ts:223-232"""
    rest = escape_telegram_html(strip_telegram_html(html)).strip()
    chunks: list[str] = []
    while rest:
        end = _find_safe_split_index(rest, max_chars) or _prefix_within(rest, max_chars) or 1
        chunks.append(rest[:end])
        rest = rest[end:]
    return chunks


def chunk_telegram_html(html: str, max_chars: int = TELEGRAM_MAX_MESSAGE_CHARS) -> list[str]:
    """Split Telegram HTML into chunks of at most `max_chars` (UTF-16 units), closing open tags at
    the end of a chunk and reopening them at the start of the next.
    tmp/orca/src/main/telegram/telegram-format.ts:234-270"""
    trimmed = html.strip()
    if not trimmed:
        return []
    if u16len(trimmed) <= max_chars:
        return [trimmed]
    chunks: list[str] = []
    remaining = trimmed
    reserve = min(96, max_chars // 4)
    effective_max = max(1, max_chars - reserve)
    while remaining:
        if u16len(remaining) <= max_chars:
            chunks.append(remaining)
            break
        split_at = _find_safe_split_index(remaining, effective_max)
        head = remaining[:split_at]
        open_stack = _scan_open_tags(head)
        # Trailing spaces are content inside a code block.
        piece = head if any(t.name == "pre" for t in open_stack) else head.rstrip()
        closing = _closing_tags_for(open_stack)
        reopen = _opening_tags_for(open_stack)
        tail = re.sub(r"^\n+", "", remaining[split_at:])
        next_remaining = f"{reopen}{tail}" if tail else ""
        made_progress = len(next_remaining) < len(remaining) and len(piece) > len(reopen)
        if not made_progress or u16len(piece) + u16len(closing) > max_chars:
            chunks.extend(_chunk_plain_html_fallback(remaining, max_chars))
            break
        chunks.append(f"{piece}{closing}")
        remaining = next_remaining
    return [c for c in chunks if c]
