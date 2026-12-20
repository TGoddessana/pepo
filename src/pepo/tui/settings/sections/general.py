"""Settings > General (docs/08 section 4, Set Up). orca: GeneralPane.tsx, WorkspaceDirectorySetting.tsx,
GeneralWorkspaceSettingsSection.tsx:62-96, GeneralConfirmationsSection.tsx (+ general-confirmations-
search.ts), cli/install/CliSection.tsx:150-310 (all under tmp/orca/src/renderer/src/components/settings/).

- Workspace directory / Folder per project: used by the workspace service for NEW worktrees
  (pepo.settings.workspaces_root, nest_workspaces); PEPO_WORKSPACES wins.
- Confirmations: the ones pepo has (tui/confirm.py).
- pepo skill for agents: the pepo-cli skill.
- pepo in other terminals: a link in /usr/local/bin or ~/.local/bin (cli_link.py).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from rich.text import Text
from textual.app import ComposeResult

from pepo.contracts.paths import PepoPaths
from pepo.contracts.rpc import Settings
from pepo.tui.confirm import WIRED
from pepo.tui.i18n import t
from pepo.tui.settings import SearchEntry, SectionSpec, SettingsContext, cli_link, register_section
from pepo.tui.settings.fields import ActionRow, InfoLine, TextRow
from pepo.tui.settings.rows import Group, SectionBody, ToggleRow
from pepo.tui.settings.skill_panel import SkillPanel

log = logging.getLogger("pepo.tui.settings")

CONFIRM_ROWS = {
    "skip_close_running_confirm": "close_running",
    "skip_delete_worktree_confirm": "delete_workspace",
    "skip_delete_automation_confirm": "delete_automation",
    "skip_delete_chat_confirm": "delete_chat",
}


def default_workspaces() -> str:
    return str(PepoPaths.from_env().workspaces)


class ConfirmRow(ToggleRow):
    """On means pepo asks (orca shows the inverse of skip_*_confirm)."""

    def value_of(self, settings: Settings) -> str:
        return "off" if getattr(settings, self.key) else "on"

    def wire(self, value: str) -> Any:
        return value == "off"


class GeneralSection(SectionBody):
    def __init__(self, ctx: SettingsContext, **kw: Any) -> None:
        super().__init__(ctx, t("settings.general.title"), t("settings.general.description"), **kw)
        self.paths = PepoPaths.from_env()
        self.cli_dirs: list[Path] | None = None  # tests point these at a temp folder

    def compose_rows(self) -> ComposeResult:
        yield Group(t("settings.general.group.workspaces"))
        yield TextRow(
            "workspace_dir",
            t("settings.general.workspace_dir"),
            t("settings.general.workspace_dir.description"),
            ctx=self.ctx,
            placeholder=default_workspaces(),
            wide=True,
        )
        yield ToggleRow(
            "nest_workspaces",
            t("settings.general.nest"),
            t("settings.general.nest.description"),
            ctx=self.ctx,
        )
        wired = [k for k in CONFIRM_ROWS if k in WIRED]
        if wired:
            yield Group(t("settings.general.group.confirmations"))
            for key in wired:
                word = CONFIRM_ROWS[key]
                yield ConfirmRow(
                    key,
                    t(f"settings.general.confirm.{word}"),
                    t(f"settings.general.confirm.{word}.description"),
                    ctx=self.ctx,
                )
        yield Group(t("settings.general.group.cli"))
        yield SkillPanel(
            self.ctx,
            "pepo-cli",
            t("settings.general.skill"),
            t("settings.general.skill.description"),
        )
        yield ActionRow(
            t("settings.general.cli"),
            t("settings.general.cli.description"),
            [
                ("register", t("settings.general.cli.register")),
                ("remove", t("settings.general.cli.remove")),
                ("refresh", t("settings.general.cli.refresh")),
            ],
            ctx=self.ctx,
            on_press=self.press,
            id="g-cli",
        )
        yield InfoLine("", id="g-cli-detail")

    def on_mount(self) -> None:
        self.call_after_refresh(self.refresh_cli)

    async def press(self, name: str) -> None:
        if name == "register":
            cli_link.register(self.paths, self.cli_dirs)
        elif name == "remove":
            cli_link.remove(self.paths, self.cli_dirs)
        self.refresh_cli()

    def refresh_cli(self) -> None:
        row = self.query_one("#g-cli", ActionRow)
        st = cli_link.status(self.paths, self.cli_dirs)
        lines: list[str] = []
        if st.resolves:
            lines.append(t("settings.general.cli.resolves", path=st.resolves))
        else:
            lines.append(t("settings.general.cli.not_found"))
        if st.state == "installed":
            lines.append(t("settings.general.cli.linked", path=st.link))
            if not st.on_path:
                lines.append(t("settings.general.cli.not_on_path", folder=st.link.parent))
        elif st.state == "stale":
            lines.append(t("settings.general.cli.stale", path=st.link, target=st.target))
        elif st.state == "conflict":
            lines.append(t("settings.general.cli.conflict", path=st.link))
        row.state(Text(t(f"settings.general.cli.state.{st.state}"), style="dim"))
        row.button("register").display = st.state in ("missing", "stale")
        row.button("remove").display = st.state == "installed"
        self.query_one("#g-cli-detail", InfoLine).update("\n".join(lines))


def make(ctx: SettingsContext) -> GeneralSection:
    return GeneralSection(ctx)


def entries() -> tuple[SearchEntry, ...]:
    out = [
        SearchEntry(
            t("settings.general.workspace_dir"),
            t("settings.general.workspace_dir.description"),
            ("workspace", "directory", "folder", "worktree", "path", "location"),
        ),
        SearchEntry(
            t("settings.general.nest"),
            t("settings.general.nest.description"),
            ("nested", "subfolder", "directory", "nest workspaces"),
        ),
    ]
    for key, word in CONFIRM_ROWS.items():
        if key in WIRED:
            out.append(
                SearchEntry(
                    t(f"settings.general.confirm.{word}"),
                    t(f"settings.general.confirm.{word}.description"),
                    ("confirmations", "confirm", "dialog", "skip", "prompt", "ask before"),
                )
            )
    out += [
        SearchEntry(
            t("settings.general.skill"),
            t("settings.general.skill.description"),
            ("skill", "agents", "cli", "pepo-cli"),
        ),
        SearchEntry(
            t("settings.general.cli"),
            t("settings.general.cli.description"),
            ("command line", "path", "register", "shell", "symlink", "terminal"),
        ),
    ]
    return tuple(out)


def register() -> None:
    register_section(
        SectionSpec(
            "general",
            "setup",
            t("settings.general.title"),
            t("settings.general.description"),
            order=10,
            factory=make,
            search=entries(),
        )
    )
