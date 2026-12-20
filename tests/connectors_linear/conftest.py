from __future__ import annotations

import pytest

from pepo.connectors.github.polling import PollingConnector


@pytest.fixture(autouse=True)
def _no_first_poll_slack(monkeypatch):
    """Fakes stamp items with real time; tests want "made before the first pass" to mean old."""
    monkeypatch.setattr(PollingConnector, "FIRST_POLL_SLACK_MS", 0)
