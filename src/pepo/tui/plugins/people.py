"""Lane N's TUI plugin (v2.3): the access view (Needs you rows of kind "access" open it) and the
SUGGESTIONS section of the Home panel. The New bot screen's template picker lives in
screens/new_bot.py."""

from __future__ import annotations

from pepo.tui import ext


def register() -> None:
    from pepo.tui.widgets.access import AccessView
    from pepo.tui.widgets.suggestions import SuggestionsSection

    ext.register_view("access", lambda ctx: AccessView(ctx))
    ext.register_home_section(SuggestionsSection)
