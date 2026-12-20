"""Changing one JSON object file that another program also writes (Claude's .claude.json, an
agent's MCP file), without losing what that program wrote meanwhile.

- The file is read again under the lock and the change is applied to that fresh copy.
- The new text goes to a temp file with the old file's mode (0600 for a new file) and is renamed
  over it, so a crash never leaves half a file. A symlinked file stays a symlink.
- `claude_lock=True` also takes the lock Claude Code itself takes on its config: a `<file>.lock`
  folder (orca: tmp/orca/src/main/claude/configuration/claude-global-config-lock.ts:4-46,
  retries 4, 50..250 ms). A lock that stays taken means "leave it": the change is not made.
- A file that does not parse is never replaced.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

Outcome = Literal["changed", "unchanged", "missing", "unreadable", "locked"]
LOCK_DELAYS_S = (0.05, 0.1, 0.2, 0.25)

_guards: dict[str, threading.Lock] = {}
_guards_lock = threading.Lock()


def _guard(path: Path) -> threading.Lock:
    with _guards_lock:
        return _guards.setdefault(str(path), threading.Lock())


def read_object(path: Path) -> dict[str, Any] | Literal["missing", "unreadable"]:
    """The file as a JSON object. A byte order mark is skipped; an empty file is "missing"."""
    try:
        text = Path(os.path.realpath(path)).read_text(encoding="utf-8-sig")
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except OSError:
        return "unreadable"
    if not text.strip():
        return "missing"
    try:
        data = json.loads(text)
    except ValueError:
        return "unreadable"
    return data if isinstance(data, dict) else "unreadable"


def dump(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"  # JSON.stringify(x, null, 2)


class BackupRefused(OSError):
    """The place of the backup copy is not a plain file pepo may replace."""


def keep_backup(target: Path) -> None:
    """One earlier version of `target` beside it, as `<name>.bak`, before pepo changes a file
    the person also writes (orca writeRollingFileBackup, tmp/orca/src/main/filesystem/
    rolling-file-backup.ts:9-70: "Keep one prior version for recovery from a bad merge").
    The copy is a new file with the source's mode (an agent's config can hold keys), put in
    place by a rename, so a failed copy leaves the earlier backup as it was. A backup path that
    is a symlink is refused: writing through it could replace an unrelated file."""
    backup = Path(f"{target}.bak")
    if backup.is_symlink() or (backup.exists() and not backup.is_file()):
        raise BackupRefused(f"{backup.name} is not a plain file; pepo does not replace it")
    try:
        data = target.read_bytes()
        mode = stat.S_IMODE(os.stat(target).st_mode)
    except FileNotFoundError:
        return
    tmp = Path(f"{backup}.pepo-{uuid.uuid4().hex}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, backup)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def write_text_atomic(
    path: Path, text: str, mode: int | None = None, *, backup: bool = False
) -> None:
    """Replace `path` (through a symlink, keeping it) with `text`; a new file is 0600.
    `backup`: for a file the person also writes. The version being replaced is kept as
    `<name>.bak`, and text that is already there is not written again, so installing twice
    does not push the last real backup out (orca hooks-json-write.ts:35-58)."""
    target = Path(os.path.realpath(path))
    if backup:
        try:
            if target.read_text(encoding="utf-8") == text:
                return
        except (OSError, UnicodeDecodeError):
            pass
        keep_backup(target)
    if mode is None:
        try:
            mode = stat.S_IMODE(os.stat(target).st_mode)
        except OSError:
            mode = 0o600
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(f"{target}.pepo-{uuid.uuid4().hex}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)  # bits the umask narrowed
        os.replace(tmp, target)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


@contextlib.contextmanager
def claude_config_lock(path: Path) -> Any:
    """Claude's own lock on its config file. Raises TimeoutError when it stays taken."""
    lock_dir = f"{path}.lock"
    for attempt in range(len(LOCK_DELAYS_S) + 1):
        try:
            os.mkdir(lock_dir)
            break
        except FileExistsError:
            if attempt == len(LOCK_DELAYS_S):
                raise TimeoutError(lock_dir) from None
            time.sleep(LOCK_DELAYS_S[attempt])
        except OSError:
            break  # no folder to lock in: the write below reports what is wrong
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            os.rmdir(lock_dir)


Change = Callable[[dict[str, Any]], dict[str, Any] | None]


def update_object(
    path: Path,
    change: Change,
    *,
    create: bool = False,
    claude_lock: bool = False,
    backup: bool = False,
) -> Outcome:
    """Apply `change` to the file's object. `change` gets a copy it may edit and returns the new
    object, or None for "leave it". A missing file is made only with `create`. `backup` keeps
    the version being replaced as `<name>.bak` (keep_backup); a backup that cannot be kept
    leaves the file as it is ("unreadable": pepo does not write it)."""
    with _guard(path):
        try:
            lock = claude_config_lock(path) if claude_lock else contextlib.nullcontext()
            with lock:
                current = read_object(path)
                if current == "unreadable":
                    return "unreadable"
                if current == "missing":
                    if not create:
                        return "missing"
                    current = {}
                    existed = False
                else:
                    existed = True
                assert isinstance(current, dict)
                new = change(json.loads(json.dumps(current)))
                if new is None or (existed and new == current):
                    return "unchanged"
                try:
                    write_text_atomic(path, dump(new), backup=backup)
                except BackupRefused:
                    return "unreadable"
                return "changed"
        except TimeoutError:
            return "locked"
