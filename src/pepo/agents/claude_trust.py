"""Pre-trust a pepo-made worktree in Claude's global config, so Claude Code starts there without
its "Do you trust the files in this folder?" dialog.

Ported from orca (stablyai/orca @ 19f0a42, MIT), POSIX parts only (pepo runs on macOS and Linux):
- config file, trust keys, the merge, the atomic replace:
  tmp/orca/src/main/claude/configuration/claude-folder-trust-file.ts:30-276
- creating a missing config: tmp/orca/src/main/claude/configuration/
  claude-global-config-creation.ts:10-57 (link-without-replacing: tmp/orca/src/main/filesystem/
  link-without-replacing.ts, hard-link-unsupported-error.ts)
- Claude's own lock on the file: tmp/orca/src/main/claude/configuration/
  claude-global-config-lock.ts:4-46, a proper-lockfile style `<file>.lock` directory
  (tmp/orca/src/shared/filesystem/file-lock.ts:72-200), never treated as stale
- when: orca writes it as a fresh Claude launch spawns (tmp/orca/src/main/ipc/pty/spawn/
  spawn-options-assembly.ts:201, agent-launch/trust/agent-workspace-trust-spawn.ts:43-99), gated
  by agentWorkspaceTrustEnabled (default on), never for a home or a root
  (agent-launch/trust/execution-host-workspace-trust.ts:49-60,136-163,
  shared/agent-launch/permissions/workspace-pretrust-scope.ts:6-19), waiting at most 1.5 s
  (agent-launch/trust/agent-trust-write-deadline.ts:7).

pepo differences: only worktrees pepo created (non-main, under PepoPaths.workspaces); the home is
PepoPaths.agent_home (PEPO_AGENT_HOME) so tests never reach the real ~/.claude.json; an empty
CLAUDE_CONFIG_DIR counts as unset; no WSL, Windows or SSH branches; no per-repo opt-out.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import posixpath
import stat
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, Literal

log = logging.getLogger("pepo.agents.claude_trust")

Outcome = Literal["granted", "unchanged", "missing-config", "locked", "unreadable"]

# claude-global-config-lock.ts:6 (retries 4, factor 2, 50..250 ms)
LOCK_DELAYS_S = (0.05, 0.1, 0.2, 0.25)
# agent-trust-write-deadline.ts:7 (SHORT_AGENT_TRUST_WRITE_DEADLINE_MS)
WRITE_DEADLINE_S = 1.5

_file_locks: dict[str, threading.Lock] = {}
_file_locks_guard = threading.Lock()


class _Locked(Exception):
    pass


def trust_key(folder: str) -> str:
    """Claude looks up NFC path.normalize output (claude-folder-trust-file.ts:30-34)."""
    return posixpath.normpath(unicodedata.normalize("NFC", folder))


def resolve_config_file(env: Mapping[str, str], home: Path) -> Path:
    """Claude prefers legacy .config.json, then .claude.json under CLAUDE_CONFIG_DIR or the home
    (claude-folder-trust-file.ts:36-51)."""
    config_dir = env.get("CLAUDE_CONFIG_DIR") or ""
    legacy_dir = unicodedata.normalize("NFC", config_dir or str(home / ".claude"))
    legacy = Path(legacy_dir) / ".config.json"
    if legacy.exists():
        return legacy
    suffix = "-custom-oauth" if env.get("CLAUDE_CODE_CUSTOM_OAUTH_URL") else ""
    return Path(config_dir or home) / f".claude{suffix}.json"


Change = tuple[Literal["unchanged", "refuse", "changed"], dict[str, Any] | None]


def apply_folder_trust(config: dict[str, Any], keys: Iterable[str]) -> Change:
    """claude-folder-trust-file.ts:62-84: keep every other key; refuse a non-object `projects`."""
    keys = list(keys)
    projects = config.get("projects")
    if projects is not None and not isinstance(projects, dict):
        return ("refuse", None)
    projects = dict(projects or {})
    if any(
        isinstance(projects.get(k), dict) and projects[k].get("hasTrustDialogAccepted") is True
        for k in keys
    ):
        return ("unchanged", None)
    for k in keys:
        entry = projects.get(k)
        projects[k] = (
            {**entry, "hasTrustDialogAccepted": True}
            if isinstance(entry, dict)
            else {"hasTrustDialogAccepted": True}
        )
    return ("changed", {**config, "projects": projects})


# ------------------------------------------------------------------ file access


def _target(config_file: Path) -> Path | Literal["missing", "unreadable"]:
    """Resolve symlinks so the rename keeps the link (claude-folder-trust-file.ts:93-102)."""
    try:
        st = os.lstat(config_file)
        path = Path(os.path.realpath(config_file)) if stat.S_ISLNK(st.st_mode) else config_file
        return path if path.is_file() else "unreadable"
    except OSError as e:
        return "missing" if e.errno in (errno.ENOENT, errno.ENOTDIR) else "unreadable"


def _read(config_file: Path) -> tuple[Path, dict[str, Any]] | Literal["missing", "unreadable"]:
    target = _target(config_file)
    if isinstance(target, str):
        return target
    try:
        # utf-8-sig drops a BOM like parseJsonWithoutByteOrderMark (shared/text/byte-order-mark.ts)
        parsed = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return "unreadable"
    return (target, parsed) if isinstance(parsed, dict) else "unreadable"


def _dump(config: dict[str, Any]) -> str:
    return json.dumps(config, indent=2, ensure_ascii=False) + "\n"  # JSON.stringify(c, null, 2)


def _claude_lock(config_file: Path) -> Callable[[], None]:
    """The lock Claude Code takes: mkdir `<file>.lock` on the literal path, never stale."""
    lock_dir = f"{config_file}.lock"
    for attempt in range(len(LOCK_DELAYS_S) + 1):
        try:
            os.mkdir(lock_dir)
            break
        except FileExistsError:
            if attempt == len(LOCK_DELAYS_S):
                raise _Locked() from None
            time.sleep(LOCK_DELAYS_S[attempt])

    def release() -> None:
        try:
            os.rmdir(lock_dir)
        except OSError:
            pass

    return release


def _serialized(config_file: Path) -> threading.Lock:
    """pepo's own writers of one config file, one at a time (runSerializedForClaudeConfig)."""
    with _file_locks_guard:
        return _file_locks.setdefault(str(config_file), threading.Lock())


