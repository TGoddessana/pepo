"""Every test runs with PEPO_HOME and friends in a temp dir: never touch the real ~/.pepo."""

import os

import pytest


@pytest.fixture(autouse=True)
def _isolated_pepo_env(tmp_path, monkeypatch):
    monkeypatch.setenv("PEPO_NO_CLIPBOARD", "1")  # never the real clipboard (tui/clipboard.py)
    # never the real login shell and its profile (daemon/shell_path.py)
    monkeypatch.setenv("PEPO_NO_SHELL_PATH", "1")
    monkeypatch.setenv("PEPO_NO_UPDATE_CHECK", "1")  # never GitHub (pepo/updates.py)
    monkeypatch.setenv("PEPO_HOME", str(tmp_path / "pepo-home"))
    monkeypatch.setenv("PEPO_WORKSPACES", str(tmp_path / "workspaces"))
    monkeypatch.setenv("PEPO_SKILLS_HOME", str(tmp_path / "skills"))
    monkeypatch.setenv("PEPO_AGENT_HOME", str(tmp_path / "agent-home"))
    monkeypatch.setenv("PEPO_TRASH", str(tmp_path / "trash"))  # Explorer deletes, never ~/.Trash
    # a fake worker in a creature-named workspace must not start the real generation agent to
    # name its branch (workspace/autorename.py); the tests of that feature unset this
    monkeypatch.setenv("PEPO_NO_AUTO_RENAME", "1")
    monkeypatch.delenv("PEPO_SOCKET", raising=False)
    monkeypatch.delenv("PEPO_CALLER", raising=False)
    monkeypatch.delenv("PEPO_CALLER_TOKEN", raising=False)
    # Claude folder pre-trust follows these to the real Claude config; tests use PEPO_AGENT_HOME
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_CUSTOM_OAUTH_URL", raising=False)
    # P3 connectors (contracts v2.3): never the real keychain, never a real service. Every API
    # root points at a closed local port and `gh` at a missing binary until a test starts a fake.
    monkeypatch.setenv("PEPO_TOKEN_STORE", "file")
    for var in (
        "PEPO_SLACK_API_URL",
        "PEPO_TELEGRAM_API_URL",
        "PEPO_DISCORD_API_URL",
        "PEPO_LINEAR_API_URL",
    ):
        monkeypatch.setenv(var, "http://127.0.0.1:9")
    monkeypatch.setenv("PEPO_GH_BIN", str(tmp_path / "no-gh-in-tests"))
    monkeypatch.delenv("PEPO_AUTOMATION_TICK_MS", raising=False)
    monkeypatch.delenv("PEPO_CONNECTOR_POLL_S", raising=False)
    # In-process PTYs unless a test (tests/pty/test_host.py) or the caller asks for the pty host:
    # `PEPO_PTY_HOST=1 pytest tests/pty` runs the PTY suite through a real host. e2e daemons
    # always use the host (tests/e2e/harness.py strips this).
    monkeypatch.setenv("PEPO_PTY_HOST", os.environ.get("PEPO_PTY_HOST", "0"))
    yield
