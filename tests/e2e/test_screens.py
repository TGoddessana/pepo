"""The 4 docs/05 screens: the one pepo app in a pane of a throwaway tmux server, on a real, seeded
daemon (tests/e2e/screens.py), checked by key text. Skipped without tmux. With PEPO_SHOTS=1 the captures are also written to
tests/e2e/shots/ (same files as `python -m tests.e2e.capture_screens`).
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from typing import Any

import pytest

from .harness import PepoE2E, wait_for
from .screens import SHOTS, TmuxRig, drive, seed, tmux_bin

pytestmark = pytest.mark.skipif(tmux_bin() is None, reason="tmux not installed")


@pytest.fixture(scope="module")
def screens(tmp_path_factory) -> Iterator[dict[str, Any]]:
    saved = {k: os.environ.pop(k) for k in ("TMUX", "TMUX_PANE") if k in os.environ}
    w = PepoE2E(tmp_path_factory.mktemp("screens"), FAKE_AGENT_SCENARIO="basic")
    rig = TmuxRig(w)
    try:
        w.start_daemon()
        info = seed(w)
        rig.start()
        out = SHOTS if os.environ.get("PEPO_SHOTS") == "1" else None
        shots = drive(rig, out)
        yield {"w": w, "rig": rig, "info": info, "shots": shots}
    finally:
        rig.close()
        w.close()
        os.environ.update(saved)


def test_main_work_screen(screens):
    s = screens["shots"]["main"]
    assert "BOTS" in s and "PROJECTS" in s and "release-room" in s
    assert "flaky-cart" in s and "fix-rounding" in s
    assert "needs permissi" in s  # the waiting agent row (truncated in the sidebar)
    assert "✓ fake · done" in s
    assert "find why the cart test is flaky" in s
    assert "Allow Bash(echo fake test run)? [y/n]" in s
    assert "NEEDS YOU" in s and "IN PROGRESS" in s
    assert "2 need you" in s


def test_bot_screen(screens):
    s = screens["shots"]["bot"]
    assert "(o_o) scout" in s and "needs you" in s and "Home Chat" in s
    assert "I will reproduce it, then hand the fix to a worker." in s
    assert "Tracking #1. I asked you about the hotfix branch in #2." in s
    assert "Message scout" in s
    assert "#2 Which branch should the" in s
    assert "#1 Fix checkout total rounding" in s


def test_item_pane_with_open_ask(screens):
    c = screens["shots"]["item"]
    assert "#2 Hotfix branch" in c
    assert "scout needs you · item 2 · question 1 of 1" in c
    assert "Which branch should the hotfix target?" in c
    assert "release/2.3  recommended" in c
    assert "needs the pricing code reverted first" in c
    assert "write my own answer" in c


def test_group_room(screens):
    c = screens["shots"]["group"]
    assert "# release-room" in c and "MEMBERS" in c
    assert "scout" in c and "nova" in c
    assert "PR 881 is up. @nova can you review it?" in c
    assert "handed off to nova" in c
    assert "Stop chain" in c


def test_home_panel_click_then_enter_opens_the_item(screens):
    """Runs after the 4 screens (the center shows the group room). A mouse click through tmux
    puts the panel's NEEDS YOU row under the cursor; Enter opens it."""
    w: PepoE2E = screens["w"]
    rig: TmuxRig = screens["rig"]
    uid = screens["info"]["ask_item"]["uid"]
    x, y = rig.find("#2 Which branch")
    rig.click(x + 2, y)
    time.sleep(0.3)
    rig.keys("Enter")
    wait_for(
        lambda: w.call("layout.get", {"key": "main"})["value"]["active_group"] == f"item:{uid}",
        timeout=5,
        what="the item opened from the Home panel",
    )
    rig.wait_text("Which branch should the hotfix target?")
