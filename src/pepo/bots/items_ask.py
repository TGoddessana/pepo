"""A bot's Needs you ask: validation, the readable text kept with it, and the owner's answers.

Ported from stablyai/orca @ 19f0a42 (MIT, see THIRD_PARTY_NOTICES.md):
- limits and checks:  tmp/orca/src/shared/bots/bot-item-ask.ts:10-63
- readable text:      tmp/orca/src/shared/bots/bot-item-ask.ts:95-107 (botItemAskText)
- answer lines:       tmp/orca/src/shared/bots/bot-item-answer-lines.ts:56-99 (botItemAnswersText)

pepo stores an ask's questions as contracts.models.Question (text, header, options with
description/recommended, multi) instead of orca's {prompt, options[{label, detail}], recommended
index}. At most one option may be recommended, as orca's single index allows.
"""

from __future__ import annotations

import re
from typing import Any

from pepo.contracts.models import Question
from pepo.contracts.status import ASK_LIMITS, ITEM_LIMITS

from .items_errors import invalid

# orca: tmp/orca/src/shared/bots/bot-item-ask.ts:10-16
ASK_TEXT_LIMITS = {
    "questions": ASK_LIMITS["questions"],
    "options": ASK_LIMITS["options"],
    "prompt": 500,
    "label": 150,
    "detail": 500,
}


def normalize_ask(context: str | None, questions: list[Question]) -> dict[str, Any]:
    """The ask as stored on the question event, or ItemError invalid_argument (orca's words)."""
    lim = ASK_TEXT_LIMITS
    ctx = (context or "").strip()
    if len(ctx) > ITEM_LIMITS["text"]:
        raise invalid(f"context is {len(ctx)} characters; the limit is {ITEM_LIMITS['text']}.")
    if not questions:
        raise invalid("An ask needs at least one decision.")
    if len(questions) > lim["questions"]:
        raise invalid(f"An ask takes up to {lim['questions']} decisions.")
    out: list[dict[str, Any]] = []
    for q in questions:
        prompt = q.text.strip()
        if not prompt:
            raise invalid("A decision needs its question.")
        if len(prompt) > lim["prompt"]:
            raise invalid(f"A question is up to {lim['prompt']} characters.")
        if len(q.options) > lim["options"]:
            raise invalid(f"A decision takes up to {lim['options']} options.")
        opts: list[dict[str, Any]] = []
        for o in q.options:
            label = o.label.strip()
            if not label:
                raise invalid("An option needs its label.")
            if len(label) > lim["label"]:
                raise invalid(f"An option label is up to {lim['label']} characters.")
            detail = (o.description or "").strip()
            if len(detail) > lim["detail"]:
                raise invalid(f"An option detail is up to {lim['detail']} characters.")
            opts.append(
                {"label": label, "description": detail or None, "recommended": o.recommended}
            )
        if len({o["label"] for o in opts}) != len(opts):
            raise invalid("Each option of a decision needs its own label.")
        if sum(1 for o in opts if o["recommended"]) > 1:
            raise invalid("A decision recommends one option.")
        out.append({"text": prompt, "header": q.header, "options": opts, "multi": bool(q.multi)})
    if len({q["text"] for q in out}) != len(out):
        raise invalid("Each decision needs its own question.")
    return {"context": ctx or None, "questions": out}


def ask_text(ask: dict[str, Any]) -> str:
    """orca: tmp/orca/src/shared/bots/bot-item-ask.ts:95-107. The context, then each decision and
    its options, for readers without the ask (mail, `show`)."""
    qs = ask["questions"]
    blocks = []
    for i, q in enumerate(qs):
        head = f"{i + 1}. {q['text']}" if len(qs) > 1 else q["text"]
        lines = [head]
        for o in q["options"]:
            rec = " (recommended)" if o.get("recommended") else ""
            detail = f": {o['description']}" if o.get("description") else ""
            lines.append(f"   - {o['label']}{rec}{detail}")
        blocks.append("\n".join(lines))
    ctx = (ask.get("context") or "").strip()
    return "\n\n".join([b for b in [ctx, *blocks] if b])


def question_line(text: str) -> str:
    """A question's first line with words, plain (orca: bot-item-ask.ts:68 botItemQuestionLine,
    without the Markdown stripping)."""
    first = next((ln for ln in text.split("\n") if ln.strip()), "")
    first = re.sub(r"^(#{1,6}|>|[-*+]|\d+[.)])\s+", "", first.strip())
    return first.replace("`", "").strip()


def _words(value: str | list[str] | None) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return ", ".join(v.strip() for v in value if v and v.strip())  # botItemPicksText
    return " ".join(value.split())


def answers_text(ask: dict[str, Any] | None, answers: dict[str, str | list[str]]) -> str:
    """One comment for a set of answers, in the ask's order (orca: bot-item-answer-lines.ts:56-99).
    One question: just the words. Several: "Question → words" per answered line. Answers are keyed
    by question text; a key that names no question (or an ask-less item) is kept as-is."""
    if not ask or not ask.get("questions"):
        return "\n".join(_words(v) for v in answers.values() if _words(v))
    qs = ask["questions"]
    by_text = {q["text"]: q for q in qs}
    lines: list[str] = []
    for q in qs:
        words = _words(answers.get(q["text"]))
        if not words:
            continue
        lines.append(words if len(qs) == 1 else f"{question_line(q['text'])} → {words}")
    for key, value in answers.items():
        if key not in by_text and _words(value):
            lines.append(_words(value))
    return "\n".join(lines)


def check_answers(ask: dict[str, Any] | None, answers: dict[str, str | list[str]]) -> None:
    """Refuse a list answer for a pick-one question (the TUI never sends one)."""
    if not ask:
        return
    for q in ask.get("questions", []):
        v = answers.get(q["text"])
        if isinstance(v, list) and len([x for x in v if x.strip()]) > 1 and not q.get("multi"):
            raise invalid(f'"{question_line(q["text"])}" takes one answer.')
