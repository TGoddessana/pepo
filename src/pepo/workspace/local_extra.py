"""Ports named by command line, search inside files, and delete to the trash with undo.

orca:
  tmp/orca/src/main/ports/local-workspace-port-attribution.ts:87-104 (cwd first, then a
  workspace path inside the command line), workspace-port-path-index.ts:28-37,130-153 (the
  path must end at a boundary; the deepest workspace wins),
  local-workspace-platform-port-scanner.ts:228-236 (/proc/<pid>/cmdline, NUL to space);
  tmp/orca/src/renderer/src/components/right-sidebar/file-explorer/combined-search/
  FileExplorerSearchPane.tsx:54-78,158-172 (names and contents in one search);
  tmp/orca/src/main/ipc/filesystem/mutations/filesystem-write-handlers.ts:137
  (shell.trashItem: a delete goes to the system trash).
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

from pepo.contracts.rpc import ErrorCode, RpcError

MATCH_LIMIT = 500
LINE_LIMIT = 300
UNDO_LIMIT = 50
_BOUNDARY = set(" \t\r\n\"'/:")


def command_lines(pids: list[int], proc: Path = Path("/proc")) -> dict[int, str]:
    """pid -> its full command line. Best effort: a process may be gone already."""
    out: dict[int, str] = {}
    if not pids:
        return out
    if sys.platform == "darwin":
        try:
            raw = subprocess.run(
                ["ps", "-ww", "-o", "pid=,command=", "-p", ",".join(map(str, sorted(set(pids))))],
                capture_output=True,
                timeout=10,
            ).stdout.decode(errors="replace")
        except (OSError, subprocess.TimeoutExpired):
            return out
        for line in raw.splitlines():
            pid, _, command = line.strip().partition(" ")
            if pid.isdecimal() and command.strip():
                out[int(pid)] = command.strip()
        return out
    for pid in set(pids):
        try:
            text = (proc / str(pid) / "cmdline").read_bytes().decode(errors="replace")
        except OSError:
            continue
        if text.strip("\0"):
            out[pid] = " ".join(text.split("\0")).strip()
    return out


def attribute_command(command: str, roots: list[tuple[Path, str, str, str]]):
    """The workspace whose path appears in the command line, ending at a boundary. `roots` is
    sorted deepest first, so a nested workspace wins over the one that contains it."""
    text = command.replace("\\", "/")
    for root, wid, name, project in roots:
        needle = str(root)
        start = text.find(needle)
        while start != -1:
            end = start + len(needle)
            before_ok = start == 0 or text[start - 1] in " \t\r\n\"'=:@"
            if before_ok and (end >= len(text) or text[end] in _BOUNDARY):
                return wid, name, project
            start = text.find(needle, start + 1)
    return None


# ---------------------------------------------------------------- content search


def search(root: Path, data: dict) -> dict:
    """Lines that contain the query, through `git grep` (tracked and untracked files, the
    same ignore rules as the tree). Options follow orca's content search: match case, whole
    word, regular expression."""
    query = str(data.get("query") or "")
    if not query.strip():
        return dict(matches=[], truncated=False, files=0)
    if len(query) > 500 or "\n" in query or "\0" in query:
        raise ValueError("Search for one line of up to 500 characters")
    args = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "grep"]
    args += ["-n", "--column", "-I", "--no-color", "-z", "--untracked"]
    args += ["-E" if data.get("regex") else "-F"]
    if not data.get("case"):
        args.append("-i")
    if data.get("word"):
        args.append("-w")
    if data.get("ignored"):
        args.append("--no-exclude-standard")
    args += ["-e", query, "--", "."]
    proc = subprocess.Popen(args, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    matches: list[dict] = []
    files: set[str] = set()
    truncated = False
    deadline = time.monotonic() + 20
    assert proc.stdout
    try:
        for raw in proc.stdout:
            if time.monotonic() > deadline:
                truncated = True
                break
            parts = raw.rstrip(b"\n").split(b"\0", 3)
            if len(parts) != 4 or not parts[1].isdigit():
                continue
            path = parts[0].decode(errors="replace")
            if "\ufffd" in path or path.split("/")[0].lower() == ".git":
                continue
            if not data.get("hidden") and any(p.startswith(".") for p in path.split("/")):
                continue
            if len(matches) >= MATCH_LIMIT:
                truncated = True
                break
            text = parts[3].decode(errors="replace")
            files.add(path)
            matches.append(
                dict(
                    path=path,
                    line=int(parts[1]),
                    column=int(parts[2]) if parts[2].isdigit() else 1,
                    text=text[:LINE_LIMIT].strip("\r"),
                )
            )
    finally:
        if proc.poll() is None:
            proc.kill()
        err = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
        proc.wait()
    if proc.returncode not in (0, 1, -9) and not matches:
        raise OSError(err.strip()[:300] or "search failed")
    return dict(matches=matches, truncated=truncated, files=len(files))


# ---------------------------------------------------------------- trash


def trash_root() -> tuple[Path, Path | None]:
    """(where files go, where Linux keeps their .trashinfo). PEPO_TRASH replaces both: tests
    and anyone who wants pepo's deletes in a folder of their own."""
    override = os.environ.get("PEPO_TRASH")
    if override:
        return Path(override).expanduser(), None
    if sys.platform == "darwin":
        return Path.home() / ".Trash", None
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "Trash"
    return base / "files", base / "info"


