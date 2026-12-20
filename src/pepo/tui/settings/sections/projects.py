"""One settings page per project (PROJECTS group, docs/08 section 4): "General" (display name),
"Hooks" (Setup script, Archive script, When to run, command source) and "Worktrees" (Default
worktree base, Worktree location). Saved on the project record with project.update. orca:
repository/hooks/RepositoryHooksSection.tsx:150-260, RepositoryHookPolicySettings.tsx,
worktrees/RepositoryWorktreeDefaultsSection.tsx (tmp/orca/src/renderer/src/components/settings/).

The daemon honours them for NEW worktrees: workspace/service.py (worktree location), workspace/
hooks.py effective_script (local scripts, command source), and "When to run" in the New workspace
window (tui/screens/new_workspace.py: ask, run by default, skip by default).
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

from textual.app import ComposeResult

from pepo.contracts.models import Project
from pepo.tui.i18n import t
from pepo.tui.project_names import shown
from pepo.tui.settings import SearchEntry, SectionSpec, SettingsContext, register_provider
from pepo.tui.settings.fields import InfoLine, ScriptRow, TextRow
from pepo.tui.settings.rows import ChoiceRow, Group, SectionBody

log = logging.getLogger("pepo.tui.settings")

POLICIES = ("ask", "run-by-default", "skip-by-default")
SOURCES = ("committed-only", "local-only", "run-both")
HOOK_KEYS = ("setup_script", "archive_script", "setup_run_policy", "command_source")


def hooks_of(project: Project) -> dict[str, str]:
    h = project.hook_settings or {}
    return {
        "setup_script": h.get("setup_script") or "",
        "archive_script": h.get("archive_script") or "",
        "setup_run_policy": h.get("setup_run_policy") or "run-by-default",
        "command_source": h.get("command_source") or "committed-only",
    }


def view_of(project: Project, inherited: Any = None) -> SimpleNamespace:
    from .workspace import policy_view

    return SimpleNamespace(
        display_name=project.display_name or "",
        default_base=project.default_base or "",
        worktree_dir=project.worktree_dir or "",
        from_env={},
        **hooks_of(project),
        # v2.11 (docs/09): this project's cleanup rules, or the global ones it inherits
        **policy_view(project.cleanup_policy, inherited),
    )


def committed(project: Project) -> Any:
    """The checkout's pepo.yaml / orca.yaml hooks, or None."""
    from pepo.workspace.hooks import load_hooks

    return load_hooks(project.path)


class ProjectContext(SettingsContext):
    """The project as the flat "settings" the shared rows read; update() is project.update."""

    def __init__(self, host: Any, project: Project, inherited: Any = None) -> None:
        super().__init__(host)
        self.project = project
        self.inherited = inherited  # the global settings a project's cleanup rules start from
        self.settings = view_of(project, inherited)  # type: ignore[assignment]
        self.loaded = True

    def take_project(self, project: Project) -> None:
        self.project = project
        self.take(view_of(project, self.inherited))  # type: ignore[arg-type]

    def take(self, raw: Any) -> None:  # type: ignore[override]
        self.settings = raw
        self.loaded = True
        for cb in list(self._listeners):
            try:
                cb(raw)
            except Exception:
                log.exception("project page listener failed")

    async def update(self, changes: dict[str, Any], reset: list[str] | None = None) -> Any:
        from .workspace import RULE_OF, policy_change

        params: dict[str, Any] = {"project_id": self.project.id}
        hook = {k: v for k, v in changes.items() if k in HOOK_KEYS}
        rules = {k: v for k, v in changes.items() if k == "cleanup_mode" or k in RULE_OF}
        if rules:
            params["cleanup_policy"] = policy_change(
                self.project.cleanup_policy, self.inherited, rules
            )
        for key, value in changes.items():
            if key not in HOOK_KEYS and key not in rules:
                params[key] = value
        if hook:
            full = {**hooks_of(self.project), **hook}
            # a local script with no committed one to run beside it: run it (orca picks local-only
            # when a repo has a local script and no source set, hook-command-source-policy.ts:9-13)
            yaml = committed(self.project)
            for name in ("setup", "archive"):
                if (
                    f"{name}_script" in hook
                    and hook[f"{name}_script"].strip()
                    and full["command_source"] == "committed-only"
                    and not (yaml and yaml.script(name))
                ):
                    full["command_source"] = "local-only"
            params["hook_settings"] = full
        res = await self.call("project.update", params)
        self.take_project(Project.model_validate(res))
        return self.settings


class ClearableRow(TextRow):
    """Blank clears it (project.update takes "" for that)."""

    def wire(self, text: str) -> tuple[dict[str, Any], list[str]]:
        return {self.key: text.strip()}, []


