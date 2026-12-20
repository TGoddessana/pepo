"""The session list and its search index: one SQLite file (PEPO_HOME/sessions.db) apart from
pepo.db, so "Clear search data" drops the searchable copy and nothing else, and a scan can write
from a worker thread while the daemon reads.

- `sessions`: one row per session (a file, or a row of an agent's database), kept for every
  session of every agent (the list works with search off).
- `messages`: FTS5 over what the person and the agent wrote, filled only while search is on and
  only for sessions inside the history window. Tool output is not indexed (orca:
  tmp/orca/src/shared/ai-vault/search/ai-vault-search-types.ts:12-16).

Words: unicode61 folds case and accents; every word of the query must match, the last letters of
a word may be left out (`time` finds `timeout`), a quoted phrase must match as written. camelCase
names are also indexed by their parts (`loginTimeout` is found by `timeout`), orca splits
identifiers the same way (session-search-identifier-split.ts). `repo:` and `path:` narrow by
project name and folder (ai-vault-search-query-operators.ts:15-51).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pepo.contracts.paths import private_file
from pepo.usage import scanner as usage_scanner

from . import transcripts
from .sources import Candidate

log = logging.getLogger("pepo.sessions")

SCHEMA_VERSION = 1
ROWS_PER_SESSION = 1_000_000  # FTS rowid = session num * this + sequence
CHUNK = 6000  # a long message is indexed in pieces of about this many characters
MARK_OPEN, MARK_CLOSE = "«", "»"
SNIPPET_CHARS = 240  # what one result line can show; a match is never cut out of it

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
  num           INTEGER PRIMARY KEY AUTOINCREMENT,
  id            TEXT NOT NULL UNIQUE,
  agent         TEXT NOT NULL,
  session_id    TEXT NOT NULL,
  path          TEXT NOT NULL UNIQUE,
  cwd           TEXT,
  branch        TEXT,
  model         TEXT,
  title         TEXT NOT NULL DEFAULT '',
  title_kind    TEXT NOT NULL DEFAULT 'fallback',
  created_at    INTEGER,
  updated_at    INTEGER,
  modified_at   INTEGER NOT NULL,
  size          INTEGER NOT NULL,
  mtime_ns      INTEGER NOT NULL,
  message_count INTEGER NOT NULL DEFAULT 0,
  total_tokens  INTEGER NOT NULL DEFAULT 0,
  indexed       INTEGER NOT NULL DEFAULT 0,
  messages      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_at);
CREATE VIRTUAL TABLE IF NOT EXISTS messages USING fts5(
  text, parts, role UNINDEXED, idx UNINDEXED, at UNINDEXED,
  tokenize = 'unicode61 remove_diacritics 2'
);
"""

_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]{2,63}")
_CAMEL_SPLIT = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
_OPERATOR = re.compile(r"(repo|path):", re.I)


def connect(path: Path) -> sqlite3.Connection:
    # the searchable copy of transcripts the agents keep 0600: never wider than they are
    private_file(path)
    conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
    return conn


def fts_available() -> bool:
    try:
        sqlite3.connect(":memory:").execute("CREATE VIRTUAL TABLE t USING fts5(a)")
    except sqlite3.Error:
        return False
    return True


# ------------------------------------------------------------------ files


def identifier_parts(text: str) -> str:
    """camelCase words as their parts, for the `parts` column."""
    found: list[str] = []
    for word in sorted(set(_WORD.findall(text))):
        pieces = _CAMEL_SPLIT.findall(word)
        if len(pieces) > 1:
            found += [p for p in pieces if len(p) > 1]
    return " ".join(found)


