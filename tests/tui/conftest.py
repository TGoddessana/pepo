"""TUI fixtures: nothing a test spawns may reach the user's tmux server."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_user_tmux(monkeypatch):
    # nothing we spawn may reach the user's tmux server through $TMUX
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)


@pytest.fixture(autouse=True)
def _cards_answer_at_once(monkeypatch):
    """Tests press keys faster than a person: the cards' guard time has its own test."""
    from pepo.tui.widgets import chat_cards

    monkeypatch.setattr(chat_cards, "GUARD_S", 0.0)
