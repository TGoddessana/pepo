"""Automations in the TUI (P3 lane J): a Home section and the automation view.

Home section "Automations" (order 10, orca's Home order: ... -> Automations -> Suggestions): one row
per automation, the last run's glyph, the name, and on the right when it runs next ("in 2h",
"events", "off"). Enter opens the automation view; r runs it now, e turns it on or off.

Automation view (center tab kind "automation", target = automation id): what it runs as, its
schedule or event rules, where results go ("results to:" like orca's CLI), and the recent runs.
Keys: r run now, e enable / disable, x remove (press twice; no modal dialog).
Data: automations.list / automations.show / automations.runs, live through automation.changed and
automation.run pushes.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.widgets import Static

from pepo.automations.triggers import describe_trigger
from pepo.contracts.automations import Automation, AutomationRun
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.tui import ext, glyphs
from pepo.tui.confirm import needs_confirm
from pepo.tui.i18n import t
from pepo.tui.state import relative_time
from pepo.tui.theme import TOKENS

from .rows import two_sided

log = logging.getLogger("pepo.tui.automations")

DIM = TOKENS["section-label"]
HOME_ROWS = 6
VIEW_RUNS = 20
REMOVE_CONFIRM_MS = 4_000

# glyph and color token per run status (docs/05 status colors)
RUN_LOOKS: dict[str, tuple[str, str]] = {
    "completed": ("✓", "status-working"),
    "dispatched": ("●", "status-waiting"),
    "dispatching": ("...", "status-waiting"),
    "pending": ("...", "status-idle"),
    "dispatch_failed": ("✗", "status-failed"),
    "skipped_precheck": ("-", "status-idle"),
    "skipped_missed": ("-", "status-needs"),
    "skipped_unavailable": ("-", "status-idle"),
}


def run_glyph(run: AutomationRun | None) -> Text:
    if run is None:
        return Text(glyphs.g(glyphs.SEP), DIM)
    glyph, color = RUN_LOOKS.get(str(run.status), ("?", "status-idle"))
    return Text(glyphs.sym(glyph), TOKENS[color])


def until(at: int | None, now: int) -> str:
    """'in 5m', 'in 2h', 'in 3d', 'due' (the scheduler will take it)."""
    if not at:
        return ""
    s = (at - now) // 1000
    if s <= 0:
        return t("automations.due")
    if s < 3600:
        return t("automations.in", when=f"{max(1, s // 60)}m")
    if s < 86400:
        return t("automations.in", when=f"{s // 3600}h")
    return t("automations.in", when=f"{s // 86400}d")


def next_text(a: Automation, now: int) -> str:
    if not a.enabled:
        return t("automations.off")
    if a.next_run_at:
        return until(a.next_run_at, now)
    if a.once is not None:
        return t("automations.waiting")
    if a.on:
        return t("automations.on_events")
    return ""


def newer(a: AutomationRun, b: AutomationRun | None) -> bool:
    return b is None or (a.scheduled_for, a.created_at) >= (b.scheduled_for, b.created_at)


async def _toggle(ctx: ext.ViewContext, a: Automation) -> None:
    await ctx.client.call("automations.edit", {"id": a.id, "enabled": not a.enabled})


class AutomationsSection:
    """ext.HomeSection for the Home panel."""

    key = "automations"
    order = 10
    title_key = "automations.home.title"
    topics = ["automation.changed", "automation.run", "bot.changed"]

    def __init__(self) -> None:
        self.autos: dict[str, Automation] = {}
        self.last: dict[str, AutomationRun] = {}
        self.bot_names: dict[str, str] = {}
        self.note: str | None = None

    async def load(self, client: Any) -> None:
        try:
            res = await client.call("automations.list", {})
        except RpcError as e:
            if e.code in (ErrorCode.METHOD_NOT_FOUND, ErrorCode.UNAVAILABLE):
                self.autos = {}
                return
            raise
        self.autos = {a["id"]: Automation.model_validate(a) for a in res["automations"]}
        runs = await client.call("automations.runs", {"limit": 200})
        self.last = {}
        for r in runs["runs"]:
            run = AutomationRun.model_validate(r)
            if newer(run, self.last.get(run.automation_id)):
                self.last[run.automation_id] = run
        try:
            bots = await client.call("bot.list", {})
            self.bot_names = {b["id"]: b["name"] for b in bots["bots"]}
        except RpcError:
            self.bot_names = {}

    def apply_event(self, topic: str, data: dict[str, Any]) -> bool:
        if topic == "automation.changed":
            a = Automation.model_validate(data["automation"])
            if data.get("removed"):
                self.autos.pop(a.id, None)
                self.last.pop(a.id, None)
            else:
                self.autos[a.id] = a
            return True
        if topic == "automation.run":
            run = AutomationRun.model_validate(data["run"])
            if run.automation_id in self.autos and newer(run, self.last.get(run.automation_id)):
                self.last[run.automation_id] = run
                return True
            return False
        if topic == "bot.changed":
            bot = data.get("bot") or {}
            if bot.get("id") and bot.get("name"):
                self.bot_names[bot["id"]] = bot["name"]
        return False

    def count(self) -> int:
        return len(self.autos)

    def _sorted(self) -> list[Automation]:
        far = 1 << 62

        def key(a: Automation) -> tuple[int, int, str]:
            return (0 if a.enabled else 1, a.next_run_at or far, a.name.lower())

        return sorted(self.autos.values(), key=key)

    def rows(self, now_ms: int, width: int) -> list[ext.HomeRow]:
        if not self.autos:
            return [ext.HomeRow("empty", Text(t("automations.home.empty"), DIM), disabled=True)]
        out = []
        autos = self._sorted()
        for a in autos[:HOME_ROWS]:
            left = Text()
            left.append_text(run_glyph(self.last.get(a.id)))
            left.append(" ")
            left.append(a.name, "" if a.enabled else DIM)
            if a.bot is not None and a.bot.bot_id in self.bot_names:
                left.append(f" {glyphs.g(glyphs.SEP)} {self.bot_names[a.bot.bot_id]}", DIM)
            out.append(
                ext.HomeRow(a.id, two_sided(left, Text(next_text(a, now_ms), DIM), width), a)
            )
        if len(autos) > HOME_ROWS:
            more = t("automations.home.more", n=len(autos) - HOME_ROWS)
            out.append(ext.HomeRow("more", Text(f"  {more}", DIM), disabled=True))
        return out

    async def on_select(self, ctx: ext.ViewContext, row: ext.HomeRow) -> None:
        a: Automation = row.payload
        await ctx.open(ext.OpenView("automation", a.id, title=a.name))

    async def on_key(self, ctx: ext.ViewContext, row: ext.HomeRow, key: str) -> bool:
        a: Automation | None = row.payload
        if a is None or key not in ("r", "e"):
            return False
        # The row may be stale (removed from the CLI) or the daemon may refuse: say so. An error
        # raised out of a key handler would end the whole app.
        try:
            if key == "r":
                await ctx.client.call("automations.run", {"id": a.id})
            else:
                await _toggle(ctx, a)
        except RpcError as e:
            notify = getattr(ctx.host, "notify", None)
            if notify is not None:
                notify(e.message, severity="error")
            else:
                log.warning("automation key %s failed: %s", key, e.message)
        return True


class AutomationView(VerticalScroll):
    DEFAULT_CSS = """
    AutomationView { background: $pane-main; padding: 1 2; height: 1fr; }
    AutomationView .auto-head { height: auto; }
    AutomationView .auto-text { height: auto; margin: 1 0 0 0; }
    AutomationView .auto-label { color: $section-label; text-style: bold; height: auto;
        margin: 1 0 0 0; }
    AutomationView .auto-rows { height: auto; }
    AutomationView .auto-hint { color: $text-muted; height: auto; margin: 1 0 0 0; }
    AutomationView .auto-error { color: $status-failed; height: auto; }
    """
    BINDINGS = [
        Binding("r", "run_now", show=False),
        Binding("e", "toggle", show=False),
        Binding("x", "remove", show=False),
    ]
    can_focus = True

    def __init__(self, ctx: ext.ViewContext, **kw: Any) -> None:
        super().__init__(id="automation-view", **kw)
        self.ctx = ctx
        self.aid = ctx.target
        self.detail: dict[str, Any] | None = None
        self.automation: Automation | None = None
        self.runs: list[AutomationRun] = []
        self.removed = False
        self._remove_armed_at: int | None = None
        self._off: Any = None

    def compose(self) -> ComposeResult:
        yield Static(t("automations.view.loading"), classes="auto-head", id="auto-head")
        yield Static("", classes="auto-text", id="auto-text")
        yield Static("", classes="auto-error", id="auto-error")
        yield Static(t("automations.view.runs").upper(), classes="auto-label")
        yield Static("", classes="auto-rows", id="auto-runs")
        yield Static(glyphs.sym(t("automations.view.keys")), classes="auto-hint", id="auto-hint")

    async def on_mount(self) -> None:
        self._off = self.ctx.on_event(
            ["automation.changed", "automation.run", ext.RECONNECTED], self._on_event
        )
        self.call_after_refresh(self._load_safe)

    def on_unmount(self) -> None:
        if self._off:
            self._off()

    async def _load_safe(self) -> None:
        try:
            await self.load()
        except RpcError as e:
            self._error(e.message)
        except Exception:
            log.exception("automation view failed to load")

    def _error(self, msg: str) -> None:
        self.query_one("#auto-error", Static).update(Text(msg, TOKENS["status-failed"]))

    async def load(self) -> None:
        try:
            res = await self.ctx.client.call("automations.show", {"id": self.aid})
        except RpcError as e:
            if e.code != ErrorCode.NOT_FOUND:
                raise
            self.automation = None
            self.query_one("#auto-head", Static).update(t("automations.view.missing"))
            return
        self.detail = res
        self.automation = Automation.model_validate(res["automation"])
        self.runs = [AutomationRun.model_validate(r) for r in res.get("runs", [])][:VIEW_RUNS]
        self.render_view()

    async def _on_event(self, topic: str, data: dict[str, Any]) -> None:
        if topic == ext.RECONNECTED:
            await self._load_safe()
            return
        if topic == "automation.changed":
            if data["automation"]["id"] != self.aid:
                return
            if data.get("removed"):
                self.removed = True
                self.automation = None
                self.query_one("#auto-head", Static).update(t("automations.view.removed"))
                self.query_one("#auto-text", Static).update("")
                self.query_one("#auto-runs", Static).update("")
                return
            await self._load_safe()
        elif topic == "automation.run" and data["run"]["automation_id"] == self.aid:
            await self._load_safe()

    # ------------------------------------------------------------ render

    def _width(self) -> int:
        return max(30, (self.content_region.width or self.size.width or 80) - 2)

    def render_view(self) -> None:
        a = self.automation
        if a is None or self.detail is None:
            return
        now = self.ctx.now()
        width = self._width()
        head = Text()
        head.append(a.name, "bold")
        state = t("automations.view.enabled") if a.enabled else t("automations.view.disabled")
        meta = Text(state, TOKENS["status-working"] if a.enabled else DIM)
        self.query_one("#auto-head", Static).update(two_sided(head, meta, width))

        body = Text()

        def line(label: str, value: str) -> None:
            if body.plain:
                body.append("\n")
            body.append(f"{label} ", DIM)
            body.append(value)

        if a.bot is not None:
            runs_in = (
                t("automations.view.runs_new")
                if a.bot.runs_in == "new"
                else t(
                    "automations.view.runs_chat", chat=a.bot.chat_id or t("automations.home_chat")
                )
            )
            line(t("automations.view.bot"), f"{a.bot.bot_id} {glyphs.g(glyphs.SEP)} {runs_in}")
        elif a.project is not None:
            pt = a.project
            line(
                t("automations.view.project"),
                f"{pt.project_id} {glyphs.g(glyphs.SEP)} {pt.agent} {glyphs.g(glyphs.SEP)} {pt.workspace_mode.replace('_', '-')}",
            )
        if self.detail.get("schedule_text"):
            line(t("automations.view.when"), self.detail["schedule_text"])
        for tr in a.on:
            line(t("automations.view.on"), describe_trigger(tr))
        if a.once is not None and a.once.by:
            by = datetime.fromtimestamp(a.once.by / 1000).strftime("%Y-%m-%d %H:%M")
            line(t("automations.view.by"), by)
        if a.precheck is not None:
            line(t("automations.view.precheck"), f"{a.precheck.command} ({a.precheck.timeout_s}s)")
        nxt = next_text(a, now)
        if nxt:
            line(t("automations.view.next"), nxt)
        if self.detail.get("results_text"):
            body.append("\n")
            body.append(self.detail["results_text"])
        if body.plain:
            body.append("\n\n")
        body.append(a.prompt, DIM)
        self.query_one("#auto-text", Static).update(body)

        runs = Text()
        if not self.runs:
            runs.append(t("automations.view.no_runs"), DIM)
        for i, r in enumerate(self.runs):
            if i:
                runs.append("\n")
            left = Text()
            left.append_text(run_glyph(r))
            left.append(f" {t('automations.status.' + str(r.status))}")
            if r.occurrence_count > 1:
                left.append(f" x{r.occurrence_count}", DIM)
            left.append(f"  {t('automations.trigger.' + r.trigger)}", DIM)
            runs.append_text(two_sided(left, Text(relative_time(r.scheduled_for, now), DIM), width))
            detail = r.error or r.result_text
            if detail:
                runs.append("\n")
                first = detail.strip().splitlines()[0] if detail.strip() else ""
                runs.append_text(two_sided(Text(f"   {first}", DIM), Text(""), width))
        self.query_one("#auto-runs", Static).update(runs)

    # ------------------------------------------------------------ keys

    async def _call(self, method: str, params: dict[str, Any]) -> Any:
        try:
            return await self.ctx.client.call(method, params)
        except RpcError as e:
            self._error(e.message)
            return None

    async def action_run_now(self) -> None:
        if self.automation is None:
            return
        self.query_one("#auto-error", Static).update("")
        await self._call("automations.run", {"id": self.aid})
        await self._load_safe()

    async def action_toggle(self) -> None:
        if self.automation is None:
            return
        res = await self._call(
            "automations.edit", {"id": self.aid, "enabled": not self.automation.enabled}
        )
        if res is not None:
            await self._load_safe()

    async def action_remove(self) -> None:
        """First x arms, a second x within a few seconds removes (no blocking dialog)."""
        if self.automation is None:
            return
        now = self.ctx.now()
        hint = self.query_one("#auto-hint", Static)
        armed = (
            self._remove_armed_at is not None and now - self._remove_armed_at <= REMOVE_CONFIRM_MS
        )
        # Settings > General > Confirmations > "Deleting an automation" off: no second press
        if not armed and await needs_confirm(self.ctx.client, "skip_delete_automation_confirm"):
            self._remove_armed_at = now
            hint.update(Text(t("automations.view.remove_confirm"), TOKENS["status-needs"]))
            return
        self._remove_armed_at = None
        res = await self._call("automations.remove", {"id": self.aid})
        if res is not None:
            self.removed = True
            self.automation = None
            self.query_one("#auto-head", Static).update(t("automations.view.removed"))
            self.query_one("#auto-text", Static).update("")
            self.query_one("#auto-runs", Static).update("")
        hint.update(glyphs.sym(t("automations.view.keys")))
