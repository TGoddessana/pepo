"""Settings > Agents (docs/08 section 4, AI Capabilities). orca: settings/agents/AgentsPane.tsx,
surfaces/AgentDefaultSurfaceSection.tsx:214-270, launch/DefaultAgentSetting.tsx,
launch/AgentDetectionCatalog.tsx, permissions/AllAgentsPermissionSetting.tsx,
behavior/AgentWorkspaceTrustSetting.tsx and onboarding/YoloPermissionsControl.tsx:44-117.

The page only writes settings.json keys; what they do at a start is agents/launch_policy.py.

v2.12 (docs/10 section 3): the page lists the whole catalog. Claude and Codex always have their
rows; every other agent gets the same rows once agent.detect finds it on this computer (or the
person has settings for it), and the rest are named under "Available to install", as in orca's
AgentDetectionCatalog.tsx:100-125. An agent whose status hooks live in its own config has one more
row, "agent status hooks" (orca AgentsPane.tsx:132-144 has one switch for every agent; pepo asks
per agent and starts with none, docs/10 section 4)."""

from __future__ import annotations

import logging
from typing import Any

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Static

from pepo.agents.catalog import CATALOG, listed
from pepo.contracts.rpc import Settings
from pepo.tui.i18n import t
from pepo.tui.screens.forms import Choice, FormButton
from pepo.tui.settings import SearchEntry, SectionSpec, SettingsContext, register_section
from pepo.tui.settings.acp_rows import SharedServerRow, show_models
from pepo.tui.settings.agent_rows import (
    ArgsRow,
    BelowChoiceRow,
    DictChoiceRow,
    EnabledRow,
    ResettingChoiceRow,
    TextRow,
)
from pepo.tui.settings.rows import ChoiceRow, Group, SectionBody, ToggleRow

log = logging.getLogger("pepo.tui.settings")

# orca's order for the global choice (tui-agent-permission-choice.ts:21-27 AGENT_PERMISSION_CHOICES
# is own / ask / accept-edits / auto / full-access; the menu shows the modes, then own)
CHOICES = ("ask", "accept-edits", "auto", "full-access", "own")
# the agents whose rows are always there; the others appear when they are found (ALL_AGENTS)
AGENTS = [(a, CATALOG[a].name) for a in ("claude", "codex")]
ALL_AGENTS = [(spec.id, spec.name) for spec in listed()]
NAMES = dict(ALL_AGENTS)
# Codex has no flag for accept-edits (catalog.CODEX_CHOICE_ARGS): do not offer what adds nothing
NO_ACCEPT_EDITS = frozenset({"codex"})


def choice_options() -> list[tuple[str, str]]:
    return [(t(f"agents.permission.{c}"), c) for c in CHOICES]


def agent_options(agent: str, supported: list[str] | None = None) -> list[tuple[str, str]]:
    """supported: the choices agent.detect says this agent takes (catalog.permission_choices)."""
    own = [(t("agents.permission.default"), "default")]
    for c in CHOICES:
        if c == "accept-edits" and agent in NO_ACCEPT_EDITS:
            continue
        if supported is not None and c not in supported:
            continue
        label = t("agents.permission.own_short") if c == "own" else t(f"agents.permission.{c}")
        own.append((label, c))
    return own


