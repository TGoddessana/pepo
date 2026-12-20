"""Settings > Advanced (docs/08 section 4, Advanced): the daemon (version, contract, pid, home,
socket, how long it has run), "Restart daemon", the `pepo doctor` report, and "Open settings.json".
orca's Advanced pane (advanced/AdvancedPane.tsx: HTTP/1.1, proxies) is about Electron's networking
and is left out; its words "Restart" / "Restart required" are kept for the daemon restart.

Restarting the daemon is the same as `pepo daemon stop` then `pepo daemon start`: terminals keep
running in the pty host; chats and agent runs the daemon holds end.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual.app import ComposeResult

from pepo.contracts.paths import PepoPaths
from pepo.tui.i18n import t
from pepo.tui.settings import SearchEntry, SectionSpec, SettingsContext, editor, register_section
from pepo.tui.settings.fields import ActionRow, InfoLine
from pepo.tui.settings.rows import Group, SectionBody
from pepo.tui.theme import TOKENS

log = logging.getLogger("pepo.tui.settings")
ARMED_S = 4.0
DOCTOR_TIMEOUT_S = 30.0


def restart_daemon() -> int:
    """pepo daemon stop; pepo daemon start. Returns the new pid."""
    from pepo.daemon.launcher import start_detached, stop_daemon

    stop_daemon()
    return start_detached()


def run_doctor() -> str:
    """`pepo doctor` (read only), as the words it prints."""
    proc = subprocess.run(
        [sys.executable, "-P", "-m", "pepo.cli.main", "doctor"],
        capture_output=True,
        text=True,
        timeout=DOCTOR_TIMEOUT_S,
        check=False,
    )
    return (proc.stdout + proc.stderr).strip()


class Hooks:
    """What a test can replace."""

    restart_daemon: Callable[[], int] = staticmethod(restart_daemon)
    run_doctor: Callable[[], str] = staticmethod(run_doctor)


def uptime(ms: int) -> str:
    s = max(0, ms // 1000)
    days, rest = divmod(s, 86_400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"


class AdvancedSection(SectionBody):
    def __init__(self, ctx: SettingsContext, **kw: Any) -> None:
        super().__init__(
            ctx, t("settings.advanced.title"), t("settings.advanced.description"), **kw
        )
        self.paths = PepoPaths.from_env()
        self._armed: float | None = None

    def compose_rows(self) -> ComposeResult:
        yield Group(t("settings.advanced.daemon"))
        yield InfoLine(t("settings.advanced.reading"), id="ad-info")
        yield ActionRow(
            t("settings.advanced.restart"),
            t("settings.advanced.restart.description"),
            [("restart", t("settings.advanced.restart.button"))],
            ctx=self.ctx,
            on_press=self.press,
            id="ad-restart",
        )
        yield Group(t("settings.advanced.doctor"))
        yield ActionRow(
            t("settings.advanced.doctor.run"),
            t("settings.advanced.doctor.description"),
            [("doctor", t("settings.advanced.doctor.button"))],
            ctx=self.ctx,
            on_press=self.press,
            id="ad-doctor",
        )
        yield InfoLine("", id="ad-doctor-out")
        yield Group(t("settings.advanced.files"))
        yield ActionRow(
            t("settings.advanced.open"),
            t("settings.advanced.open.description", path=self.paths.settings),
            [("open", t("settings.advanced.open.button"))],
            ctx=self.ctx,
            on_press=self.press,
            id="ad-open",
        )

    def on_mount(self) -> None:
        self.run_worker(self.load_info(), group="advanced-info", exclusive=True)

    async def load_info(self) -> None:
        lines: list[str] = []
        try:
            # the answer the app got when it connected; never say hello again (that would redo
            # who is calling)
            hello = getattr(self.ctx.client, "hello", None) or await self.ctx.call(
                "system.hello", {"client": "tui"}
            )
            status = await self.ctx.call("system.status", {})
        except Exception as e:
            lines.append(t("settings.advanced.unreadable", detail=getattr(e, "message", None) or e))
            hello, status = {}, {}
        if hello and status:
            lines += [
                f"{t('settings.advanced.version')}  {hello.get('daemon_version', '?')}",
                f"{t('settings.advanced.contract')}  {hello.get('contract_version', '?')}",
                f"{t('settings.advanced.pid')}  {status.get('pid', hello.get('pid', '?'))}",
                f"{t('settings.advanced.uptime')}  {uptime(int(status.get('uptime_ms', 0)))}",
                f"PEPO_HOME  {self.paths.home}",
                f"{t('settings.advanced.socket')}  {self.paths.socket}",
            ]
        if self.is_attached:
            self.query_one("#ad-info", InfoLine).update("\n".join(lines))

    async def press(self, name: str) -> None:
        if name == "restart":
            await self.restart()
        elif name == "doctor":
            await self.doctor()
        elif name == "open":
            editor.open_file(self.app, self.paths.settings)

    async def restart(self) -> None:
        row = self.query_one("#ad-restart", ActionRow)
        loop = asyncio.get_running_loop()
        if self._armed is None or loop.time() - self._armed > ARMED_S:
            self._armed = loop.time()
            row.state(Text(t("settings.advanced.restart.again"), style=TOKENS["status-needs"]))
            return
        self._armed = None
        row.state(Text(t("settings.advanced.restart.working"), style="dim"))
        pid = await asyncio.to_thread(Hooks.restart_daemon)
        row.state(
            Text(t("settings.advanced.restart.done", pid=pid), style=TOKENS["status-working"])
        )
        self.run_worker(self.load_info(), group="advanced-info", exclusive=True)

    async def doctor(self) -> None:
        row = self.query_one("#ad-doctor", ActionRow)
        row.state(Text(t("settings.advanced.doctor.running"), style="dim"))
        try:
            report = await asyncio.to_thread(Hooks.run_doctor)
        finally:
            row.state("")
        self.query_one("#ad-doctor-out", InfoLine).update(report or t("settings.advanced.empty"))


def make(ctx: SettingsContext) -> AdvancedSection:
    return AdvancedSection(ctx)


def register() -> None:
    register_section(
        SectionSpec(
            "advanced",
            "advanced",
            t("settings.advanced.title"),
            t("settings.advanced.description"),
            order=10,
            factory=make,
            search=(
                SearchEntry(
                    t("settings.advanced.restart"),
                    t("settings.advanced.restart.description"),
                    ("daemon", "restart", "stop", "start"),
                ),
                SearchEntry(
                    t("settings.advanced.doctor.run"),
                    t("settings.advanced.doctor.description"),
                    ("doctor", "tmux", "check", "terminal"),
                ),
                SearchEntry(
                    t("settings.advanced.open"),
                    t("settings.advanced.open.description", path="settings.json"),
                    ("edit", "file", "json", "editor"),
                ),
            ),
        )
    )