class ProjectPage(SectionBody):
    def __init__(self, host_ctx: SettingsContext, project: Project, **kw: Any) -> None:
        self.pctx = ProjectContext(host_ctx.host, project, host_ctx.settings)
        super().__init__(
            self.pctx, shown(project), t("settings.project.description", path=project.path), **kw
        )
        self._off_project: Any = None

    @property
    def project(self) -> Project:
        return self.pctx.project

    def compose_rows(self) -> ComposeResult:
        ctx = self.pctx
        yield Group(t("settings.project.general"))
        yield ClearableRow(
            "display_name",
            t("settings.project.display_name"),
            t("settings.project.display_name.description"),
            ctx=ctx,
            placeholder=self.project.name,
            wide=True,
        )
        yield Group(t("settings.project.hooks"))
        yield InfoLine("", id="pj-yaml")
        yield ScriptRow(
            "setup_script",
            t("settings.project.setup"),
            t("settings.project.setup.description"),
            ctx=ctx,
        )
        yield ScriptRow(
            "archive_script",
            t("settings.project.archive"),
            t("settings.project.archive.description"),
            ctx=ctx,
        )
        yield ChoiceRow(
            "setup_run_policy",
            t("settings.project.when"),
            [(t(f"settings.project.when.{p}"), p) for p in POLICIES],
            t("settings.project.when.description"),
            ctx=ctx,
        )
        yield ChoiceRow(
            "command_source",
            t("settings.project.source"),
            [(t(f"settings.project.source.{s}"), s) for s in SOURCES],
            t("settings.project.source.description"),
            ctx=ctx,
        )
        yield InfoLine("", id="pj-note")
        yield Group(t("settings.project.worktrees"))
        yield ClearableRow(
            "default_base",
            t("settings.project.base"),
            t("settings.project.base.description"),
            ctx=ctx,
            placeholder="origin/main",
        )
        yield ClearableRow(
            "worktree_dir",
            t("settings.project.location"),
            t("settings.project.location.description"),
            ctx=ctx,
            placeholder=t("settings.project.location.default"),
            wide=True,
        )
        from .workspace import cleanup_rows

        yield from cleanup_rows(ctx)

    def on_mount(self) -> None:
        self._off_project = self.pctx.host.add_listener(["project.changed"], self._on_project)

    def on_unmount(self) -> None:
        if self._off_project:
            self._off_project()
            self._off_project = None

    def _on_project(self, topic: str, data: dict[str, Any]) -> None:
        raw = data.get("project") or {}
        if raw.get("id") == self.project.id and not data.get("removed"):
            self.pctx.take_project(Project.model_validate(raw))

    def show(self, settings: Any) -> None:
        yaml = committed(self.project)
        line = self.query_one("#pj-yaml", InfoLine)
        if yaml and (yaml.setup or yaml.archive):
            parts = [
                t(f"settings.project.yaml.{n}", file=yaml.file, script=first_line(s))
                for n, s in (("setup", yaml.setup), ("archive", yaml.archive))
                if s
            ]
            line.update("\n".join(parts))
        else:
            line.update(t("settings.project.yaml.none"))
        hooks = hooks_of(self.project)
        local = bool(hooks["setup_script"].strip() or hooks["archive_script"].strip())
        note = ""
        if local and hooks["command_source"] == "committed-only":
            note = t("settings.project.note.ignored")
        elif hooks["command_source"] == "local-only" and yaml and (yaml.setup or yaml.archive):
            note = t("settings.project.note.yaml_ignored", file=yaml.file)
        self.query_one("#pj-note", InfoLine).update(note)


def first_line(script: str) -> str:
    line = next((ln.strip() for ln in script.splitlines() if ln.strip()), "")
    return line if len(line) <= 60 else line[:57] + "..."


def entries(project: Project) -> tuple[SearchEntry, ...]:
    return (
        SearchEntry(
            t("settings.project.display_name"),
            t("settings.project.display_name.description"),
            ("name", "rename", "sidebar"),
        ),
        SearchEntry(
            t("settings.project.setup"),
            t("settings.project.setup.description"),
            ("setup", "script", "command", "hook", "pepo.yaml", "local"),
        ),
        SearchEntry(
            t("settings.project.archive"),
            t("settings.project.archive.description"),
            ("archive", "script", "command", "hook", "remove"),
        ),
        SearchEntry(
            t("settings.project.when"),
            t("settings.project.when.description"),
            ("setup run policy", "ask", "run by default", "skip by default"),
        ),
        SearchEntry(
            t("settings.project.source"),
            t("settings.project.source.description"),
            ("pepo.yaml", "local", "both", "committed"),
        ),
        SearchEntry(
            t("settings.project.base"),
            t("settings.project.base.description"),
            ("base branch", "ref", "origin", "main"),
        ),
        SearchEntry(
            t("settings.project.location"),
            t("settings.project.location.description"),
            ("directory", "folder", "worktree", "path"),
        ),
    )


def project_specs(ctx: SettingsContext) -> list[SectionSpec]:
    state = getattr(ctx.host, "state", None)
    if state is None:
        return []
    out: list[SectionSpec] = []
    for i, p in enumerate(state.sorted_projects()):
        out.append(
            SectionSpec(
                f"project-{p.id}",
                "projects",
                shown(p),
                t("settings.project.description", path=p.path),
                order=i,
                factory=lambda c, pid=p.id: ProjectPage(c, c.host.state.projects[pid]),
                search=entries(p),
            )
        )
    return out


def register() -> None:
    register_provider(project_specs)
