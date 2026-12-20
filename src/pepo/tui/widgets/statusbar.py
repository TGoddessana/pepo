"""Title bar (top) and status bar (bottom).

Title: ` pepo  acme/web › fix/rounding            ● 2 need you   12:41` (docs/05 main screen).
Status: 5-6 key hints for the current focus on the left, daemon state and counts on the right.
"""

from __future__ import annotations

import time

from rich.text import Text
from textual.widget import Widget

from pepo.tui.i18n import t
from pepo.tui.theme import TOKENS

from .rows import two_sided


class TitleBar(Widget):
    DEFAULT_CSS = """
    TitleBar { height: 1; background: $pane-bar; padding: 0 1; }
    """

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.crumbs: list[str] = []
        self.needs = 0
        self.now_ms = 0

    def set(self, crumbs: list[str], needs: int, now_ms: int) -> None:
        if (crumbs, needs, now_ms // 60_000) == (self.crumbs, self.needs, self.now_ms // 60_000):
            return
        self.crumbs, self.needs, self.now_ms = list(crumbs), needs, now_ms
        self.refresh()

    def render(self) -> Text:
        left = Text()
        left.append(t("app.title"), "bold")
        if self.crumbs:
            left.append("  ")
            left.append(" › ".join(self.crumbs), TOKENS["section-label"])
        right = Text()
        if self.needs:
            right.append(f"● {t('statusbar.needs_you', count=self.needs)}", TOKENS["status-needs"])
            right.append("   ")
        clock = time.strftime("%H:%M", time.localtime(self.now_ms / 1000)) if self.now_ms else ""
        right.append(clock, TOKENS["section-label"])
        return two_sided(left, right, self.content_region.width or self.size.width)


class StatusBar(Widget):
    DEFAULT_CSS = """
    StatusBar { height: 1; background: $pane-bar; padding: 0 1; }
    """

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.hints: list[tuple[str, str]] = []
        self.daemon = "connecting"
        self.needs = 0
        self.working = 0
        self.extra = ""

    def set(
        self,
        *,
        hints: list[tuple[str, str]] | None = None,
        daemon: str | None = None,
        needs: int | None = None,
        working: int | None = None,
        extra: str | None = None,
    ) -> None:
        before = (self.hints, self.daemon, self.needs, self.working, self.extra)
        if hints is not None:
            self.hints = hints
        if daemon is not None:
            self.daemon = daemon
        if needs is not None:
            self.needs = needs
        if working is not None:
            self.working = working
        if extra is not None:
            self.extra = extra
        if before != (self.hints, self.daemon, self.needs, self.working, self.extra):
            self.refresh()

    def render(self) -> Text:
        left = Text()
        for key, word in self.hints[:6]:
            left.append(f" {key} ", f"bold on {TOKENS['badge-key']}")
            left.append(f" {word}   ", TOKENS["section-label"])
        right = Text()
        if self.extra:
            right.append(self.extra + "  ", TOKENS["section-label"])
        if self.needs:
            right.append(
                f"! {t('statusbar.needs_you', count=self.needs)}  ", TOKENS["status-needs"]
            )
        if self.working:
            right.append(
                f"● {t('statusbar.working', count=self.working)}  ", TOKENS["status-working"]
            )
        if self.daemon == "connected":
            right.append(f"○ {t('statusbar.daemon_connected')}", TOKENS["status-idle"])
        elif self.daemon == "offline":
            right.append(f"✗ {t('statusbar.daemon_offline')}", TOKENS["status-failed"])
        else:
            right.append(f"~ {t('statusbar.daemon_connecting')}", TOKENS["status-waiting"])
        return two_sided(left, right, self.content_region.width or self.size.width)
