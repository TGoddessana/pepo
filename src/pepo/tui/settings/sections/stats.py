"""Settings > Stats & Usage (docs/11 section 2). orca: StatsPane.tsx (the three counters,
"Tracking since", "Usage Analytics" with a provider picker), UsageOverviewPane and the provider
panes (Range, Scope, "Enable Claude", "By model", "By project", "Recent sessions",
"Est. API-equivalent cost"; tmp/orca/src/renderer/src/components/stats/). orca's charts are
tables here; the plan usage orca shows in its status bar is the "Plan usage" group and the Home
panel (pepo.tui.plugins.p5_data).
"""

from __future__ import annotations

import logging
import time
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.widgets import Static

from pepo.tui.i18n import t
from pepo.tui.screens.forms import Choice
from pepo.tui.settings import SearchEntry, SectionSpec, SettingsContext, register_section
from pepo.tui.settings.fields import ActionRow, InfoLine
from pepo.tui.settings.rows import Group, SectionBody
from pepo.tui.theme import TOKENS
from pepo.usage import format as f

log = logging.getLogger("pepo.tui.settings")

PROVIDERS = ("claude", "codex", "opencode", "muse")
RANGES = ("7d", "30d", "90d", "all")


def provider_name(provider: str) -> str:
    return t(f"usage.provider.{provider}")


def limit_lines(limits: list[dict[str, Any]], now_ms: int | None = None) -> list[str]:
    """Plan usage, one block per account: its windows as meters."""
    lines: list[str] = []
    for p in limits:
        head = f"{provider_name(p['provider'])}  {p.get('account_label') or t('p5.system_default')}"
        if p.get("plan"):
            head += f"  ({p['plan']})"
        if not p.get("active", True):
            head += f"  {t('usage.plan.not_selected')}"
        lines.append(head)
        for w in p["windows"]:
            reset = f.until(w.get("resets_at"), now_ms)
            lines.append(
                f"  {f.window_name(w['name']):<4}{f.bar(w['used_percent'])} "
                f"{w['used_percent']:.0f}%  {reset}".rstrip()
            )
        if p.get("error"):
            lines.append(f"  {p['error']}")
        if p.get("updated_at"):
            key = (
                "usage.plan.updated_asked"
                if p.get("source") == "usage-api"
                else "usage.plan.updated"
            )
            lines.append(f"  {t(key, when=f.ago(p.get('updated_at'), now_ms))}")
    return lines


def summary_lines(s: dict[str, Any]) -> list[str]:
    rows = [
        [t("usage.total_tokens"), f.tokens(s["total_tokens"])],
        [t("usage.input_tokens"), f.tokens(s["input_tokens"])],
        [t("usage.output_tokens"), f.tokens(s["output_tokens"])],
        [t("usage.cache_read"), f.tokens(s["cache_read_tokens"])],
        [t("usage.cache_write"), f.tokens(s["cache_write_tokens"])],
        [t("usage.cache_reuse"), f.percent(s["cache_reuse_rate"])],
        [t("usage.sessions_turns"), f"{s['sessions']} / {s['turns']}"],
        [t("usage.active_days"), s["active_days"]],
        [t("usage.cost"), f.cost(s["estimated_cost_usd"], s["has_unpriced_models"])],
        [t("usage.top_model"), s["top_model"] or t("usage.no_model")],
        [t("usage.top_project"), s["top_project"] or "n/a"],
    ]
    out = f.table(rows).splitlines()
    if s["has_unpriced_models"]:
        out.append(t("usage.unpriced"))
    return out


def breakdown_lines(rows: list[dict[str, Any]], label: str, limit: int = 8) -> list[str]:
    head = [label, t("usage.sessions_turns"), t("usage.col.input"), t("usage.col.output"),
            t("usage.col.total"), t("usage.col.cost")]  # fmt: skip
    body = [
        [
            (provider_name(r["provider"]) + "  " if r.get("provider") else "") + r["label"],
            f"{r['sessions']} / {r['turns']}",
            f.tokens(r["input_tokens"]),
            f.tokens(r["output_tokens"]),
            f.tokens(r["total_tokens"]),
            f.cost(r["estimated_cost_usd"], r["has_unpriced_models"]),
        ]
        for r in rows[:limit]
    ]
    return f.table(body, head).splitlines() if body else []


