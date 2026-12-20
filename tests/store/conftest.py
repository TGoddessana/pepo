import pytest


@pytest.fixture(autouse=True)
def _no_desktop_notifications(monkeypatch):
    # Never pop real desktop notifications from tests.
    monkeypatch.setenv("PEPO_NO_NOTIFY", "1")
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
