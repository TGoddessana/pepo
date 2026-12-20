"""The menu pill for the Orchestration section ("Update available" / "Review skill", orca
SettingsSidebar.tsx:72-81) without editing that section's module: this one registers after it
(sections load in name order) and adds `badge` to its spec when the spec has none. A section
module that sets its own badge keeps it."""

from __future__ import annotations

import dataclasses

from pepo.tui.settings import REGISTRY, SettingsContext
from pepo.tui.settings.skill_panel import skill_badge

# section id -> the skill whose state its pill shows
SKILL_SECTIONS = {"orchestration": "pepo-orchestration"}


def register() -> None:
    for section, skill in SKILL_SECTIONS.items():
        spec = REGISTRY.sections.get(section)
        if spec is None or spec.badge is not None:
            continue

        def badge(ctx: SettingsContext, skill: str = skill) -> str | None:
            return skill_badge(ctx, skill)

        REGISTRY.sections[section] = dataclasses.replace(spec, badge=badge)