class StatsSection(SectionBody):
    DEFAULT_CSS = """
    StatsSection .st-text { height: auto; margin-top: 1; }
    StatsSection .st-pick { height: 1; margin-top: 1; }
    StatsSection .st-label { color: $section-label; height: 1; margin-top: 1; }
    """

    def __init__(self, ctx: SettingsContext, **kw: Any) -> None:
        super().__init__(ctx, t("usage.title"), t("usage.description"), **kw)
        self.provider, self.range, self.scope, self.breakdown = "all", "30d", "all", "model"
        self.snapshot: dict[str, Any] | None = None
        self.polling: dict[str, Any] | None = None
        self._off_events: Any = None

    def compose_rows(self) -> ComposeResult:
        yield Static(t("p5.loading"), id="st-counters", classes="st-text", markup=False)
        yield Group(t("usage.plan"))
        yield InfoLine(t("usage.plan.description2"), classes="s-desc")
        yield Static("", id="st-limits", classes="st-text", markup=False)
        # orca's "Claude usage polling" switch (Accounts > Claude) and its "Refresh usage"
        yield ActionRow(
            t("usage.polling"),
            t("usage.polling.description"),
            [("toggle", t("usage.polling.turn_off"))],
            ctx=self.ctx,
            on_press=self.toggle_polling,
            id="st-polling",
        )
        yield ActionRow(
            t("usage.poll_now"),
            t("usage.poll_now.description"),
            [("refresh", t("usage.refresh"))],
            ctx=self.ctx,
            on_press=self.poll_now,
            id="st-poll",
        )
        yield Group(t("usage.analytics"))
        for provider in PROVIDERS:
            name = provider_name(provider)
            yield ActionRow(
                t("usage.tracking", provider=name),
                t("usage.tracking.description", provider=name),
                [("toggle", t("usage.enable"))],
                ctx=self.ctx,
                on_press=lambda _n, p=provider: self.toggle(p),
                id=f"st-track-{provider}",
            )
        yield ActionRow(
            t("usage.refresh"),
            t("usage.refresh.description"),
            [("refresh", t("usage.refresh"))],
            ctx=self.ctx,
            on_press=self.refresh_now,
            id="st-refresh",
        )
        yield Static(t("usage.provider"), classes="st-label")
        yield Choice(
            [(provider_name(p), p) for p in ("all", *PROVIDERS)], self.provider, id="st-provider"
        )
        yield Static(t("usage.range"), classes="st-label")
        yield Choice(
            [(t("usage.range.all") if r == "all" else r, r) for r in RANGES],
            self.range,
            id="st-range",
        )
        yield Static(t("usage.scope"), classes="st-label")
        yield Choice(
            [(t("usage.scope.all"), "all"), (t("usage.scope.pepo"), "pepo")],
            self.scope,
            id="st-scope",
        )
        yield Static(t("usage.breakdown"), classes="st-label")
        yield Choice(
            [(t("usage.by_model"), "model"), (t("usage.by_project"), "project")],
            self.breakdown,
            id="st-breakdown-pick",
        )
        yield Static("", id="st-summary", classes="st-text", markup=False)
        yield Static("", id="st-breakdown", classes="st-text", markup=False)
        yield Static("", id="st-sessions", classes="st-text", markup=False)

    def on_mount(self) -> None:
        super().on_mount()
        self._off_events = self.ctx.host.add_listener(["usage.updated"], self._on_event)
        self.run_worker(self.reload(), group="stats-load", exclusive=True)

    def on_unmount(self) -> None:
        super().on_unmount()
        if self._off_events:
            self._off_events()
            self._off_events = None

    async def _on_event(self, topic: str, data: dict[str, Any]) -> None:
        if self.is_attached:
            self.run_worker(self.reload(), group="stats-load", exclusive=True)

    def on_choice_changed(self, event: Choice.Changed) -> None:
        picked = {
            "st-provider": "provider",
            "st-range": "range",
            "st-scope": "scope",
            "st-breakdown-pick": "breakdown",
        }.get(event.choice.id or "")
        if picked is None:
            return
        event.stop()
        setattr(self, picked, event.choice.value)
        if picked == "breakdown":
            self.draw()
        else:
            self.run_worker(self.reload(), group="stats-load", exclusive=True)

    async def toggle(self, provider: str) -> None:
        state = next(
            (s for s in (self.snapshot or {}).get("scan", []) if s["provider"] == provider), None
        )
        enabled = bool(state and state["enabled"])
        await self.ctx.call("usage.set-enabled", {"provider": provider, "enabled": not enabled})
        if not enabled:
            await self.ctx.call("usage.refresh", {"provider": provider})
        await self.reload()

    async def toggle_polling(self, _name: str) -> None:
        state = await self.ctx.call("usage.polling")
        await self.ctx.call("usage.set-polling", {"enabled": not state["claude_enabled"]})
        await self.reload()

    async def poll_now(self, _name: str) -> None:
        await self.ctx.call("usage.poll-limits", {})
        await self.reload()

    async def refresh_now(self, _name: str) -> None:
        await self.ctx.call("usage.refresh", {})
        await self.reload()

    async def reload(self) -> None:
        try:
            stats = await self.ctx.call("usage.stats")
            limits = await self.ctx.call("usage.limits")
            try:
                self.polling = await self.ctx.call("usage.polling")
            except Exception:  # an older daemon: the row says nothing
                self.polling = None
            self.snapshot = await self.ctx.call(
                "usage.summary",
                {
                    "provider": self.provider,
                    "range": self.range,
                    "scope": self.scope,
                    "sessions": 8,
                },
            )
        except Exception as e:
            log.info("usage load failed: %s", e)
            if self.is_attached:
                detail = getattr(e, "message", None) or str(e)
                self.query_one("#st-counters", Static).update(t("p5.failed", detail=detail))
            return
        if not self.is_attached:
            return
        self.draw_counters(stats)
        lines = limit_lines(limits["limits"], self.ctx.host.now()) or [t("usage.plan.none2")]
        self.query_one("#st-limits", Static).update("\n".join(lines))
        if self.polling is not None:
            on = self.polling["claude_enabled"]
            row = self.query_one("#st-polling", ActionRow)
            word = t("usage.polling.on" if on else "usage.polling.off")
            if not self.polling["can_ask"]:
                word = t("usage.polling.sandbox")
            row.state(Text(word + "  ", style=TOKENS["status-working"] if on else "dim"))
            row.button("toggle").set_label(
                t("usage.polling.turn_off" if on else "usage.polling.turn_on")
            )
        self.draw()

    def draw_counters(self, s: dict[str, Any]) -> None:
        box = self.query_one("#st-counters", Static)
        if not s["total_agents_spawned"] and not s["total_prs_created"]:
            box.update(Text(t("usage.empty"), style="dim"))
            return
        text = (
            f"{t('usage.agents_spawned')}  {s['total_agents_spawned']}     "
            f"{t('usage.agent_time')}  {f.duration(s['total_agent_time_ms'])}     "
            f"{t('usage.prs_created')}  {s['total_prs_created']}"
        )
        if s.get("first_event_at"):
            date = time.strftime("%b %-d, %Y", time.localtime(s["first_event_at"] / 1000))
            text += "\n" + t("usage.tracking_since", date=date)
        box.update(text)

    def draw(self) -> None:
        snap = self.snapshot
        if snap is None or not self.is_attached:
            return
        any_on = False
        for state in snap["scan"]:
            row = self.query_one(f"#st-track-{state['provider']}", ActionRow)
            any_on = any_on or state["enabled"]
            if not state["enabled"]:
                word, style = t("usage.off"), "dim"
            elif state["scanning"]:
                word, style = t("usage.scanning"), TOKENS["status-waiting"]
            elif state.get("last_scan_error"):
                word, style = state["last_scan_error"], TOKENS["status-failed"]
            elif state.get("last_scan_completed_at"):
                when = f.ago(state["last_scan_completed_at"], self.ctx.host.now())
                word, style = t("usage.updated", time=when), TOKENS["status-working"]
            else:
                word, style = t("usage.not_scanned"), "dim"
            row.state(Text(word + "  ", style=style))
            row.button("toggle").set_label(
                t("usage.disable" if state["enabled"] else "usage.enable")
            )
        summary = self.query_one("#st-summary", Static)
        breakdown = self.query_one("#st-breakdown", Static)
        sessions = self.query_one("#st-sessions", Static)
        if not any_on:
            summary.update(Text(t("usage.start"), style="dim"))
            breakdown.update("")
            sessions.update("")
            return
        summary.update("\n".join(summary_lines(snap["summary"])))
        by_model = self.breakdown == "model"
        rows = snap["models"] if by_model else snap["projects"]
        label = t("usage.col.model" if by_model else "usage.col.project")
        title = t("usage.by_model" if by_model else "usage.by_project")
        lines = breakdown_lines(rows, label)
        breakdown.update("\n".join([title, *lines]) if lines else "")
        recent = [
            [
                f.ago(r["last_active_at"], self.ctx.host.now()),
                provider_name(r["provider"]),
                r["project_label"],
                r["model"] or "Unknown",
                r["turns"],
                f.tokens(r["total_tokens"]),
            ]
            for r in snap["recent_sessions"]
        ]
        head = [t("usage.col.last_active"), t("usage.col.agent"), t("usage.col.project"),
                t("usage.col.model"), t("usage.col.turns"), t("usage.col.total")]  # fmt: skip
        sessions.update("\n".join([t("usage.recent"), f.table(recent, head)]) if recent else "")


def make(ctx: SettingsContext) -> StatsSection:
    return StatsSection(ctx)


def register() -> None:
    register_section(
        SectionSpec(
            "stats",
            "interface",
            t("usage.title"),
            t("usage.description"),
            order=90,
            factory=make,
            search=(
                SearchEntry(
                    t("usage.title"),
                    t("usage.description"),
                    (
                        "stats",
                        "usage",
                        "statistics",
                        "agents",
                        "prs",
                        "time",
                        "tracking",
                        "claude",
                        "codex",
                        "opencode",
                        "muse",
                        "tokens",
                        "cache",
                        "cost",
                    ),
                ),  # fmt: skip
                SearchEntry(
                    t("usage.plan"),
                    t("usage.plan.description2"),
                    ("rate limit", "5 hour", "weekly", "quota", "subscription", "grok", "credits"),
                ),
                SearchEntry(
                    t("usage.polling"),
                    t("usage.polling.description"),
                    ("claude", "usage", "oauth", "credentials", "rate limit", "status bar"),
                ),
            ),
        )
    )
