"""New workspace modal: project, name, agent, memo, branch, base -> worktree.create, then
agent.launch (orca's new-workspace flow: tmp/orca/src/renderer/src/components/new-workspace/,
fields cut down to what the P1 contract has)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Select, Static

from pepo.contracts.models import Project
from pepo.tui.agent_choices import AgentChoices
from pepo.tui.i18n import t
from pepo.tui.project_names import asks_about_setup
from pepo.tui.project_names import shown as project_title

AGENTS = ["claude", "codex"]
NO_AGENT = "-"


@dataclass
class NewWorkspace:
    project_id: str
    name: str
    agent: str | None
    comment: str | None
    branch: str | None
    base: str | None
    # None: the project's setup policy decides (Settings > Projects > "When to run")
    run_setup: bool | None = None


Submit = Callable[[NewWorkspace], Awaitable[str]]  # returns the new worktree id


class NewWorkspaceScreen(ModalScreen[str | None]):
    DEFAULT_CSS = """
    NewWorkspaceScreen { align: center middle; background: $background 60%; }
    NewWorkspaceScreen > Vertical {
        width: 72; max-width: 95%; height: auto; background: $pane-panel; padding: 1 2;
    }
    NewWorkspaceScreen .nw-title { text-style: bold; height: 1; margin-bottom: 1; }
    NewWorkspaceScreen .nw-label { color: $section-label; text-style: bold; height: 1;
        margin-top: 1; }
    NewWorkspaceScreen Input { border: none; background: $pane-bar; height: 1; padding: 0 1; }
    NewWorkspaceScreen Input:focus { border: none; background: $pane-row-focus; }
    NewWorkspaceScreen Select { height: 1; }
    NewWorkspaceScreen SelectCurrent { border: none; background: $pane-bar; height: 1;
        padding: 0 1; }
    NewWorkspaceScreen Select:focus > SelectCurrent { border: none; background: $pane-row-focus; }
    NewWorkspaceScreen .nw-error { color: $status-failed; height: auto; margin-top: 1; }
    NewWorkspaceScreen .nw-hint { color: $text-muted; height: 1; margin-top: 1; }
    """
    BINDINGS = [
        Binding("escape", "cancel", show=False),
        Binding("ctrl+s", "create", show=False, priority=True),
    ]

    def __init__(
        self,
        projects: list[Project],
        submit: Submit,
        project_id: str | None = None,
        choices: Callable[[], Awaitable[AgentChoices]] | None = None,
    ) -> None:
        """choices: the agents found and the default (agent_choices.load); asked when it opens."""
        super().__init__()
        self.projects = projects
        self.submit = submit
        self.choices = choices
        self.project_id = project_id or (projects[0].id if projects else None)
        self.busy = False

    def compose(self) -> ComposeResult:
        base = next((p.default_base for p in self.projects if p.id == self.project_id), None)
        with Vertical():
            yield Static(t("modal.new_workspace"), classes="nw-title")
            yield Static(t("modal.project").upper(), classes="nw-label")
            yield Select(
                [(project_title(p), p.id) for p in self.projects],
                value=self.project_id if self.project_id else Select.NULL,
                allow_blank=not self.projects,
                id="nw-project",
            )
            yield Static(t("modal.name").upper(), classes="nw-label")
            yield Input(placeholder="fix/rounding", id="nw-name")
            yield Static(t("modal.agent").upper(), classes="nw-label")
            yield Select(
                [(a, a) for a in AGENTS] + [(t("modal.agent_none"), NO_AGENT)],
                value=AGENTS[0],
                allow_blank=False,
                id="nw-agent",
            )
            yield Static(t("modal.comment").upper(), classes="nw-label")
            yield Input(id="nw-comment")
            yield Static(t("modal.setup_script").upper(), classes="nw-label", id="nw-setup-label")
            yield Select(
                [(t("modal.setup_run"), "run"), (t("modal.setup_skip"), "skip")],
                value="run",
                allow_blank=False,
                id="nw-setup",
            )
            yield Static(t("modal.branch").upper(), classes="nw-label")
            yield Input(placeholder=t("modal.branch_hint"), id="nw-branch")
            yield Static(t("modal.base").upper(), classes="nw-label")
            yield Input(placeholder=t("modal.base_hint", base=base or "HEAD"), id="nw-base")
            yield Static("", classes="nw-error", id="nw-error")
            yield Static(
                f"Enter  {t('modal.create')}    Esc  {t('modal.cancel')}", classes="nw-hint"
            )

    def on_mount(self) -> None:
        self.query_one("#nw-name", Input).focus()
        self._sync_setup()
        if self.choices is not None:
            self.run_worker(self._load_agents(), group="nw-agents", exclusive=True)

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "nw-project":
            self._sync_setup()

    def _asks(self) -> bool:
        """The chosen project's "When to run" is "Ask every time" and it has a setup script."""
        proj = self.query_one("#nw-project", Select).value
        project = next((p for p in self.projects if p.id == proj), None)
        return project is not None and asks_about_setup(project)

    def _sync_setup(self) -> None:
        shown = self._asks()
        self.query_one("#nw-setup", Select).display = shown
        self.query_one("#nw-setup-label").display = shown

    async def _load_agents(self) -> None:
        """Settings > Agents: the agents found, and "Default agent" picked (Blank Terminal: none)."""
        assert self.choices is not None
        found = await self.choices()
        picker = self.query_one("#nw-agent", Select)
        picked = found.pick(blank_ok=True)
        picker.set_options([(n, a) for a, n in found.agents] + [(t("modal.agent_none"), NO_AGENT)])
        picker.value = NO_AGENT if picked in (None, "blank") else picked

    def _value(self, wid: str) -> str:
        return self.query_one(f"#{wid}", Input).value.strip()

    def collect(self) -> NewWorkspace | str:
        """The form as a request, or an error message."""
        proj = self.query_one("#nw-project", Select).value
        if not isinstance(proj, str):
            return t("modal.project_required")
        name = self._value("nw-name")
        if not name:
            return t("modal.name_required")
        agent = self.query_one("#nw-agent", Select).value
        return NewWorkspace(
            project_id=proj,
            name=name,
            agent=None if agent == NO_AGENT or not isinstance(agent, str) else agent,
            comment=self._value("nw-comment") or None,
            branch=self._value("nw-branch") or None,
            base=self._value("nw-base") or None,
            run_setup=(self.query_one("#nw-setup", Select).value == "run")
            if self._asks()
            else None,
        )

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        await self.action_create()

    async def action_create(self) -> None:
        if self.busy:
            return
        req = self.collect()
        err = self.query_one("#nw-error", Static)
        if isinstance(req, str):
            err.update(req)
            return
        self.busy = True
        try:
            wt_id = await self.submit(req)
        except Exception as e:
            err.update(t("modal.failed", error=getattr(e, "message", None) or str(e)))
            self.busy = False
            return
        self.dismiss(wt_id)

    def action_cancel(self) -> None:
        self.dismiss(None)
