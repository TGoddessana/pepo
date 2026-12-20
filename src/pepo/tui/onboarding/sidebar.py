"""The checklist's row at the bottom of the sidebar (docs/08 section 8): "Onboarding checklist
3/7" and a "Hide" row under it. It uses the ext sidebar section seam (tui/ext.py) with
`bottom = True`, which the sidebar draws after PROJECTS instead of with the bots.
orca: SettingsSetupGuideNavRow.tsx (the row), SetupGuideModal.tsx (what it opens).
"""

from __future__ import annotations

import logging
from typing import Any

from rich.text import Text

from pepo.tui.i18n import t
from pepo.tui.theme import TOKENS
from pepo.tui.widgets.sidebar import RowSpec, space

log = logging.getLogger("pepo.tui.onboarding")


class ChecklistSection:
    key = "setup-guide"
    order = 900
    kinds = {"setup-guide", "setup-hide"}
    bottom = True  # after PROJECTS (widgets/sidebar.py build)

    def __init__(self) -> None:
        self.app: Any = None

    def _shell(self) -> Any:
        if self.app is None:
            try:
                from textual._context import active_app

                self.app = active_app.get()
            except Exception:
                return None
        return getattr(self.app, "shell", None)

    async def load(self, client: Any) -> None:
        self._shell()

    def apply_event(self, topic: str, data: dict[str, Any]) -> bool:
        return False  # the shell redraws the sidebar when the answer changes

    def rows(self, now_ms: int) -> list[RowSpec]:
        shell = self._shell()
        if shell is None or shell.settings is None or not shell.checklist.shows_in_sidebar():
            return []
        done, total = shell.checklist.count()
        dim = TOKENS["section-label"]
        return [
            space("checklist"),
            RowSpec(
                "setup:guide",
                "setup-guide",
                lines=[
                    (
                        Text(t("check.title")),
                        Text(t("check.progress", done=done, total=total), TOKENS["status-needs"]),
                    )
                ],
            ),
            RowSpec(
                "setup:hide",
                "setup-hide",
                indent=2,
                lines=[(Text(t("check.hide_short"), dim), Text(""))],
            ),
        ]

    def on_select(self, kind: str, ref: str) -> None:
        shell = self._shell()
        if shell is None:
            return None
        if kind == "setup-guide":
            shell.open_getting_started()
        else:
            self.app.run_worker(shell.hide_checklist(), group="checklist-hide")
        return None
