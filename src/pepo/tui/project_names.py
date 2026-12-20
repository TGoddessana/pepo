"""The name a project shows in the TUI: the display name set in Settings > Projects, else its name
(docs/08 section 4, "Projects"). orca: repo.displayName."""

from __future__ import annotations

from pepo.contracts.models import Project


def shown(project: Project) -> str:
    return project.display_name or project.name


def setup_policy(project: Project) -> str:
    """ "ask", "run-by-default" or "skip-by-default" (orca setupRunPolicy, default run)."""
    policy = (project.hook_settings or {}).get("setup_run_policy")
    return policy if policy in ("ask", "skip-by-default") else "run-by-default"


def has_setup_script(project: Project) -> bool:
    """A setup script the project would run: its own, or the checkout's pepo.yaml / orca.yaml."""
    from pepo.workspace.hooks import effective_script, load_hooks

    return bool(effective_script("setup", load_hooks(project.path), project.hook_settings)[0])


def asks_about_setup(project: Project) -> bool:
    return setup_policy(project) == "ask" and has_setup_script(project)
