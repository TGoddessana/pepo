"""Built-in bot templates (v2.3, lane N): orca's 24, kept as data in catalog.json.

A template is a starting point for a new bot: its name, what it is for, the SOUL.md seed (what it
watches, does and reports, and that it starts read-only) and the automations it would like once
its owner agrees. It is copied once into the new bot; later catalog changes never touch existing
bots (orca: tmp/orca/src/shared/bots/bot-templates.ts:1-3).

Ported from orca (MIT, see THIRD_PARTY_NOTICES.md):
- the catalog: tmp/orca/src/shared/bots/bot-template-catalog/*.ts (texts as they are; "Orca" in two
  of them reads "pepo"), order of tmp/orca/src/shared/bots/bot-templates.ts:99-106;
- the SOUL.md seed: tmp/orca/src/shared/bots/bot-proposal.ts:82-97 (templateProposal) and
  :160-204 (proposalIdentity, proposalSoul);
- a free name: tmp/orca/src/shared/bots/bot-template-text.ts:160-168 (botTemplateBotName).

pepo differences: no mascots, no skill files written into the bot's home and no automations made
at create time. The schedules and event triggers are listed in SOUL.md as automations to set up
once the owner agrees (orca's proposalSoul line), so the bot can offer them in its first chat.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from functools import cache
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

# orca: tmp/orca/src/shared/bots/bot-templates.ts:18-25
CATEGORIES = ("coding", "releases", "support", "planning", "ops", "personal")
TEMPLATE_COUNT = 24

# orca: tmp/orca/src/shared/bots/bot-templates.ts:91-97 (product names, never translated)
CONNECTOR_NAMES = {
    "github": "GitHub",
    "slack": "Slack",
    "linear": "Linear",
    "google": "Google",
    "composio": "Apps",
}


class _M(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class TemplateSchedule(_M):
    """A schedule the bot would like (orca made these turned off). `cron` is a 5-field cron line."""

    id: str
    when: str  # "Mondays at 9 AM"
    what: str  # "New advisories and major versions"
    cron: str
    prompt: str


class TemplateEvent(_M):
    """An event automation the bot offers in its first chat (it needs a repo or channel only the
    owner knows). `source` / `event` are orca's names."""

    id: str
    name: str
    source: str
    event: str
    prompt: str


class Template(_M):
    id: str
    category: str
    name: str
    description: str  # orca `line`: one line, what a bot made from it does
    first_chat: str
    watches: str
    does: str
    reports: str
    connectors: list[str] = Field(default_factory=list)
    schedules: list[TemplateSchedule] = Field(default_factory=list)
    events: list[TemplateEvent] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    needs_setup: str | None = None
    example: list[str] = Field(default_factory=list)


@cache
def catalog() -> tuple[Template, ...]:
    raw = json.loads((Path(__file__).parent / "catalog.json").read_text(encoding="utf-8"))
    return tuple(Template.model_validate(t) for t in raw["templates"])


def list_templates() -> list[Template]:
    return list(catalog())


def get_template(template_id: str | None) -> Template | None:
    return next((t for t in catalog() if t.id == template_id), None)


def free_name(name: str, taken: Iterable[str]) -> str:
    """`name`, or `name 2`, `name 3` ... when another bot holds it, in any case.
    # orca: tmp/orca/src/shared/bots/bot-template-text.ts:160-168 (freeBotName)"""
    used = {n.lower() for n in taken}
    if name.lower() not in used:
        return name
    n = 2
    while f"{name} {n}".lower() in used:
        n += 1
    return f"{name} {n}"


# ------------------------------------------------------------------ SOUL.md seed

# orca: tmp/orca/src/shared/bots/bot-proposal.ts:160-166
_PROPER_NAMES = {*CONNECTOR_NAMES.values(), "pepo"}


def _one_line(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _mid_sentence(text: str) -> str:
    first = text.split(" ", 1)[0]
    return text if first in _PROPER_NAMES else text[:1].lower() + text[1:]


def _sentence(text: str) -> str:
    return text if re.search(r"[.!?]$", text) else f"{text}."


def identity(t: Template) -> str:
    """What a template's bot watches, does and reports, as plain sentences.
    # orca: tmp/orca/src/shared/bots/bot-proposal.ts:168-182 (proposalIdentity)"""
    parts = [
        f"Watches {_mid_sentence(_one_line(t.watches))}" if t.watches else None,
        _one_line(t.does) if t.does else None,
        f"Reports {_mid_sentence(_one_line(t.reports))}" if t.reports else None,
    ]
    return " ".join(_sentence(p) for p in parts if p)


def automation_lines(t: Template) -> list[str]:
    """The template's schedules and event triggers, one line each, as SOUL.md lists them."""
    out = [f"{t.name}: {s.what} ({s.when}, cron `{s.cron}`)" for s in t.schedules]
    out += [_one_line(e.name) for e in t.events]
    return out


# orca: tmp/orca/src/shared/bots/bot-proposal.ts:184-185
READ_ONLY_START = (
    "- Change anything (comments, labels, pull requests, posts anywhere but here) until my owner "
    "says I can. I start by reading and reporting only."
)


def template_soul(name: str, t: Template, purpose: str | None = None) -> str:
    """SOUL.md for a bot made from a template: the purpose first, then how it works; it starts
    read-only. # orca: tmp/orca/src/shared/bots/bot-proposal.ts:187-204 (proposalSoul), with
    the template as the proposal (templateProposal, :82-97). `purpose` (v2.7): the owner's own
    words for what it is for, in place of the template's description."""
    autos = automation_lines(t)
    how = [
        f"- Watches: {_one_line(t.watches)}" if t.watches else None,
        f"- Does: {_one_line(t.does)}" if t.does else None,
        f"- Reports: {_one_line(t.reports)}" if t.reports else None,
        ("- Automations to set up once my owner agrees: " + "; ".join(autos) if autos else None),
        f"- First chat: {_one_line(t.first_chat)}" if t.first_chat else None,
        f"- Not set up by pepo yet: {_one_line(t.needs_setup)}" if t.needs_setup else None,
        f"- Started from the {t.name} template.",
    ]
    lines = [h for h in how if h]
    blocks = [f"# {name}", (purpose or "").strip() or _one_line(t.description)]
    blocks.append("## How I work\n\n" + "\n".join(lines))
    blocks.append(f"## Never\n\n{READ_ONLY_START}")
    return "\n\n".join(blocks) + "\n"
