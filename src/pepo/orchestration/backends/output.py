"""What a worker wrote: Claude's own transcript file, a chat's events, or a terminal's lines, each
read in bounded pages whose cursor only fits the source it came from. Nothing here writes.

Ported from orca (stablyai/orca @ 19f0a42, MIT), tmp/orca/src/main/runtime/orchestration/workers/
transcripts/:
- cursors: worker-output-cursor.ts:5-72 ("owr1_" + base64url JSON, pinned to Dispatch and source)
- the first page is the newest entries, later ones go forward from the cursor, and a file that was
  replaced or cut since is refused: worker-transcript-local-read.ts:44-170
- bounds: worker-transcript-payload.ts:11-21
Difference: entries are plain text with a role (models.WorkerOutputEntry), not orca's blocks."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pepo.contracts.models import WorkerOutputEntry
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import DaemonContext

Source = Literal["transcript", "terminal"]

CURSOR_PREFIX = "owr1_"
CURSOR_MAX = 2048
MAX_SCAN_BYTES = 8 * 1024 * 1024  # orca: MAX_TRANSCRIPT_SCAN_BYTES
MAX_ENTRY_CHARS = 1200  # orca: MAX_WORKER_TRANSCRIPT_BLOCK_CHARS
MAX_PAGE_CHARS = 512 * 1024  # orca: MAX_WORKER_TRANSCRIPT_RESPONSE_BYTES
TRUNCATED = "\n… (truncated)"
CHECK_BYTES = 256  # the bytes before a cursor that must still be there
LOG_TAIL_BYTES = 256 * 1024  # of a closed terminal's raw log
TERMINAL_LINES = 400  # per page of terminal output, at most
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b.")


def source_changed() -> RpcError:
    return RpcError(
        ErrorCode.BAD_STATE,
        "The worker output source changed. Start a fresh worker-read without the old cursor.",
        {"code": "source_changed"},
    )


class NoTranscript(Exception):
    """orca: OrchestrationWorkerReadFallbackReason"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass
class Page:
    source: Source
    identity: str
    position: int
    entries: list[WorkerOutputEntry] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    limited: bool = False
    more: bool = False  # newer output than this page is there now
    checkpoint: str | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Cursor:
    source: Source
    identity: str
    position: int
    checkpoint: str | None = None


def identity_of(*fields: object) -> str:
    raw = json.dumps([str(f) for f in fields]).encode()
    return base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode()[:32]


def encode_cursor(dispatch_id: str, page: Page) -> str:
    data = {"v": 1, "d": dispatch_id, "s": page.source, "i": page.identity, "p": page.position}
    if page.checkpoint:
        data["c"] = page.checkpoint
    return CURSOR_PREFIX + base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")


def decode_cursor(dispatch_id: str, cursor: str | None) -> Cursor | None:
    if cursor is None:
        return None
    bad = RpcError(
        ErrorCode.INVALID_PARAMS, "The worker-read cursor is invalid.", {"code": "cursor_invalid"}
    )
    if len(cursor) > CURSOR_MAX or not cursor.startswith(CURSOR_PREFIX):
        raise bad
    raw = cursor[len(CURSOR_PREFIX) :]
    try:
        d = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        out = Cursor(d["s"], str(d["i"]), int(d["p"]), d.get("c"))
        owner = d["d"]
    except (ValueError, KeyError, TypeError):
        raise bad from None
    if out.source not in ("transcript", "terminal") or out.position < 0:
        raise bad
    if owner != dispatch_id:
        raise RpcError(
            ErrorCode.INVALID_PARAMS,
            "The worker-read cursor belongs to a different Dispatch.",
            {"code": "cursor_dispatch_mismatch"},
        )
    return out


def clip(value: str) -> tuple[str, bool]:
    if len(value) <= MAX_ENTRY_CHARS:
        return value, False
    return value[:MAX_ENTRY_CHARS] + TRUNCATED, True


