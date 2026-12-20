"""Settings > Integrations (docs/08 section 4, Set Up). orca: IntegrationsPane.tsx ("Review
providers", "Task providers"; tmp/orca/src/renderer/src/components/settings/integrations/).

Review providers: GitHub (the owner's `gh`: installed, signed in, "Re-check"). Task providers:
Linear (the connector's state, "Add Linear access" opens the Connect window). The other providers
orca lists are dim "P6" lines.
"""

from __future__ import annotations

import logging
from typing import Any

from rich.text import Text
from textual.app import ComposeResult

from pepo.tui.i18n import t
from pepo.tui.screens.connect import ConnectScreen
from pepo.tui.settings import SearchEntry, SectionSpec, SettingsContext, gh_probe, register_section
from pepo.tui.settings.fields import ActionRow
from pepo.tui.settings.rows import Group, SectionBody
from pepo.tui.theme import TOKENS

log = logging.getLogger("pepo.tui.settings")

REVIEW_LATER = ("GitLab", "Bitbucket", "Azure DevOps", "Gitea")
TASK_LATER = ("GitLab", "Jira")


class IntegrationsSection(SectionBody):
    def __init__(self, ctx: SettingsContext, **kw: Any) -> None:
        super().__init__(
            ctx, t("settings.integrations.title"), t("settings.integrations.description"), **kw
        )

    def compose_rows(self) -> ComposeResult:
        yield Group(t("settings.integrations.review"))
        yield ActionRow(
            "GitHub",
            t("settings.integrations.github.description"),
            [("recheck", t("settings.integrations.recheck"))],
            ctx=self.ctx,
            on_press=self.press,
            id="i-github",
        )
        for name in REVIEW_LATER:
            yield ActionRow(name, "", [], ctx=self.ctx, id=f"i-r-{name.split()[0].lower()}")
        yield Group(t("settings.integrations.tasks"))
        yield ActionRow(
            "Linear",
            t("settings.integrations.linear.description"),
            [("add", t("settings.integrations.linear.add"))],
            ctx=self.ctx,
            on_press=self.press,
            id="i-linear",
        )
        for name in TASK_LATER:
            yield ActionRow(name, "", [], ctx=self.ctx, id=f"i-t-{name.lower()}")

    async def on_mount(self) -> None:
        for row in self.query(ActionRow):
            if row.id and (row.id.startswith("i-r-") or row.id.startswith("i-t-")):
                row.state(Text(t("settings.integrations.later"), style="dim"))
        self.run_worker(self.check(), group="integrations-check", exclusive=True)

    async def press(self, name: str) -> None:
        if name == "recheck":
            await self.check_github()
        elif name == "add":
            await self.add_linear()

    async def check(self) -> None:
        await self.check_github()
        await self.check_linear()

    async def check_github(self) -> None:
        row = self.query_one("#i-github", ActionRow)
        row.state(Text(t("settings.integrations.checking"), style="dim"))
        st = await gh_probe.probe()
        if not self.is_attached:
            return
        if not st.installed:
            row.state(Text(t("settings.integrations.github.missing"), style=TOKENS["status-needs"]))
            row.error(t("settings.integrations.github.install"))
        elif not st.signed_in:
            row.state(
                Text(t("settings.integrations.github.signed_out"), style=TOKENS["status-needs"])
            )
            row.error(t("settings.integrations.github.sign_in"))
        else:
            word = t("settings.integrations.github.ready", account=st.account or "gh")
            row.state(Text(word, style=TOKENS["status-working"]))
            row.error(None)

    async def linear_state(self) -> str | None:
        """The state of a Linear connector, or None when there is none."""
        try:
            res = await self.ctx.call("connectors.list", {})
        except Exception as e:
            log.info("connectors.list failed: %s", e)
            return None
        ids = [c["id"] for c in res.get("connectors", []) if c.get("kind") == "linear"]
        states = {s["connector_id"]: s.get("state") for s in res.get("statuses", [])}
        found = [states.get(i) or "off" for i in ids]
        for best in ("connected", "connecting", "needs_token", "error", "off"):
            if best in found:
                return best
        return None

    async def check_linear(self) -> None:
        row = self.query_one("#i-linear", ActionRow)
        state = await self.linear_state()
        if not self.is_attached:
            return
        if state is None:
            row.state(Text(t("settings.integrations.linear.none"), style="dim"))
        else:
            style = TOKENS["status-working"] if state == "connected" else TOKENS["status-needs"]
            row.state(Text(t(f"connectors.state.{state}"), style=style))

    async def add_linear(self) -> None:
        res = await self.ctx.call("bot.list", {})
        bots = sorted(
            ((b["name"], b["id"]) for b in res.get("bots", [])), key=lambda b: b[0].lower()
        )
        if not bots:
            raise RuntimeError(t("settings.integrations.linear.no_bot"))

        async def done(_result: Any) -> None:
            await self.check_linear()

        self.app.push_screen(ConnectScreen(self.ctx.client, bots, kind="linear"), done)


def make(ctx: SettingsContext) -> IntegrationsSection:
    return IntegrationsSection(ctx)


def register() -> None:
    register_section(
        SectionSpec(
            "integrations",
            "setup",
            t("settings.integrations.title"),
            t("settings.integrations.description"),
            order=20,
            factory=make,
            search=(
                SearchEntry(
                    "GitHub",
                    t("settings.integrations.github.description"),
                    ("gh", "review", "pull requests", "sign in", "login"),
                ),
                SearchEntry(
                    "Linear",
                    t("settings.integrations.linear.description"),
                    ("tasks", "issues", "access", "connect"),
                ),
            ),
        )
    )
