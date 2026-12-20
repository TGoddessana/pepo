"""Git & Source Control, Workspace Cleanup and Workspace Board (docs/09).

orca: tmp/orca/src/renderer/src/components/settings/source-control/GitPane.tsx:65-118,
AutoRenameBranchFromWorkSetting.tsx, KeepLocalMainUpToDateSetting.tsx (the Git rows),
settings/workspace-cleanup/WorkspaceCleanupSettingsPane.tsx with
workspace-cleanup-rule-rows.tsx and workspace-cleanup-manual-section.tsx (rules, Run rules
now), sidebar/workspace-board/surface/WorkspaceKanbanSettingsMenu.tsx:86-112 (board sync).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from textual.widget import Widget

from pepo.tui.i18n import t
from pepo.tui.screens.forms import FormButton
from pepo.tui.settings import SearchEntry, SectionSpec, register_section
from pepo.tui.settings.fields import ActionRow, InfoLine, TextRow
from pepo.tui.settings.rows import ChoiceRow, Group, SectionBody, SettingRow, ToggleRow

GIT = ("commit_prompt", "pr_prompt", "branch_prompt")
ACTIONS = ("commit", "pr", "branch")
CLEANUP = (
    "cleanup_bots",
    "cleanup_merged",
    "cleanup_unchanged",
    "cleanup_days",
    "cleanup_inactive",
    "cleanup_inactive_days",
    "cleanup_inactive_action",
    "cleanup_automations",
    "cleanup_workers",
    "cleanup_keep_ignored",
)
Options = Callable[[Any], Awaitable[list[tuple[str, str]]]]


class PickRow(SettingRow):
    """A setting chosen from a list too long for one line (agents, models): the button shows
    the current value and opens the list."""

    def __init__(
        self, key: str, title: str, options: Options, description: str = "", *, ctx: Any, **kw: Any
    ) -> None:
        super().__init__(key, title, description, ctx=ctx, **kw)
        self.options = options

    def control(self) -> Widget | None:
        return FormButton("", id=f"p-{self.key}")

    def value_of(self, settings: Any) -> str:
        return str(getattr(settings, self.key) or "")

    def show(self, settings: Any) -> None:
        super().show(settings)
        value = self.value_of(settings)
        self.query_one(FormButton).set_label(value or t("p4.pick_default"))

    def on_form_button_pressed(self, event: FormButton.Pressed) -> None:
        event.stop()
        self.run_worker(self.pick(), group=f"pick-{self.key}")

    async def pick(self) -> None:
        from pepo.tui.screens.source import _Dialog

        try:
            options = await self.options(self.ctx.settings)
        except Exception as e:
            self.say(e)
            return
        self.say(None)

        def chosen(value: str | None) -> None:
            if value is not None:
                self.run_worker(self.store(value), group=f"set-{self.key}")

        self.app.push_screen(
            _Dialog(self.title, [(value, label) for label, value in options]), chosen
        )

    async def store(self, value: str) -> None:
        try:
            await self.ctx.update({self.key: value} if value else {}, [] if value else [self.key])
        except Exception as e:
            self.say(e)
            self.ctx.take(self.ctx.settings)
            return
        self.say(None)


class GitSection(SectionBody):
    def agents(self, blank: str) -> Options:
        async def options(settings: Any) -> list[tuple[str, str]]:
            found = (await self.ctx.call("workspace.assist", {"action": "agents"}))["agents"]
            rows = [(blank, "")]
            for agent in found:
                mark = "  " + t("p4.agent_disabled") if agent["disabled"] else ""
                mark += "  " + t("p4.agent_naming_only") if agent["naming_only"] else ""
                rows.append((f"{agent['label']}  ({agent['id']}){mark}", agent["id"]))
            return rows

        return options

    def models(self, agent_key: str) -> Options:
        async def options(settings: Any) -> list[tuple[str, str]]:
            agent = getattr(settings, agent_key) or settings.source_agent
            if agent in (None, "", "auto"):
                agent = settings.default_agent or "claude"
            if agent in ("custom", "blank"):
                return [(t("p4.pick_default"), "")]  # a custom command names its own model
            # asks the agent itself for its models (orca "model discovery"); its built-in
            # list stands when it does not answer
            found = await self.ctx.call("workspace.assist", {"action": "models", "agent": agent})
            self.last_models = found
            rows = [(t("p4.pick_default"), "")]
            for model in found["models"]:
                thinking = "  " + " ".join(model["thinking"]) if model["thinking"] else ""
                rows.append((f"{model['label']}  ({model['id']}){thinking}", model["id"]))
            return rows

        return options

    async def thinking(self, settings: Any) -> list[tuple[str, str]]:
        levels = ["low", "medium", "high", "xhigh", "max", "off"]
        return [(t("p4.pick_default"), ""), *((level, level) for level in levels)]

    def compose_rows(self):
        ctx = self.ctx
        yield ChoiceRow(
            "branch_prefix",
            t("p4.branch_prefix"),
            [(t("p4.username"), "git-username"), (t("p4.custom"), "custom"), (t("p4.off"), "none")],
            ctx=ctx,
        )
        yield TextRow("branch_prefix_custom", t("p4.branch_prefix_custom"), ctx=ctx)
        yield ToggleRow(
            "auto_rename_branch",
            t("p4.auto_rename_branch"),
            t("p4.auto_rename_branch_desc"),
            ctx=ctx,
        )
        yield ToggleRow(
            "refresh_local_base",
            t("p4.refresh_local_base"),
            t("p4.refresh_local_base_desc"),
            ctx=ctx,
        )
        yield ChoiceRow(
            "source_order",
            t("p4.source_order"),
            [(t("p4.changes"), "changes-first"), (t("p4.staged"), "staged-first")],
            ctx=ctx,
        )
        yield ToggleRow("compare_upstream", t("p4.compare_upstream"), ctx=ctx)
        yield Group(t("p4.generation"))
        yield PickRow(
            "source_agent",
            t("p4.provider"),
            self.agents(t("p4.auto")),
            t("p4.provider_desc"),
            ctx=ctx,
        )
        yield PickRow(
            "source_model",
            t("p4.source_model"),
            self.models("source_agent"),
            t("p4.model_desc"),
            ctx=ctx,
        )
        yield PickRow("source_thinking", t("p4.source_thinking"), self.thinking, ctx=ctx)
        yield TextRow(
            "source_args", t("p4.source_args"), t("p4.source_args_desc"), ctx=ctx, wide=True
        )
        yield TextRow(
            "source_custom_command",
            t("p4.source_custom_command"),
            t("p4.source_custom_command_desc"),
            ctx=ctx,
            wide=True,
            placeholder="llm -m local {prompt}",
        )
        for action in ACTIONS:
            yield Group(t(f"p4.action_{action}"))
            yield PickRow(
                f"{action}_agent", t("p4.action_agent"), self.agents(t("p4.same_as_above")), ctx=ctx
            )
            yield PickRow(
                f"{action}_model", t("p4.action_model"), self.models(f"{action}_agent"), ctx=ctx
            )
            yield TextRow(f"{action}_prompt", t(f"p4.{action}_prompt"), ctx=ctx, wide=True)
        yield Group(t("p4.pr_creation"))
        for key in (
            "pr_draft_default",
            "pr_use_template",
            "pr_generate_on_open",
            "pr_open_after_create",
        ):
            yield ToggleRow(key, t("p4." + key), ctx=ctx)


class CleanupSection(SectionBody):
    def compose_rows(self):
        ctx = self.ctx
        yield Group(t("p4.cleanup_auto"))
        for key in CLEANUP:
            if key == "cleanup_keep_ignored":
                yield Group(t("p4.cleanup_protection"))
            if key == "cleanup_inactive_action":
                yield ChoiceRow(
                    key,
                    t("p4." + key),
                    [(t("p4.action_archive"), "archive"), (t("p4.action_delete"), "delete")],
                    t("p4.cleanup_inactive_action_desc"),
                    ctx=ctx,
                )
                continue
            row = TextRow if key.endswith("_days") else ToggleRow
            yield row(key, t("p4." + key), ctx=ctx)
        yield Group(t("p4.cleanup_manual"))
        yield ActionRow(
            t("p4.run_now"),
            t("p4.run_now_desc"),
            [("preview", t("p4.preview")), ("run", t("p4.run_now"))],
            ctx=ctx,
            on_press=self.run_now,
            id="cleanup-run",
        )
        yield InfoLine("", id="cleanup-last")

    async def run_now(self, name: str) -> None:
        line = self.query_one("#cleanup-last", InfoLine)
        if name == "preview":
            # orca "Preview matches": what the rules would do right now, nothing is touched
            rows = (await self.ctx.call("workspace.board", {"action": "preview"}))["rows"]
            counts = {
                k: sum(r["outcome"] == k for r in rows) for k in ("removed", "archived", "kept")
            }
            names = ", ".join(r["name"] for r in rows if r["outcome"] != "kept")
            line.update(t("p4.preview_done", **counts) + (f"\n{names}" if names else ""))
            return
        report = await self.ctx.call("workspace.board", {"action": "run"})
        line.update(t("p4.run_done", **report["counts"]))


class BoardSection(SectionBody):
    def compose_rows(self):
        yield ToggleRow(
            "board_sync_task_status",
            t("p4.board_sync_task_status"),
            t("p4.board_sync_task_status_desc"),
            ctx=self.ctx,
        )


def register():
    git_fields = (
        "provider",
        "branch_prefix",
        "branch_prefix_custom",
        "auto_rename_branch",
        "refresh_local_base",
        "compare_upstream",
        "source_order",
        "source_model",
        "source_thinking",
        "source_args",
        "source_custom_command",
        *GIT,
        "pr_draft_default",
        "pr_use_template",
        "pr_generate_on_open",
        "pr_open_after_create",
    )
    for section, group, name, order, view, fields in [
        ("workspace-cleanup", "setup", "cleanup", 15, CleanupSection, (*CLEANUP, "run_now")),
        (
            "workspace-board",
            "setup",
            "board_section",
            16,
            BoardSection,
            ("board_sync_task_status",),
        ),
        ("git", "workflows", "git", 30, GitSection, git_fields),
    ]:
        title, desc = t("p4." + name), t("p4." + name + "_desc")
        register_section(
            SectionSpec(
                section,
                group,
                title,
                desc,
                order=order,
                factory=lambda ctx, v=view, a=title, b=desc: v(ctx, a, b),
                search=tuple(SearchEntry(t("p4." + key), "", (name, key)) for key in fields),
            )
        )


def cleanup_rows(ctx: Any):
    """The Cleanup group of a project page: follow the global rules, turn cleanup off for this
    project, or keep rules of its own (orca RepoWorkspaceCleanupPolicy)."""
    yield Group(t("p4.project_cleanup"))
    yield ChoiceRow(
        "cleanup_mode",
        t("p4.project_cleanup_mode"),
        [
            (t("p4.policy_inherit"), "inherit"),
            (t("p4.policy_off"), "off"),
            (t("p4.policy_custom"), "custom"),
        ],
        t("p4.project_cleanup_mode_desc"),
        ctx=ctx,
    )
    for key in CLEANUP:
        if key == "cleanup_inactive_action":
            yield ChoiceRow(
                key,
                t("p4." + key),
                [(t("p4.action_archive"), "archive"), (t("p4.action_delete"), "delete")],
                ctx=ctx,
                classes="pj-rule",
            )
            continue
        row = TextRow if key.endswith("_days") else ToggleRow
        yield row(key, t("p4." + key), ctx=ctx, classes="pj-rule")


# settings key of a global rule -> its name inside a project's custom rules
RULE_OF = {
    "cleanup_bots": "bots",
    "cleanup_merged": "merged",
    "cleanup_unchanged": "unchanged",
    "cleanup_days": "unchanged_days",
    "cleanup_inactive": "inactive",
    "cleanup_inactive_days": "inactive_days",
    "cleanup_inactive_action": "inactive_action",
    "cleanup_automations": "automations",
    "cleanup_workers": "workers",
    "cleanup_keep_ignored": "keep_ignored",
}


def policy_view(policy: dict[str, Any] | None, inherited: Any) -> dict[str, Any]:
    """A project's policy as the flat keys the rows read. With no custom rules the rows show
    what is inherited, which is also what "Custom" starts from (orca seeds it the same way)."""
    mode = (policy or {}).get("mode", "inherit")
    rules = (policy or {}).get("rules") or {}
    view: dict[str, Any] = {"cleanup_mode": mode}
    for key, name in RULE_OF.items():
        view[key] = (
            rules.get(name, getattr(inherited, key, None))
            if mode == "custom"
            else getattr(inherited, key, None)
        )
    return view


def policy_change(policy: dict[str, Any] | None, inherited: Any, changes: dict[str, Any]) -> dict:
    """The cleanup_policy to send for a change made on a project page."""
    current = policy_view(policy, inherited)
    current.update(changes)
    mode = current["cleanup_mode"]
    if changes.keys() - {"cleanup_mode"}:
        mode = "custom"  # editing a rule makes the project's rules its own
    if mode != "custom":
        return {"mode": mode}
    rules = {name: current[key] for key, name in RULE_OF.items() if current[key] is not None}
    for name in ("unchanged_days", "inactive_days"):
        if name in rules:
            rules[name] = int(rules[name])
    return {"mode": "custom", "rules": rules}
