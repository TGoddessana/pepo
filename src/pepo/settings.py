"""User settings: PEPO_HOME/settings.json (contracts.paths.PepoPaths.settings), read on each use
so an edit applies without a daemon restart. A missing, unreadable or non-object file counts as
empty, so every setting keeps its default."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, get_args

from pepo.contracts import paths as P
from pepo.contracts.paths import PepoPaths
from pepo.contracts.rpc import OrchestrationSettings, Settings, WorkerPermission

log = logging.getLogger("pepo.settings")


def load_settings(paths: PepoPaths) -> dict[str, Any]:
    try:
        data = json.loads(paths.settings.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.warning("ignoring %s: %s", paths.settings, e)
        return {}
    return data if isinstance(data, dict) else {}


def setting_enabled(paths: PepoPaths, key: str) -> bool:
    """A default-on switch: only an explicit `false` turns it off (orca:
    tmp/orca/src/shared/agent-launch/permissions/agent-workspace-trust-decision.ts:18-23)."""
    return load_settings(paths).get(key) is not False


def orchestration_settings(paths: PepoPaths) -> OrchestrationSettings:
    """docs/07 section 5. coordinator_approvals is off by default: only an explicit `true` turns
    it on, so a broken value never lets an agent approve (setting_enabled would)."""
    data = load_settings(paths)
    permission = data.get(P.SETTING_WORKER_PERMISSION)
    return OrchestrationSettings(
        # a value pepo does not know asks, never grants more than the user wrote; so does a file
        # that cannot be read (v2.9, docs/08 s5)
        worker_permission="ask"
        if settings_unreadable(paths)
        else "full-access"
        if permission is None
        else permission
        if permission in get_args(WorkerPermission)
        else "ask",
        coordinator_approvals=data.get(P.SETTING_COORDINATOR_APPROVALS) is True,
        worker_auto_close=data.get(P.SETTING_WORKER_AUTO_CLOSE) is not False,
        resume_work_on_restart=data.get(P.SETTING_RESUME_WORK_ON_RESTART) is not False,
    )


# v2.9: a variable that is set wins over the file (docs/08 section 4); key -> variable
ENV_OVERRIDES = {
    "default_agent": "PEPO_DEFAULT_AGENT",
    "workspace_dir": "PEPO_WORKSPACES",
    "glyphs": "PEPO_GLYPHS",
    "notifications": "PEPO_NO_NOTIFY",
}


def workspaces_pinned(paths: PepoPaths) -> bool:
    """PEPO_WORKSPACES is set, or the paths were built with another folder (tests, a launcher
    that passes one on): then the workspace_dir setting does not apply."""
    return bool(os.environ.get(ENV_OVERRIDES["workspace_dir"])) or paths.workspaces != (
        Path.home() / "pepo" / "workspaces"
    )


def workspaces_root(paths: PepoPaths) -> Path:
    """The folder new worktrees go under: PEPO_WORKSPACES wins over settings.json's workspace_dir
    (docs/08 section 4), which wins over ~/pepo/workspaces."""
    if not workspaces_pinned(paths):
        chosen = load_settings(paths).get("workspace_dir")
        if isinstance(chosen, str) and chosen.strip():
            return Path(chosen.strip()).expanduser()
    return paths.workspaces


def nest_workspaces(paths: PepoPaths) -> bool:
    """One folder per project inside the workspace folder (default on; only `false` turns it
    off). orca: nestWorkspaces, tmp/orca/src/main/ipc/worktrees/paths/worktree-logic.ts:50-62."""
    return load_settings(paths).get("nest_workspaces") is not False


def settings_unreadable(paths: PepoPaths) -> bool:
    """settings.json exists but is not a JSON object (a typo while editing it by hand)."""
    try:
        data = json.loads(paths.settings.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return not isinstance(data, dict)


PERMISSION_KEYS = ("agent_permission_default", "agent_permission_overrides")


def read_settings(paths: PepoPaths) -> Settings:
    """v2.9. Every setting with its default filled in. A value of the wrong type falls back to its
    default alone (one bad key never resets the others); orchestration keys keep their own rules
    (orchestration_settings: an unknown worker_permission asks, approvals need an explicit true).

    Permissions fail closed: a file that cannot be read, or a permission value pepo does not know,
    asks instead of the Full access default (the default is for a person who chose nothing)."""
    data = load_settings(paths)
    broken = settings_unreadable(paths)
    fields: dict[str, Any] = {}
    for key in Settings.model_fields:
        if key in OrchestrationSettings.model_fields or key == "from_env" or key not in data:
            continue
        if key in PERMISSION_KEYS:
            continue
        try:
            Settings.model_validate({key: data[key]})
        except ValueError:
            log.warning("ignoring %s in %s: %r", key, paths.settings, data[key])
            continue
        fields[key] = data[key]
    known = get_args(WorkerPermission)
    if "agent_permission_default" in data:
        raw = data["agent_permission_default"]
        fields["agent_permission_default"] = raw if raw in known else "ask"
    overrides = data.get("agent_permission_overrides")
    if isinstance(overrides, dict):
        fields["agent_permission_overrides"] = {
            str(k): (v if v in known else "ask") for k, v in overrides.items()
        }
    settings = Settings.model_validate({**orchestration_settings(paths).model_dump(), **fields})
    if broken:
        settings.agent_permission_default = "ask"
        settings.worker_permission = "ask"
    settings.from_env = {k: v for k, v in ENV_OVERRIDES.items() if os.environ.get(v)}
    return settings


def update_settings(
    paths: PepoPaths, changes: dict[str, Any], reset: list[str] | None = None
) -> None:
    """Write `changes` into settings.json, keeping every other key. Refuses (ValueError) a file it
    cannot parse instead of replacing what the user wrote."""
    current: Any = {}
    if paths.settings.exists():
        current = json.loads(paths.settings.read_text(encoding="utf-8-sig"))
        if not isinstance(current, dict):
            raise ValueError(f"{paths.settings} is not a JSON object")
    target = os.path.realpath(paths.settings)  # keep a symlinked settings file a symlink
    tmp = f"{target}.tmp"
    merged = {**current, **changes}
    for key in reset or []:  # v2.9: back to the default
        merged.pop(key, None)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(merged, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, target)


def normalize_onboarding(paths: PepoPaths, conn: Any) -> bool:
    """Daemon start (docs/08 section 7): settings.json without an "onboarding" key and a database
    that already has a project or a bot belongs to someone who used pepo before onboarding existed:
    mark it completed so it does not show (orca: normalizeLoadedOnboardingState, "Existing files
    without onboarding state belong to upgrade users",
    tmp/orca/src/main/persistence/applying-settings/onboarding-normalization.ts:222-233).
    last_completed_step stays -1: the checklist row in the sidebar keeps showing for them.
    A fresh PEPO_HOME has neither, so the first start shows onboarding. True when it wrote."""
    from pepo.contracts.ids import now_ms
    from pepo.contracts.rpc import OnboardingState

    if "onboarding" in load_settings(paths):
        return False
    try:
        used = any(
            conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None
            for table in ("projects", "bots")
        )
    except Exception:
        log.warning("could not tell whether pepo was used before", exc_info=True)
        return False
    if not used:
        return False
    state = OnboardingState(closed_at=now_ms(), outcome="completed")
    update_settings(paths, {"onboarding": state.model_dump(mode="json")})
    return True
