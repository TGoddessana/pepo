"""What a newcomer sees on the first start without the GitHub CLI: the GitHub page of the
onboarding names the row in full and says its lead once (found while trying a clean install)."""

from __future__ import annotations

from textual.widgets import Static

from pepo.tui.onboarding import OnboardingScreen, checklist
from tests.tui.test_v29_lane3_onboarding import empty_client, next_page, onboarding
from tests.tui.v29_lane3 import equip, fresh_settings, make_app, page_title


def screen_lines(app) -> list[str]:
    width, height = app.size
    strips = app.screen._compositor.render_strips()
    return ["".join(seg.text for seg in strip).rstrip() for strip in strips][:height]


async def test_github_page_without_gh_reads_right(tmp_path, monkeypatch):
    async def not_installed() -> str:
        return "not_installed"

    monkeypatch.setattr(checklist, "gh_status", not_installed)
    client = empty_client(fresh_settings())
    equip(client, tmp_path)
    app = make_app(client)
    async with app.run_test(size=(120, 40)) as pilot:
        scr = await onboarding(app, pilot)
        assert isinstance(scr, OnboardingScreen)
        await next_page(pilot, scr, "Pick your default agent")
        await next_page(pilot, scr, "Make it feel like home")
        await next_page(pilot, scr, "Set up GitHub tasks")
        assert page_title(scr) == "Set up GitHub tasks"
        await pilot.pause()
        label, state = scr.query(".ob-row").last().children
        assert str(state.render()) == "CLI not installed"
        # the label keeps its room: it was squeezed to one cell ("GCLI not installed")
        assert label.region.width >= len("GitHub") and state.region.width == len(
            "CLI not installed"
        )
        assert state.region.x >= label.region.x + len("GitHub") + 1
        lines = screen_lines(app)
        row = next(ln for ln in lines if "CLI not installed" in ln)
        assert "GitHub" in row and row.rstrip().endswith("CLI not installed")
        # the lead is the page's subtitle: once, not twice
        assert sum("Install the GitHub CLI to:" in ln for ln in lines) == 1
        assert str(scr.query_one("#ob-sub", Static).render()) == "Install the GitHub CLI to:"
        assert any("brew install gh" in ln for ln in lines)