def entry(
    role: str, words: Any, *, tool: str | None = None, at: int | None = None
) -> WorkerOutputEntry | None:
    if not isinstance(words, str):
        words = json.dumps(words, ensure_ascii=False, default=str) if words else ""
    if not words.strip():
        return None
    return WorkerOutputEntry(role=role, text=words, tool=tool, at=at)  # type: ignore[arg-type]


def bounded(entries: Iterable[WorkerOutputEntry]) -> tuple[list[WorkerOutputEntry], bool]:
    """Newest last. The size budget drops the oldest, never the latest work."""
    out: list[WorkerOutputEntry] = []
    size, cut = 0, False
    for e in reversed(list(entries)):
        words, short = clip(e.text)
        size += len(words)
        if out and size > MAX_PAGE_CHARS:
            cut = True
            break
        out.append(e.model_copy(update={"text": words}) if short else e)
    out.reverse()
    return out, cut


# ------------------------------------------------------------------ Claude's transcript file


def transcript_path(daemon: DaemonContext, agent: sqlite3.Row) -> Path:
    """The file Claude named in its hook events, else the one of its session id under
    ~/.claude/projects. Only a file named after that session is ever opened."""
    row = daemon.store.conn.execute(
        "SELECT payload FROM hook_events WHERE agent_session_id=?"
        " AND json_extract(payload, '$.transcript_path') <> '' ORDER BY id DESC LIMIT 1",
        (agent["id"],),
    ).fetchone()
    sid = agent["provider_session_id"]
    if row is not None:
        ev = json.loads(row["payload"])
        p = Path(os.path.expanduser(str(ev["transcript_path"])))
        if p.suffix == ".jsonl" and p.stem in (sid, ev.get("session_id")) and p.is_absolute():
            if p.is_file():
                return p
            raise NoTranscript("transcript_missing")
    if not sid or not re.fullmatch(r"[\w-]+", sid):
        raise NoTranscript("session_not_reported")
    projects = daemon.paths.agent_home / ".claude" / "projects"
    found = next((p for p in projects.glob(f"*/{sid}.jsonl") if p.is_file()), None)
    if found is None:
        raise NoTranscript("transcript_missing")
    return found


def claude_entries(line: bytes) -> list[WorkerOutputEntry]:
    """One JSONL record. Subagents' turns, pepo-injected meta and bookkeeping are left out."""
    try:
        rec = json.loads(line)
    except ValueError:
        return []
    if not isinstance(rec, dict) or rec.get("type") not in ("user", "assistant"):
        return []
    if rec.get("isSidechain") or rec.get("isMeta"):
        return []
    content = (rec.get("message") or {}).get("content")
    at = _epoch_ms(rec.get("timestamp"))
    role = rec["type"]
    if isinstance(content, str):
        blocks: list[Any] = [{"type": "text", "text": content}]
    else:
        blocks = content if isinstance(content, list) else []
    out = []
    for b in blocks:
        if not isinstance(b, dict):
            continue
        kind = b.get("type")
        if kind == "text":
            out.append(entry(role, b.get("text"), at=at))
        elif kind == "tool_use":
            out.append(entry("tool", b.get("input") or "{}", tool=b.get("name"), at=at))
        elif kind == "tool_result":
            out.append(entry("tool_result", _result_text(b.get("content")), at=at))
        elif kind == "image":
            out.append(entry(role, "[image]", at=at))
    return [e for e in out if e is not None]


def _result_text(content: Any) -> str:
    if isinstance(content, list):
        return "\n".join(
            str(b.get("text") or f"[{b.get('type')}]") for b in content if isinstance(b, dict)
        )
    return str(content or "")


def _epoch_ms(value: Any) -> int | None:
    try:
        return int(datetime.fromisoformat(str(value)).timestamp() * 1000)
    except ValueError:
        return None


