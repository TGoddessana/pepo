from __future__ import annotations

import pytest

from pepo.connectors.github import GitHubConnector
from pepo.connectors.github.polling import PollingConnector
from tests.fakes.github import FakeGitHub

from .fake_ctx import FakeContext, make_config

REPO = "acme/web"


@pytest.fixture(autouse=True)
def _no_first_poll_slack(monkeypatch):
    """Fakes stamp items with real time; tests want "made before the first pass" to mean old."""
    monkeypatch.setattr(PollingConnector, "FIRST_POLL_SLACK_MS", 0)


@pytest.fixture
async def gh(monkeypatch):
    async with FakeGitHub(login="owner") as fake:
        for k, v in fake.env().items():
            monkeypatch.setenv(k, v)
        fake.add_repo(REPO)
        yield fake


@pytest.fixture
def ctx():
    return FakeContext(config=make_config("github", {"repos": [REPO]}))


@pytest.fixture
def conn(ctx):
    c = GitHubConnector(ctx)
    c.POST_SPACING_S = 0
    return c
