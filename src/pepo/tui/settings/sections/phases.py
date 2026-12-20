"""Sections for features still to come: dim rows with their stage (docs/08 section 1, "넣을 섹션").
Names and places are orca's (settings-navigation-capability-sections.ts, -workflow-sections.ts,
-interface-sections.ts). A lane that builds one replaces it by registering the same id.

The four P5 rows that stood here are real sections now (contracts v2.13, docs/11): mcp_servers.py,
accounts.py, session_history.py and stats.py.
"""

from __future__ import annotations

from pepo.tui.settings import SectionSpec, register_section

PHASES: tuple[SectionSpec, ...] = ()


def register() -> None:
    for spec in PHASES:
        register_section(spec)