def read_transcript(path: Path, cursor: Cursor | None, limit: int) -> Page:
    try:
        with open(path, "rb") as f:
            st = os.fstat(f.fileno())
            identity = identity_of("transcript", path, st.st_dev, st.st_ino)
            if cursor is None:
                return _newest(f, st.st_size, identity, limit)
            if cursor.identity != identity or cursor.position > st.st_size:
                raise source_changed()
            if _checkpoint(f, cursor.position) != cursor.checkpoint:
                raise source_changed()
            return _forward(f, st.st_size, identity, cursor.position, limit)
    except OSError:
        raise NoTranscript("transcript_unreadable") from None


def _checkpoint(f: Any, position: int) -> str:
    start = max(0, position - CHECK_BYTES)
    f.seek(start)
    return hashlib.sha256(f.read(position - start)).hexdigest()[:32]


def _newest(f: Any, size: int, identity: str, limit: int) -> Page:
    start = max(0, size - MAX_SCAN_BYTES)
    f.seek(start)
    data = f.read(size - start)
    end = data.rfind(b"\n") + 1  # a line still being written waits for the next read
    lines = data[:end].split(b"\n")
    if start:
        lines = lines[1:]  # cut in the middle
    entries: list[WorkerOutputEntry] = []
    older = start > 0
    for line in reversed(lines):
        if len(entries) >= limit:
            older = older or bool(line.strip())
            if older:
                break
            continue
        entries[:0] = claude_entries(line)
    over = len(entries) > limit
    page, cut = bounded(entries[-limit:])
    if not page:
        raise NoTranscript("transcript_empty")
    position = start + end
    return Page(
        "transcript",
        identity,
        position,
        entries=page,
        limited=older or over or cut,
        checkpoint=_checkpoint(f, position),
    )


def _forward(f: Any, size: int, identity: str, position: int, limit: int) -> Page:
    f.seek(position)
    data = f.read(min(MAX_SCAN_BYTES, size - position))
    entries: list[WorkerOutputEntry] = []
    at = 0
    chars = 0
    while len(entries) < limit and chars < MAX_PAGE_CHARS:
        nl = data.find(b"\n", at)
        if nl < 0:
            if at == 0 and len(data) == MAX_SCAN_BYTES:
                at = len(data)  # one record larger than a whole page: step over it
            break
        new = claude_entries(data[at:nl])
        chars += sum(min(len(e.text), MAX_ENTRY_CHARS) for e in new)
        entries += new
        at = nl + 1
    page, _ = bounded(entries)
    end = position + at
    f.seek(end)
    rest = f.read(min(size - end, MAX_SCAN_BYTES))
    return Page(
        "transcript",
        identity,
        end,
        entries=page,
        more=b"\n" in rest,
        checkpoint=_checkpoint(f, end),
    )


# ------------------------------------------------------------------ a chat's events

_CHAT_ROLES = {
    "user_message": "user",
    "assistant_text": "assistant",
    "tool_use": "tool",
    "tool_result": "tool_result",
    "system": "system",
    "permission_request": "system",
    "question": "system",
}


def _chat_entry(row: sqlite3.Row) -> WorkerOutputEntry | None:
    d = json.loads(row["data"] or "{}")
    kind, at = row["kind"], row["at"]
    if kind == "tool_use":
        return entry("tool", d.get("input") or d.get("summary") or "{}", tool=d.get("name"), at=at)
    if kind == "permission_request":
        what = d.get("summary") or ""
        return entry("system", f"asks permission: {d.get('tool_name')} {what}".strip(), at=at)
    if kind == "question":
        words = "; ".join(str(q.get("text") or "") for q in d.get("questions") or [])
        return entry("system", f"asks: {words}", at=at)
    return entry(_CHAT_ROLES[kind], d.get("text"), at=at)


