"""Finding the agents' record files and reading what is new in them. Runs in a worker thread
(no database here): the service hands in what it already read and gets back rows to store.

A file is read from where the last scan stopped (orca resumes from a checkpoint too:
tmp/orca/src/main/usage/source-input/jsonl/jsonl-file-checkpoint.ts). Only whole lines count; a
half-written last line waits for the next scan. A file that shrank or was replaced (another
inode) is read again from the start, and its earlier rows are dropped first.
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .records import (
    CodexContext,
    UsageEvent,
    parse_claude_line,
    parse_codex_line,
    parse_muse_line,
    read_opencode_db,
)

# opencode-database-discovery.ts:69
OPENCODE_DB = re.compile(r"^opencode(?:-[A-Za-z0-9_.-]+)?\.db$")
# rollout-2026-12-01T10-00-00-<uuid>.jsonl
ROLLOUT_ID = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)
READ_CHUNK = 1 << 20
# orca paces its scans too (tmp/orca/src/main/usage/source-input/usage-scan-pacing.ts)
PAUSE_S = 0.002


@dataclass
class Known:
    size: int
    mtime_ns: int
    inode: int
    parsed_bytes: int
    state: dict[str, Any]


@dataclass
class FileResult:
    provider: str
    path: str
    size: int
    mtime_ns: int
    inode: int
    parsed_bytes: int
    state: dict[str, Any]
    reset: bool = False
    events: list[UsageEvent] = field(default_factory=list)


def unique_dirs(dirs: list[Path]) -> list[Path]:
    """Existing folders, each once: an account's history folder is a link to the default one."""
    seen: set[str] = set()
    out: list[Path] = []
    for d in dirs:
        try:
            real = os.path.realpath(d)
        except OSError:
            continue
        if real in seen or not os.path.isdir(real):
            continue
        seen.add(real)
        out.append(Path(real))
    return out


def claude_files(homes: list[Path]) -> Iterator[str]:
    """Every transcript under <home>/projects, subagent transcripts included
    (tmp/orca/src/main/claude-usage/transcript-file-discovery.ts)."""
    for root in unique_dirs([h / "projects" for h in homes]):
        for folder, _dirs, files in os.walk(root):
            for name in files:
                if name.endswith(".jsonl"):
                    yield os.path.join(folder, name)


def codex_files(homes: list[Path]) -> Iterator[str]:
    """rollout-*.jsonl under <home>/sessions and <home>/archived_sessions
    (tmp/orca/src/main/codex-usage/codex-session-file-discovery.ts)."""
    roots = [h / sub for h in homes for sub in ("sessions", "archived_sessions")]
    for root in unique_dirs(roots):
        for folder, _dirs, files in os.walk(root):
            for name in files:
                if name.startswith("rollout-") and name.endswith(".jsonl"):
                    yield os.path.join(folder, name)


def opencode_files(data_dirs: list[Path]) -> Iterator[str]:
    for root in unique_dirs(data_dirs):
        try:
            names = sorted(os.listdir(root))
        except OSError:
            continue
        for name in names:
            if OPENCODE_DB.match(name) and os.path.isfile(root / name):
                yield str(root / name)


_YEAR = re.compile(r"^\d{4}$")
_TWO = re.compile(r"^\d{2}$")
MUSE_SUBAGENT_DEPTH = 4


def muse_files(session_dirs: list[Path]) -> Iterator[str]:
    """<sessions>/YYYY/MM/DD/<session>/session.jsonl and the logs of its subagents
    (<session>/subagent/<child>/session.jsonl, four levels deep), whose usage counts toward the
    top-level session (tmp/orca/src/main/muse-usage/muse-session-log-discovery.ts:55-97)."""

    def children(folder: str, pattern: re.Pattern[str] | None = None) -> list[str]:
        try:
            names = sorted(e.name for e in os.scandir(folder) if e.is_dir(follow_symlinks=False))
        except OSError:
            return []
        return [n for n in names if pattern is None or pattern.match(n)]

    def subagents(folder: str, depth: int) -> Iterator[str]:
        if depth > MUSE_SUBAGENT_DEPTH:
            return
        root = os.path.join(folder, "subagent")
        for child in children(root):
            log = os.path.join(root, child, "session.jsonl")
            if os.path.isfile(log):
                yield log
            yield from subagents(os.path.join(root, child), depth + 1)

    for root in unique_dirs(session_dirs):
        for year in children(str(root), _YEAR):
            for month in children(os.path.join(root, year), _TWO):
                for day in children(os.path.join(root, year, month), _TWO):
                    for sid in children(os.path.join(root, year, month, day)):
                        folder = os.path.join(root, year, month, day, sid)
                        log = os.path.join(folder, "session.jsonl")
                        if os.path.isfile(log):
                            yield log
                        yield from subagents(folder, 1)


