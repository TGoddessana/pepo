"""Markdown to Telegram HTML and the 4,096 chunker.
Cases translated from tmp/orca/src/main/telegram/telegram-format.test.ts."""

from __future__ import annotations

import re

from pepo.connectors.telegram.format import (
    TELEGRAM_MAX_MESSAGE_CHARS,
    chunk_telegram_html,
    escape_telegram_html,
    markdown_to_telegram_html,
    strip_telegram_html,
    u16len,
)


def test_escapes_formats_inline_rejects_unsafe_links_and_makes_table_cards():
    assert escape_telegram_html('<script>&"test"</script>') == (
        '&lt;script&gt;&amp;"test"&lt;/script&gt;'
    )
    md = "\n".join(
        [
            "## Deploy Status",
            "",
            "Check **staging** with `pnpm test` and [docs](https://example.com/a?x=1&y=2).",
            "Skip [bad](javascript:alert(1)).",
            "",
            "| Service | State | Latency |",
            "| --- | --- | --- |",
            "| API | Healthy | 42ms |",
            "| Worker | Degraded | 310ms |",
            "",
            "> Queued jobs are draining.",
            "",
            "```ts",
            "const ok = a < b && c > d",
            "```",
        ]
    )
    html = markdown_to_telegram_html(md)
    assert "<b>Deploy Status</b>" in html
    assert "<b>staging</b>" in html
    assert "<code>pnpm test</code>" in html
    assert '<a href="https://example.com/a?x=1&amp;y=2">docs</a>' in html
    assert 'href="javascript:' not in html
    assert "Skip bad (javascript:alert(1))." in html
    assert "• <b>API</b>\n  State: Healthy\n  Latency: 42ms" in html
    assert "• <b>Worker</b>\n  State: Degraded\n  Latency: 310ms" in html
    assert "<blockquote>Queued jobs are draining.</blockquote>" in html
    assert (
        '<pre><code class="language-ts">const ok = a &lt; b &amp;&amp; c &gt; d</code></pre>'
        in html
    )
    assert "const ok = a < b && c > d" in strip_telegram_html(html)


def test_bullets_italics_and_strike():
    html = markdown_to_telegram_html("- one *two* _three_ ~~four~~\n  * nested")
    assert html == "• one <i>two</i> <i>three</i> <s>four</s>\n  • nested"


def test_splits_long_html_and_balances_pre_code_across_chunks():
    code_lines = "\n".join(f'line_{i} = "value_{i}_abcdef"' for i in range(120))
    html = markdown_to_telegram_html(f"Intro\n\n```ts\n{code_lines}\n```\n\nDone.")
    chunks = chunk_telegram_html(html, 900)
    assert len(chunks) > 2
    for chunk in chunks:
        assert len(chunk) <= 900
        assert chunk.count("<pre>") == chunk.count("</pre>")
        assert len(re.findall(r"<code\b[^>]*>", chunk)) == chunk.count("</code>")
    assert all(len(c) <= TELEGRAM_MAX_MESSAGE_CHARS for c in chunk_telegram_html(html))


def test_keeps_escaped_pipes_non_closing_fences_and_code_in_link_targets_literal():
    table = markdown_to_telegram_html("| Pattern | State |\n| --- | --- |\n| `a\\|b` | OK |")
    assert table == "• <b><code>a|b</code></b>\n  State: OK"
    fenced = markdown_to_telegram_html("```\none\n```not-a-close\ntwo\n```\n**after**")
    assert fenced == "<pre><code>one\n```not-a-close\ntwo</code></pre>\n<b>after</b>"
    assert "href=" not in markdown_to_telegram_html("[x](https://example.com/`a`)")


def test_counts_utf16_units_and_never_cuts_an_opening_tag():
    text = "x" + "\U0001f600" * 2050  # 4101 UTF-16 units, 2051 code points
    emoji = chunk_telegram_html(text)
    assert len(emoji) > 1
    assert all(u16len(c) <= TELEGRAM_MAX_MESSAGE_CHARS for c in emoji)
    assert "".join(emoji) == text

    code_line = "c" * 1000 + "  "
    code = chunk_telegram_html("<pre><code>" + "\n".join([code_line] * 6) + "</code></pre>")
    assert len(code) > 1
    assert code[0].endswith("  </code></pre>")

    tag_first = chunk_telegram_html(f'<a href="https://example.com/{"a" * 4100}">x</a>')
    assert not any("<" in c or "href" in c for c in tag_first)
    plain = chunk_telegram_html("\U0001f600" * 2500 + f'<a href="https://e.com/{"a" * 4100}">x</a>')
    assert all(u16len(c) <= TELEGRAM_MAX_MESSAGE_CHARS for c in plain)


def test_terminates_on_a_long_link_and_keeps_every_chunk_in_bounds():
    long_url = "https://example.com/" + "a" * 3960
    html = markdown_to_telegram_html(f"[ {'y' * 600}]({long_url})")
    chunks = chunk_telegram_html(html, TELEGRAM_MAX_MESSAGE_CHARS)
    assert chunks
    assert all(len(c) <= TELEGRAM_MAX_MESSAGE_CHARS for c in chunks)
    tiny = chunk_telegram_html("<b>" + "z" * 500 + "</b>", 80)
    assert len(tiny) > 1
    assert all(len(c) <= 80 for c in tiny)


def test_short_and_empty_input():
    assert chunk_telegram_html("  hi  ") == ["hi"]
    assert chunk_telegram_html("   ") == []
    assert markdown_to_telegram_html("a & b < c") == "a &amp; b &lt; c"