class AgentsSection(SectionBody):
    def __init__(self, ctx: SettingsContext) -> None:
        super().__init__(ctx, t("agents.title"), t("agents.description"))
        self.detected: dict[str, dict[str, Any]] = {}
        self.detecting = False

    def compose_rows(self) -> ComposeResult:
        yield ChoiceRow(
            "agent_default_surface",
            t("agents.surface.title"),
            [(t("agents.surface.chat"), "chat"), (t("agents.surface.terminal"), "terminal")],
            t("agents.surface.description"),
            ctx=self.ctx,
        )
        yield ResettingChoiceRow(
            "default_agent",
            t("agents.default.title"),
            self.default_options(self.ctx.settings),
            t("agents.default.description"),
            ctx=self.ctx,
        )
        yield PermissionRow(
            "agent_permission_default",
            t("agents.permissions.title"),
            choice_options(),
            t("agents.permissions.description"),
            ctx=self.ctx,
        )
        for agent, name in AGENTS:  # orca YoloPermissionsControl: shown only while it applies
            with Horizontal(classes="ag-notice", id=f"notice-{agent}"):
                yield Static(
                    t("agents.permission.still_full", agent=name), classes="ag-notice-text"
                )
                yield FormButton(t("agents.permission.use_own"), id=f"own-{agent}")
        yield Group(t("agents.installed"))
        for agent, name in AGENTS:
            yield from self.agent_rows(agent, name)
        yield Vertical(id="ag-more")  # the other agents found on this computer
        yield Static(t("agents.command_hint"), classes="s-desc ag-hint", markup=False)
        yield Group(t("agents.available"), id="ag-available-title")
        yield Static("", id="ag-available", classes="s-desc", markup=False)
        yield Static("", id="ag-detect-note", classes="r-error -shown", markup=False)
        yield FormButton(t("agents.refresh"), id="ag-refresh")
        yield ToggleRow(
            "agent_workspace_trust",
            t("agents.trust.title"),
            t("agents.trust.description"),
            ctx=self.ctx,
        )

    def agent_rows(self, agent: str, name: str, found: dict[str, Any] | None = None) -> Any:
        """One agent's rows: On / Off, its permission, Command, Arguments, and status hooks when
        they are kept in its own config."""
        yield EnabledRow(
            agent, name, ctx=self.ctx, on=t("agents.enabled"), off=t("agents.disabled")
        )
        yield DictChoiceRow(
            "agent_permission_overrides",
            agent,
            t("agents.permission.override", agent=name),
            agent_options(agent, (found or {}).get("permissions") or None),
            ctx=self.ctx,
        )
        yield TextRow(
            "agent_cmd_overrides",
            agent,
            f"{name} {t('agents.command')}",
            CATALOG[agent].command,
            ctx=self.ctx,
        )
        yield ArgsRow(
            "agent_default_args",
            agent,
            f"{name} {t('agents.arguments')}",
            t("agents.no_args"),
            ctx=self.ctx,
        )
        if (found or {}).get("hooks") == "managed":
            yield HooksRow(agent, name, ctx=self.ctx, section=self)
        if CATALOG[agent].chat == "acp":
            # v2.14: one process for its chats, and the models it offers (settings/acp_rows.py)
            yield SharedServerRow(agent, name, ctx=self.ctx)
            yield FormButton(
                t("agents.acp.models.button", agent=name), id=f"models-{agent}", classes="ag-models"
            )

    def has_settings(self, agent: str, settings: Settings) -> bool:
        return (
            agent in settings.disabled_agents
            or agent in settings.agent_permission_overrides
            or agent in settings.agent_cmd_overrides
            or agent in settings.agent_default_args
            or agent in settings.managed_agent_hooks
            or agent in settings.acp_shared_servers
            or settings.default_agent == agent
        )

    async def rebuild_more(self) -> None:
        """The rows of every other agent that is on this computer or has settings, and the names
        of the rest."""
        more = self.query_one("#ag-more", Vertical)
        settings = self.ctx.settings
        shown = [a for a, _ in AGENTS]
        want = [
            a
            for a, _ in ALL_AGENTS
            if a not in shown
            and ((self.detected.get(a) or {}).get("path") or self.has_settings(a, settings))
        ]
        have = [r.agent for r in more.query(EnabledRow)]
        if want != have:
            await more.remove_children()
            rows: list[Any] = []
            for agent in want:
                with_notice = Horizontal(
                    Static(
                        t("agents.permission.still_full", agent=NAMES[agent]),
                        classes="ag-notice-text",
                    ),
                    FormButton(t("agents.permission.use_own"), id=f"own-{agent}"),
                    classes="ag-notice",
                    id=f"notice-{agent}",
                )
                rows.append(with_notice)
                rows.extend(self.agent_rows(agent, NAMES[agent], self.detected.get(agent)))
            if rows:
                await more.mount_all(rows)
        rest = [name for a, name in ALL_AGENTS if a not in shown and a not in want]
        self.query_one("#ag-available-title").display = bool(rest)
        available = self.query_one("#ag-available", Static)
        available.display = bool(rest)
        count = t("agents.available.count", count=len(rest))
        available.update(f"{count}: {', '.join(rest)}")

    DEFAULT_CSS = """
    AgentsSection #ag-more { height: auto; }
    AgentsSection .ag-notice { height: auto; margin-top: 1; }
    AgentsSection .ag-notice-text { width: 1fr; color: $status-needs; }
    AgentsSection .ag-hint { margin-top: 1; }
    AgentsSection #ag-refresh { margin-left: 0; margin-top: 1; }
    AgentsSection .ag-models { margin-left: 0; }
    """

    def on_mount(self) -> None:
        super().on_mount()
        self.run_worker(self.detect(), group="agents-detect", exclusive=True)

    # ------------------------------------------------------------------ what was found

    async def detect(self) -> None:
        """agent.detect: which agents are on this computer (orca: Refresh re-reads the PATH)."""
        self.detecting = True
        self.query_one("#ag-refresh", FormButton).set_label(t("agents.refreshing"))
        note = ""
        try:
            res = await self.ctx.call("agent.detect")
            self.detected = {a["id"]: a for a in res.get("agents", [])}
            if not any(a.get("path") for a in self.detected.values()):
                note = t("agents.none_detected")
        except Exception as e:
            log.info("agent.detect failed: %s", e)
            note = t("agents.detect_failed", detail=getattr(e, "message", None) or str(e))
        self.detecting = False
        if not self.is_attached:
            return
        self.query_one("#ag-refresh", FormButton).set_label(t("agents.refresh"))
        self.query_one("#ag-detect-note", Static).update(note)
        await self.rebuild_more()
        self._redraw(self.ctx.settings)

    def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        bid = event.button.id or ""
        if bid == "ag-refresh":
            if not self.detecting:
                self.run_worker(self.detect(), group="agents-detect", exclusive=True)
        elif bid.startswith("own-"):
            self.run_worker(self.use_own(bid.removeprefix("own-")), group=f"own-{bid}")
        elif bid.startswith("models-"):
            agent = bid.removeprefix("models-")
            self.run_worker(show_models(self, agent, NAMES[agent]), group=bid, exclusive=True)

    async def use_own(self, agent: str) -> None:
        """orca applyAgentPermissionOverrides(settings, [agent], 'own')."""
        overrides = dict(self.ctx.settings.agent_permission_overrides)
        overrides[agent] = "own"
        try:
            await self.ctx.update({"agent_permission_overrides": overrides})
        except Exception as e:
            self.notify(t("settings.update_failed", detail=getattr(e, "message", None) or str(e)))

    # ------------------------------------------------------------------ drawing

    def default_options(self, settings: Settings) -> list[tuple[str, str]]:
        """Auto, Blank Terminal, then the agents found and on (orca default-agent-select-value.ts:
        installed agents that are not turned off, and the saved one even when it is gone)."""
        out = [(t("agents.default.auto"), "auto"), (t("agents.default.blank"), "blank")]
        names = NAMES
        shown = [
            a
            for a, _ in ALL_AGENTS
            if (self.detected.get(a) or {}).get("path") and a not in settings.disabled_agents
        ]
        if settings.default_agent in names and settings.default_agent not in shown:
            shown.append(settings.default_agent)
        return out + [(names[a], a) for a in shown]

    def show(self, settings: Settings) -> None:
        row = next((r for r in self.query(ResettingChoiceRow) if r.key == "default_agent"), None)
        if row is not None:
            row.set_options(self.default_options(settings), settings)
        for enabled in self.query(EnabledRow):
            agent = enabled.agent
            for notice in self.query(f"#notice-{agent}"):
                notice.display = (
                    settings.agent_permission_default != "full-access"
                    and settings.agent_permission_overrides.get(agent) == "full-access"
                )
            enabled.set_detail(self.detail(agent, settings))

    def detail(self, agent: str, settings: Settings) -> str:
        d = self.detected.get(agent)
        command = settings.agent_cmd_overrides.get(agent) or CATALOG[agent].command
        if d is None:
            return command
        if not d.get("path"):
            return f"{command}  {t('agents.not_on_path')}"
        parts = [command, d.get("version") or "", d["path"]]
        applied = (
            settings.agent_permission_overrides.get(agent) or settings.agent_permission_default
        )
        facts = [t("agents.permission.applied", permission=applied)]
        if "chat_kind" in d:  # v2.12: what it can do, as the catalog says
            facts.append(t(f"agents.chat.{d.get('chat_kind') or 'none'}"))
            hooks = d.get("hooks")
            if hooks == "per-run":
                facts.append(t("agents.hooks.per_run"))
            elif hooks == "managed":
                facts.append(t(f"agents.hooks.{d.get('hooks_state') or 'not_installed'}"))
            else:
                facts.append(t("agents.hooks.none"))
        return "  ".join(p for p in parts if p) + f"  ({', '.join(facts)})"

    def focus_entry(self, title: str) -> bool:
        return super().focus_entry(title)