def chunks(text: str) -> list[str]:
    if len(text) <= CHUNK:
        return [text]
    out, start = [], 0
    while start < len(text):
        end = min(len(text), start + CHUNK)
        if end < len(text):
            cut = text.rfind(" ", start + CHUNK // 2, end)
            end = cut if cut > start else end
        out.append(text[start:end])
        start = end
    return out


@dataclass
class ScanResult:
    seen: int = 0
    changed: int = 0
    removed: int = 0
    indexed: int = 0
    errors: int = 0


def scan(
    db_path: Path,
    found: dict[str, list[Candidate]],
    *,
    search: bool,
    history_days: int | None,
    now: float | None = None,
) -> ScanResult:
    """Bring the list (and, with `search`, the index) up to date. Runs in a worker thread with its
    own connection. Each session is one transaction, so a stop in the middle loses nothing.
    `found` is what pepo.sessions.sources.discover saw: per agent its session files and database
    rows, each with the size and time that say whether it changed."""
    conn = connect(db_path)
    res = ScanResult()
    cutoff_ns = None
    if history_days:
        cutoff_ns = int(((now or time.time()) - history_days * 86_400) * 1e9)
    try:
        known = {r["path"]: r for r in conn.execute("SELECT * FROM sessions")}
        present: set[str] = set()
        for agent, candidates in found.items():
            for st in candidates:
                path = st.path
                present.add(path)
                res.seen += 1
                want_index = search and (cutoff_ns is None or st.mtime_ns >= cutoff_ns)
                row = known.get(path)
                same = row is not None and row["size"] == st.size and row["mtime_ns"] == st.mtime_ns
                if same and bool(row["indexed"]) == want_index:
                    continue
                try:
                    t = transcripts.parse(agent, path)
                except Exception as e:
                    # unreadable, or a file that is not a listed session (a child session, a
                    # newer format): it leaves the list rather than showing a stale row. Any
                    # error, not only the expected ones: one file with values of a kind a
                    # parser did not foresee must not stop the list of every other agent
                    if not isinstance(e, (OSError, ValueError, KeyError)):
                        log.warning("a %s session could not be read (%s)", agent, type(e).__name__)
                    res.errors += 1
                    present.discard(path)
                    continue
                _store(conn, t, st, want_index)
                time.sleep(usage_scanner.PAUSE_S)  # let the daemon's own thread run between files
                res.changed += 1
                res.indexed += int(want_index)
        for path, row in known.items():
            if path not in present:  # the person deleted the session: it leaves the list
                conn.execute("BEGIN IMMEDIATE")
                _drop_messages(conn, row["num"])
                conn.execute("DELETE FROM sessions WHERE num=?", (row["num"],))
                conn.execute("COMMIT")
                res.removed += 1
        conn.execute(
            "INSERT INTO meta(key, value) VALUES ('last_scan_at', ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(int((now or time.time()) * 1000)),),
        )
    finally:
        conn.close()
    return res


def _drop_messages(conn: sqlite3.Connection, num: int) -> None:
    conn.execute(
        "DELETE FROM messages WHERE rowid >= ? AND rowid < ?",
        (num * ROWS_PER_SESSION, (num + 1) * ROWS_PER_SESSION),
    )


def _store(conn: sqlite3.Connection, t: transcripts.Transcript, st: Candidate, index: bool) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        # orca lists a session once per file (its row id holds the path). pepo's short id is
        # "<agent>:<session id>"; a second file with the same session id (a copy in another
        # project folder, an archived twin) gets the path's hash added, so both stay listed.
        row_id = f"{t.agent}:{t.session_id}"
        if conn.execute(
            "SELECT 1 FROM sessions WHERE id=? AND path<>?", (row_id, t.path)
        ).fetchone():
            row_id += ":" + hashlib.sha1(t.path.encode()).hexdigest()[:8]
        conn.execute(
            "INSERT INTO sessions(id, agent, session_id, path, cwd, branch, model, title, title_kind,"
            " created_at, updated_at, modified_at, size, mtime_ns, message_count, total_tokens)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET"
            " id=excluded.id, agent=excluded.agent, session_id=excluded.session_id,"
            " cwd=excluded.cwd,"
            " branch=excluded.branch, model=excluded.model, title=excluded.title,"
            " title_kind=excluded.title_kind, created_at=excluded.created_at,"
            " updated_at=excluded.updated_at, modified_at=excluded.modified_at, size=excluded.size,"
            " mtime_ns=excluded.mtime_ns, message_count=excluded.message_count,"
            " total_tokens=excluded.total_tokens",
            (
                row_id,
                t.agent,
                t.session_id,
                t.path,
                t.cwd,
                t.branch,
                t.model,
                t.title,
                t.title_kind,
                t.created_at,
                t.updated_at,
                st.mtime_ns // 1_000_000,
                st.size,
                st.mtime_ns,
                t.message_count,
                t.total_tokens,
            ),
        )
        num = conn.execute("SELECT num FROM sessions WHERE path=?", (t.path,)).fetchone()[0]
        _drop_messages(conn, num)
        seq = 0
        if index:
            rows = []
            for idx, m in enumerate(t.messages):
                if m.role not in ("user", "assistant"):
                    continue
                for piece in chunks(m.text):
                    if seq >= ROWS_PER_SESSION - 1:
                        break
                    rows.append(
                        (
                            num * ROWS_PER_SESSION + seq,
                            piece,
                            identifier_parts(piece),
                            m.role,
                            idx,
                            m.at,
                        )
                    )
                    seq += 1
            conn.executemany(
                "INSERT INTO messages(rowid, text, parts, role, idx, at) VALUES (?,?,?,?,?,?)", rows
            )
        conn.execute(
            "UPDATE sessions SET indexed=?, messages=? WHERE num=?", (int(index), seq, num)
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def clear_index(conn: sqlite3.Connection) -> None:
    """Remove the searchable copy; the session list stays."""
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DELETE FROM messages")
    conn.execute("UPDATE sessions SET indexed=0, messages=0")
    conn.execute("COMMIT")
    conn.execute("INSERT INTO messages(messages) VALUES ('optimize')")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("VACUUM")
    # VACUUM writes the emptied pages to the WAL; until they are checkpointed the main file
    # still holds the old text. "Cleared" has to mean the bytes are gone from disk.
    for _ in range(50):
        busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        if not busy:
            break
        time.sleep(0.02)


# ------------------------------------------------------------------ queries


@dataclass
class Query:
    """orca splitAiVaultSearchQuery: the free text as FTS sees it, the same as plain terms, and
    the repo: / path: values."""

    terms: list[tuple[str, bool]]  # (text, quoted)
    repo: list[str]
    path: list[str]

    @property
    def has_text(self) -> bool:
        return bool(self.terms)

    def fts(self) -> str:
        """Every term must match; an unquoted term also matches as the start of a longer word."""
        parts = []
        for text, quoted in self.terms:
            safe = text.replace('"', '""')
            parts.append(f'"{safe}"' if quoted else f'"{safe}"*')
        return " ".join(parts)


def split_query(query: str) -> Query:
    """ai-vault-search-query-operators.ts:15-51. An operator counts only at the start of a word,
    so `myrepo:x` and `https://h/path:x` stay text."""
    terms: list[tuple[str, bool]] = []
    repo: list[str] = []
    path: list[str] = []
    i, n = 0, len(query)

    def read(at: int) -> tuple[str, int, bool]:
        if at < n and query[at] in "\"'":
            close = query.find(query[at], at + 1)
            if close != -1:
                return query[at + 1 : close], close + 1, True
        end = at
        while end < n and not query[end].isspace():
            end += 1
        return query[at:end], end, False

    while i < n:
        if query[i].isspace():
            i += 1
            continue
        op = _OPERATOR.match(query, i)
        if op:
            value, i, _quoted = read(op.end())
            if value.strip():
                (repo if op.group(1).lower() == "repo" else path).append(value.strip())
            continue
        value, i, quoted = read(i)
        value = value.strip()
        # a term with no letter or digit has nothing FTS could match
        if value and any(ch.isalnum() for ch in value):
            terms.append((value, quoted))
    return Query(terms, repo, path)


def clip_snippet(text: str, limit: int = SNIPPET_CHARS) -> str:
    """FTS counts a snippet in tokens, and one token can be megabytes (pasted base64, a minified
    bundle). Keep `limit` characters around the first match, with … where text was cut."""
    if len(text) <= limit:
        return text
    at = text.find(MARK_OPEN)
    if at < 0:
        return text[: limit - 1] + "…"
    end = text.find(MARK_CLOSE, at)
    end = at if end < 0 else end + len(MARK_CLOSE)
    if end - at >= limit:  # the match itself is the long token
        inner = text[at + len(MARK_OPEN) : at + limit - 2]
        return ("…" if at else "") + MARK_OPEN + inner + "…" + MARK_CLOSE
    start = max(0, min(at - (limit - (end - at)) // 3, len(text) - limit))
    stop = min(len(text), start + limit)
    return ("…" if start else "") + text[start:stop] + ("…" if stop < len(text) else "")


def search_rows(conn: sqlite3.Connection, q: Query, limit: int = 5000) -> list[dict[str, Any]]:
    """Matching messages, best first: the session num, the message, a snippet with the match
    between « and »."""
    if not q.has_text:
        return []
    try:
        rows = conn.execute(
            "SELECT rowid, role, idx, at,"
            f" snippet(messages, 0, '{MARK_OPEN}', '{MARK_CLOSE}', '…', 18) AS snip,"
            " bm25(messages, 1.0, 0.5) AS rank"
            " FROM messages WHERE messages MATCH ? ORDER BY rank LIMIT ?",
            (q.fts(), limit),
        ).fetchall()
    except sqlite3.OperationalError:
        return []  # a query FTS cannot read matches nothing
    return [
        {
            "num": r["rowid"] // ROWS_PER_SESSION,
            "role": r["role"],
            "idx": r["idx"],
            "at": r["at"],
            "snippet": clip_snippet(" ".join(r["snip"].split())),
            "rank": r["rank"],
        }
        for r in rows
    ]


def stats(conn: sqlite3.Connection, db_path: Path) -> dict[str, Any]:
    total, indexed, messages = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(indexed),0), COALESCE(SUM(messages),0) FROM sessions"
    ).fetchone()
    last = conn.execute("SELECT value FROM meta WHERE key='last_scan_at'").fetchone()
    size = 0
    for suffix in ("", "-wal"):
        try:
            size += os.path.getsize(str(db_path) + suffix)
        except OSError:
            pass
    return {
        "sessions": total,
        "indexed_sessions": indexed,
        "indexed_messages": messages,
        "last_scan_at": int(last[0]) if last else None,
        "size_bytes": size,
    }
