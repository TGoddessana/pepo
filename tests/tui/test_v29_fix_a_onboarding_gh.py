"""Fix A6: onboarding's Sign in runs the same gh the status check asks (PEPO_GH_BIN)."""

from __future__ import annotations

from types import SimpleNamespace

from pepo.tui import shell
from pepo.tui.onboarding.pages import IntegrationsPage


async def test_sign_in_uses_pepo_gh_bin(monkeypatch):
    ran: list[list[str]] = []

    async def run_interactive(app, argv):
        ran.append(argv)
        return 0

    monkeypatch.setattr(shell, "run_interactive", run_interactive)
    stand_in = SimpleNamespace(app=object())
    monkeypatch.setenv("PEPO_GH_BIN", "/opt/fake/gh")
    await IntegrationsPage.sign_in(stand_in)  # type: ignore[arg-type]
    monkeypatch.delenv("PEPO_GH_BIN")
    await IntegrationsPage.sign_in(stand_in)  # type: ignore[arg-type]
    assert ran == [["/opt/fake/gh", "auth", "login"], ["gh", "auth", "login"]]