def muse_session_id(path: str) -> str:
    """The top-level session a log belongs to: the folder under the day folder."""
    parts = path.split(os.sep)
    for i in range(len(parts) - 4):
        if _YEAR.match(parts[i]) and _TWO.match(parts[i + 1]) and _TWO.match(parts[i + 2]):
            return parts[i + 3]
    return os.path.basename(os.path.dirname(path))


def rollout_session_id(path: str) -> str:
    stem = os.path.basename(path)[: -len(".jsonl")]
    m = ROLLOUT_ID.search(stem)
    return m.group(1) if m else stem


def whole_lines(path: str, start: int) -> Iterator[tuple[int, str]]:
    """(offset of the line, its text) for every finished line from `start` on."""
    with open(path, "rb") as f:
        f.seek(start)
        offset = start
        tail = b""
        while True:
            chunk = f.read(READ_CHUNK)
            if not chunk:
                return
            tail += chunk
            pos = 0
            while True:
                nl = tail.find(b"\n", pos)
                if nl < 0:
                    break
                yield offset + pos, tail[pos:nl].decode("utf-8", "replace")
                pos = nl + 1
            offset += pos
            tail = tail[pos:]


def read_file(provider: str, path: str, known: Known | None) -> FileResult | None:
    """What is new in one file; None when nothing changed or it cannot be read."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    if known and known.size == st.st_size and known.mtime_ns == st.st_mtime_ns:
        return None
    reset = bool(known) and (known.inode != st.st_ino or st.st_size < known.parsed_bytes)
    start = 0 if (reset or not known) else known.parsed_bytes
    state = {} if (reset or not known) else dict(known.state)
    res = FileResult(provider, path, st.st_size, st.st_mtime_ns, st.st_ino, start, state, reset)
    try:
        if provider == "opencode":
            events, rowid = read_opencode_db(path, int(state.get("rowid") or 0))
            res.events = events
            res.state = {"rowid": rowid}
            res.parsed_bytes = st.st_size
            return res
        ctx = CodexContext.load(state, rollout_session_id(path)) if provider == "codex" else None
        fallback = os.path.basename(path)[: -len(".jsonl")]
        muse_id = muse_session_id(path) if provider == "muse" else ""
        end = start
        for offset, line in whole_lines(path, start):
            end = offset + len(line.encode("utf-8", "replace")) + 1
            if not line.strip():
                continue
            if provider == "muse":
                res.events += parse_muse_line(line, state, muse_id)
                continue
            if ctx is not None:
                ev = parse_codex_line(line, ctx)
            else:
                ev = parse_claude_line(line, fallback, f"nokey:{path}:{offset}")
            if ev is not None:
                res.events.append(ev)
        res.parsed_bytes = end
        if provider == "muse":
            res.state = state
        if ctx is not None:
            res.state = ctx.dump()
    except (OSError, sqlite3.Error):
        return None  # an unreadable file is tried again on the next scan
    return res


def scan(
    provider: str,
    files: list[str],
    known: dict[str, Known],
    *,
    max_events: int = 20_000,
) -> tuple[list[FileResult], bool]:
    """Read changed files until about `max_events` rows are waiting; (results, more to do)."""
    out: list[FileResult] = []
    count = 0
    for i, path in enumerate(files):
        res = read_file(provider, path, known.get(path))
        if res is None:
            continue
        time.sleep(PAUSE_S)  # let the daemon's own thread run between files
        out.append(res)
        count += len(res.events)
        if count >= max_events and i + 1 < len(files):
            return out, True
    return out, False
