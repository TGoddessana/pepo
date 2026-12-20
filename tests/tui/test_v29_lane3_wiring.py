"""v2.9 lane 3: the pieces that wire the pages into the app: the focus report the daemon's
"Suppress while focused" reads, the Help line, every string the lane uses is in the table, and the
sidebar draws the checklist row at the bottom."""

from __future__ import annotations

import re
from pathlib import Path

from textual import events

from pepo.tui.i18n import _table
from pepo.tui.onboarding.checklist import STEPS
from pepo.tui.screens.help import help_text
from tests.tui.v29_lane3 import loaded, make_app, new_client, settle

SRC = Path(__file__).resolve().parents[2] / "src" / "pepo" / "tui"
LANE_FILES = [
    SRC / "shell.py",
    SRC / "onboarding" / "__init__.py",
    SRC / "onboarding" / "pages.py",
    SRC / "onboarding" / "checklist.py",
    SRC / "onboarding" / "getting_started.py",
    SRC / "onboarding" / "sidebar.py",
    SRC / "plugins" / "onboarding.py",
    SRC / "settings" / "skill_panel.py",
    SRC / "settings" / "sections" / "appearance.py",
    SRC / "settings" / "sections" / "notifications.py",
    SRC / "settings" / "sections" / "setup_guide.py",
]


def test_every_literal_string_key_exists():
    table = _table("en")
    missing = []
    for f in LANE_FILES:
        for key in re.findall(r"""\bt\(\s*["']([a-z0-9_.-]+)["']""", f.read_text()):
            if key not in table:
                missing.append((f.name, key))
    assert not missing, missing


def test_every_built_key_exists():
    table = _table("en")
    keys = []
    for v in ("system", "dark", "light"):
        keys.append(f"appearance.theme.{v}")
    for v in ("auto", "unicode", "ascii"):
        keys.append(f"appearance.glyphs.{v}")
    for r in ("setting", "env", "default", "no_answer"):
        keys.append(f"appearance.glyphs.why.{r}")
    for w in ("enabled", "complete", "input", "bell", "suppress", "sound"):
        keys += [f"notifications.{w}.title", f"notifications.{w}.description"]
    for a in ("claude", "codex"):
        keys.append(f"skill.agent.{a}")
    for s in ("installed", "missing", "outdated", "other"):
        keys.append(f"skill.state.{s}")
    for step in STEPS:
        keys += [f"check.{step.id}.name", f"check.{step.id}.description", f"check.part.{step.part}"]
    for page in ("surface", "agent", "theme", "integrations", "notifications"):
        keys += [f"onb.{page}.title", f"onb.{page}.subtitle"]
    for k in ("issue", "browse", "status", "pr"):
        keys.append(f"onb.gh.can.{k}")
    assert [k for k in keys if k not in table] == []


def test_the_help_screen_lists_the_onboarding_palette_entry():
    assert "Onboarding" in str(help_text())


async def test_the_app_tells_the_layout_when_the_terminal_gains_or_loses_focus():
    client = new_client()
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        await loaded(app)
        await pilot.pause(0.2)
        # never reported: written False at connect, so nothing is suppressed
        assert app.state.layout_value.visible.get("focused") is False
        app.post_message(events.AppFocus())
        await settle(pilot, lambda: app.state.layout_value.visible.get("focused") is True)
        app.post_message(events.AppBlur())
        await settle(pilot, lambda: app.state.layout_value.visible.get("focused") is False)
        sets = [p for m, p in client.calls if m == "layout.set"]
        assert sets and sets[-1]["value"]["visible"]["focused"] is False