def _has_backup(config_file: Path) -> bool:
    """Claude restores a backup while its config is missing (claude-global-config-creation.ts:10-20)."""
    folder = config_file.parent
    prefix = f"{config_file.name}.backup"
    for d in (folder, folder / "backups", folder / ".claude" / "backups"):
        try:
            if any(n.startswith(prefix) for n in os.listdir(d)):
                return True
        except OSError:
            continue
    return False


def _create(config_file: Path, config: dict[str, Any]) -> Outcome | Literal["exists"]:
    """Publish a new config with a hard link, which refuses a taken name and never creates the
    folder (claude-global-config-creation.ts:22-57)."""
    if _has_backup(config_file):
        return "missing-config"
    staged = Path(f"{config_file}.pepo-trust-{uuid.uuid4()}.tmp")
    try:
        try:
            fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # Claude: owner-only
        except OSError as e:
            if e.errno in (errno.ENOENT, errno.ENOTDIR):
                return "missing-config"
            raise
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(_dump(config))
        try:
            release = _claude_lock(config_file)
        except _Locked:
            return "locked"
        try:
            os.link(staged, config_file)
            return "granted"
        except FileExistsError:
            return "exists"
        except OSError as e:
            # no hard links (FAT/exFAT): leave the file to Claude
            if e.errno in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EPERM):
                return "missing-config"
            raise
        finally:
            release()
    finally:
        staged.unlink(missing_ok=True)


