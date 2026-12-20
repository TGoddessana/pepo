""" "Your AI teammate": what a bot is, shown when there are no bots (v2.6 shared skeleton).

Used by the Bots home (lane P, empty state) and the top of the New bot screen (lane R) when the
user has no bot yet. Title from orca (tmp/orca/src/renderer/src/i18n/locales/en.json
featureTips.botsTeammate.title, bots.section.emptyCardTitle); the two lines are the canvas's
(Hire board).
"""

from __future__ import annotations

from typing import Any

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Static

from pepo.tui.i18n import t

from .bot_face import BotFace


class BotIntro(Horizontal):
    DEFAULT_CSS = """
    BotIntro { height: auto; }
    BotIntro > BotFace { margin: 0 3 0 0; }
    BotIntro > Vertical { height: auto; width: 1fr; }
    BotIntro .intro-title { text-style: bold; height: 1; margin-bottom: 1; }
    BotIntro .intro-line { color: $text-muted; height: auto; }
    """

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)

    def compose(self) -> ComposeResult:
        yield BotFace("", "intro", size="l")
        with Vertical():
            yield Static(t("bots_ui.intro.title"), classes="intro-title")
            yield Static(t("bots_ui.intro.line1"), classes="intro-line")
            yield Static(t("bots_ui.intro.line2"), classes="intro-line")