class HooksRow(ChoiceRow):
    """One agent's status hooks, kept in its own config (agent.hooks.install / .remove). On means
    the agent is in settings managed_agent_hooks, so pepo repairs them when it starts."""

    def __init__(self, agent: str, name: str, *, ctx: SettingsContext, section: Any) -> None:
        self.agent = agent
        self.name_ = name
        self.section = section
        super().__init__(
            "managed_agent_hooks",
            t("agents.hooks.title", agent=name),
            [(t("agents.hooks.on"), "on"), (t("agents.hooks.off"), "off")],
            t("agents.hooks.description", agent=name),
            ctx=ctx,
        )

    def control(self) -> Any:
        return Choice(self.options, id=f"c-hooks-{self.agent}")

    def value_of(self, settings: Settings) -> str:
        return "on" if self.agent in settings.managed_agent_hooks else "off"

    def wire(self, value: str) -> Any:
        return value

    async def send(self, value: Any) -> None:
        method = "agent.hooks.install" if value == "on" else "agent.hooks.remove"
        try:
            res = await self.ctx.call(method, {"agent": self.agent})
            failed = res.get("detail") if res.get("state") == "error" else None
        except Exception as e:
            failed = getattr(e, "message", None) or str(e)
        if failed:
            self.notify(t("agents.hooks.failed", agent=self.name_, detail=failed))
        # the daemon wrote the setting itself; read both again so the row says what is true
        await self.ctx.load()
        if not self.section.detecting:
            self.section.run_worker(self.section.detect(), group="agents-detect", exclusive=True)


