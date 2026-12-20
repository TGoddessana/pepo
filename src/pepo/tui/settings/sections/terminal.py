"""Settings > Terminal (docs/08 section 4, Workflows). orca: TerminalPane.tsx:116-270 (shell),
TerminalAdvancedSection.tsx:107-130 ("Scrollback rows"), TerminalInteractionSection.tsx:178 ("Scroll
to bottom on input"), session-management/ManageSessionsSection.tsx ("Manage sessions"), all under
tmp/orca/src/renderer/src/components/settings/terminal/.

Every row works for the terminals pepo starts after the change:
- shell and arguments: terminal.create without argv (pty/rpc.py default_shell_argv);
- scrollback rows: the daemon's history of a new terminal (pty/service.py history_lines);
- scroll to bottom on input: the TUI's terminal widget (widgets/terminal.py).
orca's "Word separators" is for double-click word selection, which pepo's terminal widget does not
have, so it has no row here.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical

from pepo.contracts.rpc import Settings
from pepo.tui.i18n import t
from pepo.tui.settings import SearchEntry, SectionSpec, SettingsContext, register_section
from pepo.tui.settings.fields import ActionRow, ArgsRow, InfoLine, TextRow
from pepo.tui.settings.rows import ChoiceRow, Group, SectionBody, ToggleRow
from pepo.tui.theme import TOKENS

log = logging.getLogger("pepo.tui.settings")

SCROLLBACK = (5_000, 10_000, 25_000, 50_000)  # orca TerminalAdvancedSection.tsx; default 5,000
RESTART_ARMED_S = 4.0


def stop_pty_host() -> bool:
    """End the pty host and every terminal in it (pepo daemon stop --all's last step)."""
    from pepo.daemon.launcher import stop_host

    return stop_host()


class Hooks:
    """What a test can replace."""

    stop_pty_host: Callable[[], bool] = staticmethod(stop_pty_host)


class ShellRow(TextRow):
    """ "System shell (/bin/zsh)" when empty, else the shell typed; one that is not there is
    refused, as orca does ("Shell not found: ...", TerminalPane.tsx:105)."""

    def wire(self, text: str) -> tuple[dict[str, Any], list[str]]:
        text = text.strip()
        if text and shutil.which(text) is None:
            raise ValueError(t("settings.terminal.shell.not_found", value=text))
        return super().wire(text)


class ScrollbackRow(ChoiceRow):
    def value_of(self, settings: Settings) -> str:
        return str(settings.terminal_scrollback_rows or SCROLLBACK[0])

    def wire(self, value: str) -> Any:
        return int(value)


class TerminalSection(SectionBody):
    def __init__(self, ctx: SettingsContext, **kw: Any) -> None:
        super().__init__(
            ctx, t("settings.terminal.title"), t("settings.terminal.description"), **kw
        )
        self._armed: float | None = None
        self.terminals: list[dict[str, Any]] = []

    def compose_rows(self) -> ComposeResult:
        import os

        system = os.environ.get("SHELL", "/bin/sh")
        yield Group(t("settings.terminal.group.shell"))
        yield ShellRow(
            "terminal_default_shell",
            t("settings.terminal.shell"),
            t("settings.terminal.shell.description"),
            ctx=self.ctx,
            placeholder=t("settings.terminal.shell.system", path=system),
            wide=True,
        )
        yield ArgsRow(
            "terminal_default_shell_args",
            t("settings.terminal.args"),
            t("settings.terminal.args.description"),
            ctx=self.ctx,
            placeholder="-l",
        )
        yield Group(t("settings.terminal.group.advanced"))
        yield ScrollbackRow(
            "terminal_scrollback_rows",
            t("settings.terminal.scrollback"),
            [(f"{n:,}", str(n)) for n in SCROLLBACK],
            t("settings.terminal.scrollback.description"),
            ctx=self.ctx,
        )
        yield ToggleRow(
            "terminal_scroll_on_input",
            t("settings.terminal.scroll_on_input"),
            t("settings.terminal.scroll_on_input.description"),
            ctx=self.ctx,
        )
        yield Group(t("settings.terminal.sessions"))
        yield InfoLine(t("settings.terminal.sessions.description"))
        yield ActionRow(
            t("settings.terminal.sessions.running"),
            "",
            [("refresh", t("settings.terminal.refresh"))],
            ctx=self.ctx,
            on_press=self.press,
            id="tm-sessions",
        )
        yield Vertical(id="tm-list")
        yield ActionRow(
            t("settings.terminal.host"),
            t("settings.terminal.host.description"),
            [("restart", t("settings.terminal.host.restart"))],
            ctx=self.ctx,
            on_press=self.press,
            id="tm-host",
        )

    def on_mount(self) -> None:
        self.run_worker(self.load_sessions(), group="terminal-sessions", exclusive=True)

    # ------------------------------------------------------------------ sessions

    async def press(self, name: str) -> None:
        if name == "refresh":
            await self.load_sessions()
        elif name == "restart":
            await self.restart_host()
        elif name.startswith("stop-"):
            await self.ctx.call("terminal.close", {"terminal_id": name.removeprefix("stop-")})
            # not awaited here: the list is redrawn, and this press runs in a row it removes
            self.run_worker(self.load_sessions(), group="terminal-sessions", exclusive=True)

    async def load_sessions(self) -> None:
        res = await self.ctx.call("terminal.list", {})
        if not self.is_attached:
            return
        terms = [x for x in res.get("terminals", []) if x.get("status") == "running"]
        home = str(Path.home())
        box = self.query_one("#tm-list", Vertical)
        await box.remove_children()
        rows = [
            ActionRow(
                x.get("title") or x["id"],
                x.get("cwd", "").replace(home, "~", 1),
                [(f"stop-{x['id']}", t("settings.terminal.stop"))],
                ctx=self.ctx,
                on_press=self.press,
                id=f"tm-{x['id']}",
            )
            for x in terms
        ]
        if rows:
            await box.mount(*rows)
        else:
            await box.mount(InfoLine(t("settings.terminal.sessions.none")))
        row = self.query_one("#tm-sessions", ActionRow)
        row.state(Text(t("settings.terminal.sessions.count", count=len(terms)), style="dim"))
        self.terminals = terms

    async def stop_all(self) -> int:
        n = 0
        for x in list(self.terminals):
            try:
                await self.ctx.call("terminal.close", {"terminal_id": x["id"]})
                n += 1
            except Exception:
                log.info("could not close %s", x["id"])
        return n

    async def restart_host(self) -> None:
        """Press twice: it ends every running terminal (the pty host holds them)."""
        row = self.query_one("#tm-host", ActionRow)
        loop = asyncio.get_running_loop()
        if self._armed is None or loop.time() - self._armed > RESTART_ARMED_S:
            self._armed = loop.time()
            row.error(None)
            row.state(Text(t("settings.terminal.host.again"), style=TOKENS["status-needs"]))
            return
        self._armed = None
        row.state("")
        await self.load_sessions()
        await self.stop_all()
        await asyncio.to_thread(Hooks.stop_pty_host)
        row.state(Text(t("settings.terminal.host.done"), style=TOKENS["status-working"]))
        await self.load_sessions()


def make(ctx: SettingsContext) -> TerminalSection:
    return TerminalSection(ctx)


def register() -> None:
    register_section(
        SectionSpec(
            "terminal",
            "workflows",
            t("settings.terminal.title"),
            t("settings.terminal.description"),
            order=40,
            factory=make,
            search=(
                SearchEntry(
                    t("settings.terminal.shell"),
                    t("settings.terminal.shell.description"),
                    ("shell", "terminal", "fish", "zsh", "bash", "login"),
                ),
                SearchEntry(
                    t("settings.terminal.args"),
                    t("settings.terminal.args.description"),
                    ("shell", "arguments", "args", "login"),
                ),
                SearchEntry(
                    t("settings.terminal.scrollback"),
                    t("settings.terminal.scrollback.description"),
                    ("history", "buffer", "lines"),
                ),
                SearchEntry(
                    t("settings.terminal.scroll_on_input"),
                    t("settings.terminal.scroll_on_input.description"),
                    ("typing", "paste", "jump", "bottom", "latest"),
                ),
                SearchEntry(
                    t("settings.terminal.sessions"),
                    t("settings.terminal.sessions.description"),
                    ("kill", "stop", "frozen", "restart", "host", "pty"),
                ),
            ),
        )
    )
