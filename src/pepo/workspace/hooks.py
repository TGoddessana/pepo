"""orca.yaml / pepo.yaml repository hooks: `scripts.setup` after a worktree is created and
`scripts.archive` before one is removed.

File: `pepo.yaml` if the checkout has one, else `orca.yaml` (orca reads only orca.yaml:
tmp/orca/src/main/workspace-hooks/hooks.ts:106-121). Read from the worktree's own checkout, as orca
does, so a branch can change its hooks (hooks.ts:136-141).

Schema (orca: tmp/orca/src/shared/workspace-setup/orca-yaml-hook-types.ts:15-31):

    scripts:
      setup: |        # runs after the worktree is created
        pnpm install
      archive: |      # runs before the worktree is removed
        docker compose down

Only setup and archive are run by pepo today; the other keys are parsed and kept for later.
Scripts run with bash in the worktree directory, output goes to a log file, there is a time limit
(orca: 120 s, hooks.ts:28) and the process group is killed on timeout (SIGTERM, then SIGKILL after
2 s, hooks.ts:59 and 300-318). A timed-out hook is a failure even if it exits 0 (hooks.ts:33-41).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from pepo.contracts.ids import now_ms
from pepo.contracts.paths import ENV_WORKTREE_ID

HOOK_FILES = ("pepo.yaml", "orca.yaml")
HOOK_TIMEOUT = 120.0  # orca: tmp/orca/src/main/workspace-hooks/hooks.ts:28
SIGTERM_GRACE = 2.0  # orca: hooks.ts:59
MAX_FILE_BYTES = 256 * 1024  # orca: tmp/orca/src/shared/workspace-setup/orca-yaml-file-limit.ts:3
MAX_FIELD_BYTES = 64 * 1024  # orca-yaml-file-limit.ts:5
TAIL_BYTES = 4096

HookName = Literal["setup", "archive"]
HookStatus = Literal["ok", "failed", "timeout", "skipped", "none", "running"]


@dataclass
class RepoHooks:
    file: str  # which file was read
    setup: str | None = None
    archive: str | None = None
    initialize: str | None = None
    refresh: str | None = None
    setup_agent_startup_policy: str | None = None  # "start-immediately" | "wait-for-setup"
    raw: dict[str, Any] = field(default_factory=dict)

    def script(self, name: str) -> str | None:
        return getattr(self, name, None)


def _trimmed(value: Any) -> str | None:
    # orca: tmp/orca/src/shared/workspace-setup/orca-yaml.ts:24-30
    if not isinstance(value, str) or len(value.encode()) > MAX_FIELD_BYTES:
        return None
    return value.strip() or None


def parse_hooks(text: str, file: str = "orca.yaml") -> RepoHooks | None:
    """Parse orca.yaml text. Invalid YAML or a non-mapping root counts as no hooks (orca too)."""
    if len(text.encode()) > MAX_FILE_BYTES:
        return None
    try:
        root = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if not isinstance(root, dict):
        return None
    scripts = root.get("scripts") if isinstance(root.get("scripts"), dict) else {}
    policy = root.get("setupAgentStartupPolicy")
    return RepoHooks(
        file=file,
        setup=_trimmed(scripts.get("setup")),
        archive=_trimmed(scripts.get("archive")),
        initialize=_trimmed(scripts.get("initialize")),
        refresh=_trimmed(scripts.get("refresh")),
        setup_agent_startup_policy=(
            policy if policy in ("start-immediately", "wait-for-setup") else None
        ),
        raw=root,
    )


def hooks_file(checkout: str | Path) -> Path | None:
    for name in HOOK_FILES:
        p = Path(checkout) / name
        if p.is_file():
            return p
    return None


def load_hooks(checkout: str | Path) -> RepoHooks | None:
    p = hooks_file(checkout)
    if p is None:
        return None
    try:
        return parse_hooks(p.read_text(encoding="utf-8"), p.name)
    except OSError:
        return None


def effective_script(
    name: HookName, committed: RepoHooks | None, local: dict[str, Any] | None
) -> tuple[str | None, str | None]:
    """The script a hook runs and where it comes from: (script, file label).

    `local` is the project's hook_settings (rpc.ProjectHookSettings as a dict: setup_script,
    archive_script, command_source). committed-only runs the checkout's pepo.yaml / orca.yaml
    script, local-only the project's own, run-both the committed one and then the local one (the
    local one alone when the checkout has none). orca: tmp/orca/src/shared/workspace-setup/hooks/
    orca-hook-setup-config.ts:60-90 (setup), hook-command-source-policy.ts:3-16.
    """
    committed_script = committed.script(name) if committed else None
    local_script = ((local or {}).get(f"{name}_script") or "").strip() or None
    source = (local or {}).get("command_source", "committed-only")
    if source == "local-only":
        return local_script, "local settings" if local_script else None
    if source == "run-both" and local_script:
        if committed_script and committed:
            return f"{committed_script}\n\n{local_script}", f"{committed.file} + local settings"
        return local_script, "local settings"
    return committed_script, committed.file if committed_script and committed else None


def hook_env(
    *, root_path: str, worktree_path: str, worktree_id: str | None, name: str | None = None
) -> dict[str, str]:
    """Variables a hook sees, named as orca names them, plus PEPO_ twins.

    orca: tmp/orca/src/main/workspace-hooks/setup-hook-env-vars.ts:23-46
    """
    ws_name = name or Path(worktree_path).name
    env = {
        "ORCA_ROOT_PATH": root_path,
        "ORCA_WORKTREE_PATH": worktree_path,
        "ORCA_WORKSPACE_NAME": ws_name,
        # Imported Conductor scripts read these names (orca keeps them too).
        "CONDUCTOR_ROOT_PATH": root_path,
        "CONDUCTOR_WORKSPACE_PATH": worktree_path,
        "CONDUCTOR_WORKSPACE_NAME": ws_name,
        "GHOSTX_ROOT_PATH": root_path,
        "PEPO_ROOT_PATH": root_path,
        "PEPO_WORKTREE_PATH": worktree_path,
        "PEPO_WORKSPACE_NAME": ws_name,
        # Unattended: never wait on a git credential prompt (orca hooks.ts:268).
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
    }
    if worktree_id:
        env["ORCA_WORKSPACE_ID"] = worktree_id
        env["ORCA_WORKTREE_ID"] = worktree_id
        env[ENV_WORKTREE_ID] = worktree_id
    return env


@dataclass
class HookResult:
    hook: str
    status: HookStatus
    file: str | None = None
    exit_code: int | None = None
    log_path: str | None = None
    started_at: int | None = None
    duration_ms: int | None = None
    output_tail: str | None = None  # last few KB of the log, for error messages
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status in ("ok", "none", "skipped")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _shell() -> str:
    # orca: hooks.ts:96-104 (/bin/bash where it exists, else bash from PATH)
    return "/bin/bash" if os.path.exists("/bin/bash") else (shutil.which("bash") or "sh")


def _kill_group(proc: asyncio.subprocess.Process, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _tail(path: Path) -> str:
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - TAIL_BYTES))
            return f.read().decode("utf-8", "replace").strip()
    except OSError:
        return ""


async def run_hook(
    hook: HookName,
    script: str,
    *,
    cwd: str | Path,
    env: dict[str, str],
    log_path: Path,
    timeout: float = HOOK_TIMEOUT,
    file: str | None = None,
) -> HookResult:
    """Run one hook script with bash in cwd. Never raises: a failure is a HookResult."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    started = now_ms()
    t0 = time.monotonic()
    full_env = {**os.environ, **env}
    with log_path.open("wb") as log:
        header = f"# pepo {hook} hook ({file or 'hooks'}) in {cwd}\n# {script!r}\n"
        log.write(header.encode())
        log.flush()
        try:
            proc = await asyncio.create_subprocess_exec(
                _shell(),
                "-c",
                script,
                cwd=str(cwd),
                env=full_env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=log,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,  # own process group, so a timeout kills descendants
            )
        except OSError as e:
            return HookResult(
                hook=hook,
                status="failed",
                file=file,
                log_path=str(log_path),
                started_at=started,
                duration_ms=int((time.monotonic() - t0) * 1000),
                error=str(e),
            )
        timed_out = False
        try:
            code = await asyncio.wait_for(proc.wait(), timeout)
        except TimeoutError:
            timed_out = True
            _kill_group(proc, signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), SIGTERM_GRACE)
            except TimeoutError:
                _kill_group(proc, signal.SIGKILL)
                await proc.wait()
            code = None
        except asyncio.CancelledError:
            _kill_group(proc, signal.SIGKILL)
            raise
        if timed_out:
            log.write(f"\n# pepo: hook timed out after {timeout:g}s\n".encode())
        elif code != 0:
            log.write(f"\n# pepo: hook failed with exit code {code}\n".encode())
    duration = int((time.monotonic() - t0) * 1000)
    if timed_out:
        status: HookStatus = "timeout"
        error = f"{hook} hook timed out after {timeout:g}s"
    elif code == 0:
        status, error = "ok", None
    else:
        status = "failed"
        error = (
            f"{hook} hook failed with exit code {code}"
            if code is not None and code >= 0
            else f"{hook} hook was killed by a signal"
        )
    return HookResult(
        hook=hook,
        status=status,
        file=file,
        exit_code=code if code is not None and code >= 0 else None,
        log_path=str(log_path),
        started_at=started,
        duration_ms=duration,
        output_tail=None if status == "ok" else _tail(log_path),
        error=error,
    )