class PermissionRow(BelowChoiceRow):
    """Permissions: one option per line, as orca's menu lists them."""

    column = True

    def show(self, settings: Settings) -> None:
        super().show(settings)
        hint = (
            t("agents.permission.full_hint")
            if settings.agent_permission_default == "full-access"
            else ""
        )
        if settings.agent_permission_default == "own":
            hint = t("agents.permission.own_hint")
        line = self.query_one(".r-desc", Static)
        line.update(self.description + (f"\n{hint}" if hint else ""))


def make(ctx: SettingsContext) -> AgentsSection:
    return AgentsSection(ctx)


def search_entries() -> tuple[SearchEntry, ...]:
    kw = ("agent", "default", "command", "override", "install", "detected", "enable", "disable")
    entries = [
        SearchEntry(
            t("agents.surface.title"),
            t("agents.surface.description"),
            ("Chat UI", "terminal", "CLI"),
        ),
        SearchEntry(
            t("agents.default.title"), t("agents.default.description"), ("auto", "blank terminal")
        ),
        SearchEntry(
            t("agents.permissions.title"),
            t("agents.permissions.description"),
            (
                "permission",
                "permissions",
                "yolo",
                "manual",
                "full access",
                "approve for me",
                "skip",
                "checks",
            ),
        ),
        SearchEntry(
            t("agents.trust.title"),
            t("agents.trust.description"),
            ("trust", "folder", "worktree", "prompt", "hooks", "claude", "codex"),
        ),
    ]
    for agent, name in ALL_AGENTS:
        entries.append(SearchEntry(name, CATALOG[agent].command, (agent, CATALOG[agent].command)))
    return tuple(entries) + (SearchEntry(t("agents.title"), t("agents.description"), kw),)


def register() -> None:
    register_section(
        SectionSpec(
            "agents",
            "ai",
            t("agents.title"),
            t("agents.description"),
            order=10,
            factory=make,
            search=search_entries(),
        )
    )