def read_chat(conn: sqlite3.Connection, chat_id: str, cursor: Cursor | None, limit: int) -> Page:
    identity = identity_of("chat", chat_id)
    if cursor is not None and cursor.identity != identity:
        raise source_changed()
    kinds = f"kind IN ({','.join('?' * len(_CHAT_ROLES))})"
    args = (chat_id, *_CHAT_ROLES)
    if cursor is None:
        rows = conn.execute(
            f"SELECT * FROM chat_events WHERE chat_id=? AND {kinds} ORDER BY seq DESC LIMIT ?",
            (*args, limit + 1),
        ).fetchall()
        older = len(rows) > limit
        rows = list(reversed(rows[:limit]))
        position, more = (rows[-1]["seq"] if rows else 0), False
    else:
        rows = conn.execute(
            f"SELECT * FROM chat_events WHERE chat_id=? AND {kinds} AND seq>? ORDER BY seq LIMIT ?",
            (*args, cursor.position, limit + 1),
        ).fetchall()
        older, more = False, len(rows) > limit
        rows = rows[:limit]
        position = rows[-1]["seq"] if rows else cursor.position
    entries, cut = bounded(e for e in map(_chat_entry, rows) if e is not None)
    if cursor is None and not entries:
        raise NoTranscript("transcript_empty")
    return Page("transcript", identity, position, entries=entries, limited=older or cut, more=more)


# ------------------------------------------------------------------ a terminal's lines


def read_terminal(pty: Any, terminal_id: str, cursor: Cursor | None, limit: int) -> Page:
    """The lines that scrolled off since the cursor, then the screen as it is now: an agent
    repaints its screen, so only scrolled lines are final. A closed terminal is read from the end
    of its raw log (PtySession keeps it after the exit)."""
    limit = min(max(limit, 1), TERMINAL_LINES)
    live = _live_lines(pty, terminal_id)
    if live is None:
        live = _logged_lines(pty, terminal_id)
        kind = "terminal-log"
    else:
        kind = "terminal"
    if live is None:
        raise RpcError(
            ErrorCode.UNAVAILABLE,
            "This terminal is closed and left no output to read.",
            {"code": "archive_unavailable"},
        )
    first, scrolled, screen = live
    total = first + len(scrolled)
    identity = identity_of(kind, terminal_id)
    if cursor is not None and (cursor.identity != identity or cursor.position > total):
        raise source_changed()
    while screen and not screen[-1].strip():
        screen.pop()
    if cursor is None:
        lines = (scrolled + screen)[-limit:]
        left_out = len(scrolled) + len(screen) > len(lines) or first > 0
        return Page("terminal", identity, total, lines=lines, limited=left_out)
    start = max(0, cursor.position - first)
    new = scrolled[start : start + limit]
    end = first + start + len(new)
    if end < total:
        return Page("terminal", identity, end, lines=new, more=True)
    return Page("terminal", identity, total, lines=new + screen, limited=cursor.position < first)


def _live_lines(pty: Any, terminal_id: str) -> tuple[int, list[str], list[str]] | None:
    try:
        snap = pty.snapshot(terminal_id)
    except RpcError:
        return None
    if getattr(snap, "cols", None) is None:
        return 0, [], list(snap.lines)
    session = pty.session(terminal_id)
    if session.status != "running":
        return None
    h = session.vt.history
    first = max(h.first, h.total - 2 * TERMINAL_LINES)
    return first, [plain(x) for x in h.get(first, h.total)], list(snap.lines)


def _logged_lines(pty: Any, terminal_id: str) -> tuple[int, list[str], list[str]] | None:
    from pepo.pty.vt import VtState

    log_dir = getattr(pty, "log_dir", None)
    if log_dir is None or not re.fullmatch(r"[\w-]+", terminal_id):
        return None
    try:
        with open(Path(log_dir) / f"{terminal_id}.raw", "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - LOG_TAIL_BYTES))
            data = f.read(LOG_TAIL_BYTES)
        row = pty.get(terminal_id)
    except (OSError, RpcError):
        return None
    if size > LOG_TAIL_BYTES:
        data = data[data.find(b"\n") + 1 :]
    vt = VtState(row.cols, row.rows, lambda _reply: None)
    vt.feed(data)
    h = vt.history
    lines = [plain(x) for x in h.get(h.first, h.total)] + vt.lines()
    while lines and not lines[-1].strip():
        lines.pop()
    return 0, lines, []


def plain(line: str) -> str:
    return _ANSI.sub("", line).rstrip()