def _replacement(target: Path) -> Path:
    """An empty file with the target's mode, made before any data is written
    (claude-folder-trust-file.ts:128-159)."""
    path = Path(f"{target}.pepo-trust-{uuid.uuid4()}.tmp")
    mode = stat.S_IMODE(os.stat(target).st_mode)
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode))
        os.chmod(path, mode)  # restore bits the umask narrowed
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def _update(config_file: Path, keys: list[str], create_missing: bool) -> Outcome:
    """claude-folder-trust-file.ts:200-245: plan without the lock, then apply again to the latest
    config under Claude's lock and rename a same-mode copy over it."""
    probe = _read(config_file)
    if probe == "missing" and create_missing:
        kind, seed = apply_folder_trust({}, keys)
        if kind == "changed" and seed is not None:
            created = _create(config_file, seed)
            return _update(config_file, keys, False) if created == "exists" else created
    if probe == "missing":
        return "missing-config"
    if probe == "unreadable":
        return "unreadable"
    target, config = probe
    planned, _ = apply_folder_trust(config, keys)
    if planned != "changed":
        return "unreadable" if planned == "refuse" else "unchanged"
    replacement = _replacement(target)
    try:
        try:
            release = _claude_lock(config_file)
        except _Locked:
            return "locked"
        try:
            current = _read(config_file)
            if current == "missing":
                return "missing-config"
            if current == "unreadable":
                return "unreadable"
            if current[0] != target:
                return "unreadable"
            kind, changed = apply_folder_trust(current[1], keys)
            if kind == "refuse":
                return "unreadable"
            if kind == "unchanged" or changed is None:
                return "unchanged"
            with open(replacement, "r+", encoding="utf-8") as f:  # keeps its mode
                f.write(_dump(changed))
                f.flush()
                os.fsync(f.fileno())
            os.replace(replacement, target)
            return "granted"
        finally:
            release()
    finally:
        replacement.unlink(missing_ok=True)


def grant_folder_trust(config_file: Path, keys: list[str]) -> Outcome:
    """grantClaudeFolderTrust (claude-folder-trust-file.ts:173-183), creating a missing config."""
    with _serialized(config_file):
        return _update(config_file, keys, True)


def grant_workspace_trust(config_file: Path, workspace: str) -> Outcome:
    """Both the resolved and the real path, as Claude stores realpaths
    (claude-folder-trust-file.ts:254-276)."""
    forms = [os.path.abspath(workspace)]
    try:
        forms.append(os.path.realpath(workspace, strict=True))
    except OSError:
        pass
    keys = list(dict.fromkeys(trust_key(f) for f in forms))
    return grant_folder_trust(config_file, keys) if keys else "unchanged"


def too_broad(folder: str, homes: Iterable[str | os.PathLike[str] | None]) -> bool:
    """A root, a home or a home's ancestor: Claude extends folder trust to every descendant
    (workspace-pretrust-scope.ts:6-19)."""
    forms = {os.path.abspath(folder), os.path.realpath(folder)}
    home_forms = set()
    for h in homes:
        if h:
            home_forms |= {os.path.abspath(h), os.path.realpath(h)}
    for key in forms:
        if key == "/":
            return True
        if any(h == key or h.startswith(key.rstrip("/") + "/") for h in home_forms):
            return True
    return False


# ------------------------------------------------------------------ daemon entry


async def pretrust_worktree(
    *,
    workspace: str,
    agent_home: Path,
    env: Mapping[str, str],
    deadline_s: float = WRITE_DEADLINE_S,
) -> Outcome | None:
    """Best effort before a Claude launch: wait at most `deadline_s` (the write goes on after
    that), never raise; a failure leaves Claude to ask (execution-host-workspace-trust.ts:136-163).
    Returns the outcome, or None when skipped or late."""
    homes = [str(Path.home()), env.get("HOME"), str(agent_home)]
    if too_broad(workspace, homes):
        return None
    config_file = resolve_config_file(env, agent_home)
    task = asyncio.ensure_future(asyncio.to_thread(grant_workspace_trust, config_file, workspace))
    try:
        outcome = await asyncio.wait_for(asyncio.shield(task), deadline_s)
    except TimeoutError:
        log.warning("claude trust for %s did not settle in %ss; Claude may ask", workspace,
                    deadline_s)  # fmt: skip
        return None
    except Exception:
        log.warning("claude trust for %s failed; Claude will ask", workspace, exc_info=True)
        return None
    log.info("claude trust for %s in %s: %s", workspace, config_file, outcome)
    return outcome