def _free_name(folder: Path, name: str) -> Path:
    target = folder / name
    stem, suffix = (name, "") if name.startswith(".") else (Path(name).stem, Path(name).suffix)
    n = 2
    while target.exists() or target.is_symlink():
        target = folder / f"{stem} {n}{suffix}"
        n += 1
    return target


class UndoStack(list):
    """The undo list of Explorer deletes, kept in $PEPO_HOME/trash-undo.json so it is still there
    after the daemon restarts (v2.14; before, a restart forgot it and a file had to be taken out
    of the trash by hand). The file is the owner's alone. An entry whose file left the trash since
    (emptied, or put back by hand) is dropped when the list is read. orca keeps no such list of
    its own: its delete goes to the system trash and its undo is the file manager's."""

    def __init__(self, path: Path | None = None):
        super().__init__()
        self.path = path
        if path is None:
            return
        try:
            rows = json.loads(path.read_text())
        except (OSError, ValueError):
            return
        keys = ("token", "worktree_id", "path", "trashed", "info", "at")
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not all(k in row for k in keys):
                continue
            there = Path(str(row["trashed"]))
            if there.exists() or there.is_symlink():
                self.append({k: row[k] for k in keys})
        del self[:-UNDO_LIMIT]

    def save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(list(self), f)
            os.replace(tmp, self.path)
        except OSError:
            pass  # the list still works for this daemon's life


def _saved(stack: list[dict]) -> None:
    save = getattr(stack, "save", None)
    if save is not None:
        save()


def trash(root: Path, data: dict, stack: list[dict], wid: str, directory, identity) -> dict:
    """Move one entry to the trash. The entry is found through directory descriptors and
    checked against the identity the person saw, like every other mutation here."""
    parts = data["path"].split("/")
    if any(p in ("", ".", "..") or p.lower() == ".git" or "\0" in p for p in parts):
        raise ValueError("Expected a relative workspace path outside .git")
    *parents, name = parts
    files, info = trash_root()
    files.mkdir(parents=True, exist_ok=True)
    with directory(root, parents) as fd:
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if data.get("identity") != identity(st):
            raise RpcError(ErrorCode.CONFLICT, "Entry changed. Refresh files.")
        target = _free_name(files, name)
        try:
            os.rename(name, target, src_dir_fd=fd)
        except OSError as e:
            if e.errno != 18:  # EXDEV: the trash is on another volume
                raise
            source = root.joinpath(*parts)
            if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                shutil.copytree(source, target, symlinks=True)
                shutil.rmtree(name, dir_fd=fd)
            else:
                shutil.copy2(source, target, follow_symlinks=False)
                os.unlink(name, dir_fd=fd)
    note = None
    if info is not None:
        info.mkdir(parents=True, exist_ok=True)
        note = info / (target.name + ".trashinfo")
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        note.write_text(f"[Trash Info]\nPath={root.joinpath(*parts)}\nDeletionDate={stamp}\n")
    entry = dict(
        token="trash_" + secrets.token_hex(6),
        worktree_id=wid,
        path=data["path"],
        trashed=str(target),
        info=str(note) if note else "",
        at=int(time.time() * 1000),
    )
    stack.append(entry)
    del stack[:-UNDO_LIMIT]
    _saved(stack)
    return dict(ok=True, token=entry["token"], path=entry["path"])


def restore(root: Path, data: dict, stack: list[dict], wid: str) -> dict:
    """Undo: put the newest trashed entry of this workspace (or the one named by `token`)
    back where it was. Refuses to overwrite something that took its place."""
    mine = [e for e in stack if e["worktree_id"] == wid]
    token = data.get("token")
    entry = next((e for e in reversed(mine) if not token or e["token"] == token), None)
    if entry is None:
        raise RpcError(ErrorCode.NOT_FOUND, "Nothing to undo.")
    source = Path(entry["trashed"])
    target = root / entry["path"]
    if not (source.exists() or source.is_symlink()):
        stack.remove(entry)
        _saved(stack)
        raise RpcError(ErrorCode.NOT_FOUND, "It is no longer in the trash.")
    if target.exists() or target.is_symlink():
        raise RpcError(ErrorCode.CONFLICT, "Something else has that name now.")
    if not target.parent.resolve().is_relative_to(root.resolve()):
        raise RpcError(ErrorCode.REFUSED, "That folder moved outside the workspace.")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(target))
    if entry["info"]:
        Path(entry["info"]).unlink(missing_ok=True)
    stack.remove(entry)
    _saved(stack)
    return dict(ok=True, path=entry["path"])


def trashed(stack: list[dict], wid: str) -> dict:
    return dict(
        rows=[
            dict(token=e["token"], path=e["path"], at=e["at"])
            for e in reversed(stack)
            if e["worktree_id"] == wid
        ]
    )
