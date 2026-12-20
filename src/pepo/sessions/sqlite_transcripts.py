"""Sessions that live as rows of an agent's SQLite store: OpenCode (v1 `session`, v2
`session_v2`), ZCode, Hermes and Devin. A session of these has no file of its own, so pepo names
it as orca does, "<database path>#<session id>" (tmp/orca/src/shared/agent-session/lifecycle/
provider-handles/opencode-sqlite-session-path.ts:9-37).

Every database is opened read-only and closed at once: the agent's own store is never written,
and a column or table a release does not have is asked for first, as orca's readers do
(tmp/orca/src/main/ai-vault/scanners/opencode/sqlite/, opencode2/, hermes/, devin/).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from typing import Any

from pepo.usage.records import parse_time

from .more_transcripts import Titles, _n, _rec, _s, add, opencode_tool_parts, token_total
from .transcripts import Message, Transcript, _stamp, title_of

SEP = "#"
OPENCODE_DB = re.compile(r"^opencode(?:-[a-z0-9_.-]+)?\.db$")
# opencode-v2-only stores: the beta channel's database holds only session_v2 rows
DB_NAMES = {"zcode": "db.sqlite", "hermes": "state.db", "devin": "sessions.db"}
# hermes/hermes-state-db-conversations.ts:8-15: a parent that ended like this was reset, not
# continued
HERMES_RESET_ENDS = frozenset(
    {"session_reset", "session_switch", "idle", "daily", "suspended", "resume_pending_expired"}
)


@dataclass(frozen=True)
class Row:
    """One listed session: its synthetic path and when it last changed (ms)."""

    path: str
    changed_ms: int


def join(db_path: str, session_id: str) -> str:
    return f"{db_path}{SEP}{session_id}"


def split(path: str, agent: str | None = None) -> tuple[str, str] | None:
    """(database, session id) of a synthetic path; None for a real file path."""
    at = path.rfind(SEP)
    if at <= 0 or at == len(path) - 1:
        return None
    db, sid = path[:at], path[at + 1 :]
    name = os.path.basename(db).lower()
    if agent in ("opencode", "opencode2"):
        ok = bool(OPENCODE_DB.match(name))
    elif agent in DB_NAMES:
        ok = name == DB_NAMES[agent]
    else:
        ok = bool(OPENCODE_DB.match(name)) or name in DB_NAMES.values()
    return (db, sid) if ok else None


def _open(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
    conn.row_factory = sqlite3.Row
    return conn


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _cols(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _obj(text: Any) -> dict[str, Any]:
    if not isinstance(text, str):
        return {}
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _changed(row: sqlite3.Row) -> int:
    updated = row["time_updated"]
    return int(
        updated if isinstance(updated, (int, float)) and updated > 0 else row["time_created"]
    )


def _model_id(text: Any) -> str | None:
    """A bare id, or JSON with id / modelID (opencode2/session-scanner-opencode2-sqlite.ts:
    125-148)."""
    value = _s(text)
    if not value:
        return None
    if not value.startswith("{"):
        return value
    record = _obj(value)
    return _s(record.get("id")) or _s(record.get("modelID"))


def _session_tokens(row: sqlite3.Row, cols: set[str]) -> int:
    names = (
        "tokens_input",
        "tokens_output",
        "tokens_reasoning",
        "tokens_cache_read",
        "tokens_cache_write",
    )
    return int(sum(_n(row[n]) for n in names if n in cols))


# ------------------------------------------------------------------ OpenCode v1 and ZCode


def _can_list_v1(conn: sqlite3.Connection, tables: set[str]) -> bool:
    return "session" in tables and {"time_created", "time_updated"} <= _cols(conn, "session")


def _can_list_v2(conn: sqlite3.Connection, tables: set[str]) -> bool:
    return "session_v2" in tables and {"time_created", "time_updated"} <= _cols(conn, "session_v2")


def _v1_migrated_at(conn: sqlite3.Connection, tables: set[str]) -> int | None:
    """When OpenCode 2 finished importing the v1 rows (opencode-sqlite-list.ts:60-93): rows from
    before that are listed from session_v2, so the stale v1 copies are left out."""
    if "kv" not in tables or not {"key", "value", "time_updated"} <= _cols(conn, "kv"):
        return None
    row = conn.execute(
        "SELECT value, time_updated FROM kv WHERE key = 'migration.v1-v2' LIMIT 1"
    ).fetchone()
    if row is None or not isinstance(row["time_updated"], (int, float)):
        return None
    return int(row["time_updated"]) if _obj(row["value"]).get("phase") == "completed" else None


def list_opencode(db_path: str, agent: str = "opencode") -> list[Row]:
    """Top-level, not archived sessions of a v1 store (opencode/sqlite/
    session-scanner-opencode-sqlite-list.ts:29-58). `agent` is "opencode" or "zcode"."""
    with closing(_open(db_path)) as conn:
        tables = _tables(conn)
        if not _can_list_v1(conn, tables):
            return []
        cols = _cols(conn, "session")
        where = ["1=1"]
        params: list[Any] = []
        if "parent_id" in cols:
            where.append("parent_id IS NULL")
        if "time_archived" in cols:
            where.append("time_archived IS NULL")
        if agent == "opencode":
            if _can_list_v2(conn, tables):
                where.append(
                    "NOT EXISTS (SELECT 1 FROM session_v2 WHERE session_v2.id = session.id)"
                )
            migrated = _v1_migrated_at(conn, tables)
            if migrated is not None:
                where.append("(time_created > ? OR time_updated > ?)")
                params += [migrated, migrated]
        rows = conn.execute(
            f"SELECT id, time_created, time_updated FROM session WHERE {' AND '.join(where)}",
            params,
        ).fetchall()
    return [Row(join(db_path, r["id"]), _changed(r)) for r in rows if isinstance(r["id"], str)]


def list_opencode2(db_path: str) -> list[Row]:
    """opencode2/session-scanner-opencode2-sqlite-list.ts:37-52."""
    with closing(_open(db_path)) as conn:
        tables = _tables(conn)
        if not _can_list_v2(conn, tables):
            return []
        cols = _cols(conn, "session_v2")
        where = ["1=1"]
        if "parent_id" in cols:
            where.append("parent_id IS NULL")
        if "time_archived" in cols:
            where.append("time_archived IS NULL")
        rows = conn.execute(
            f"SELECT id, time_created, time_updated FROM session_v2 WHERE {' AND '.join(where)}"
        ).fetchall()
    return [Row(join(db_path, r["id"]), _changed(r)) for r in rows if isinstance(r["id"], str)]


def _order(agent: str, cols: set[str], table: str, alias: str) -> str:
    """zcodeTranscriptOrder (zcode/session-scanner-zcode-order.ts): ZCode orders imported and
    forked transcripts by `sequence`, rows without one last."""
    sequenced = agent == "zcode" and "sequence" in cols
    seq = f"{alias}.sequence IS NULL ASC, {alias}.sequence ASC, " if sequenced else ""
    if table == "message":
        tie = "rowid" if sequenced else "id"
    else:
        tie = "id" if sequenced else "rowid"
    return f"{seq}{alias}.time_created ASC, {alias}.{tie} ASC"


def parse_opencode(path: str, *, tools: bool = False, agent: str = "opencode") -> Transcript:
    """A v1 session: the row, then every user and assistant message with its parts in turn order
    (opencode/sqlite/session-scanner-opencode-sqlite.ts:63-87, -capture.ts:96-112). ZCode marks
    some messages hidden; they are never read (zcode/session-scanner-zcode-visibility.ts)."""
    found = split(path, agent)
    if found is None:
        raise ValueError("not a database session")
    db_path, sid = found
    with closing(_open(db_path)) as conn:
        tables = _tables(conn)
        if not _can_list_v1(conn, tables):
            raise ValueError("no session table")
        cols = _cols(conn, "session")
        wanted = ("title", "directory", "model") + tuple(c for c in cols if c.startswith("tokens_"))
        select = ", ".join(c for c in wanted if c in cols)
        row = conn.execute(
            f"SELECT id, time_created, time_updated{', ' + select if select else ''}"
            " FROM session WHERE id = ? LIMIT 1",
            (sid,),
        ).fetchone()
        if row is None:
            raise ValueError("session not found")
        t = Transcript(agent, sid, path)
        titles = Titles()
        titles.name(row["title"] if "title" in cols else None)
        t.cwd = _s(row["directory"]) if "directory" in cols else None
        t.model = _model_id(row["model"]) if "model" in cols else None
        t.total_tokens = _session_tokens(row, cols)
        _stamp(t, parse_time(row["time_created"]))
        _stamp(t, parse_time(row["time_updated"]))
        mcols = _cols(conn, "message") if "message" in tables else set()
        pcols = _cols(conn, "part") if "part" in tables else set()
        readable = {"id", "session_id", "data", "time_created"} <= mcols and {
            "message_id",
            "data",
            "time_created",
        } <= pcols
        if readable:
            hidden = (
                " AND COALESCE(json_extract(m.data, '$.semantics.transcriptVisibility'),"
                " 'visible') != 'hidden'"
                if agent == "zcode"
                else ""
            )
            rows = conn.execute(
                "SELECT m.id AS mid, json_extract(m.data, '$.role') AS role, m.data AS mdata,"
                " m.time_created AS at, p.data AS pdata FROM message m"
                " LEFT JOIN part p ON p.message_id = m.id"
                f" WHERE m.session_id = ?{hidden}"
                " AND json_extract(m.data, '$.role') IN ('user','assistant')"
                f" ORDER BY {_order(agent, mcols, 'message', 'm')},"
                f" {_order(agent, pcols, 'part', 'p')}",
                (sid,),
            ).fetchall()
            current: str | None = None
            role = "user"
            at: int | None = None
            content: list[dict[str, Any]] = []
            data: dict[str, Any] = {}

            def flush() -> None:
                if current is None:
                    return
                text = add(t, role, content, at, tools, count=True)
                if role == "user":
                    summary = _rec(data.get("summary"))
                    titles.prompt(text or _s(summary.get("title")) or _s(summary.get("body")))
                else:
                    t.model = t.model or _s(data.get("modelID"))
                    if not t.total_tokens:
                        t.total_tokens += token_total(data.get("tokens"))

            for r in rows:
                if r["mid"] != current:
                    flush()
                    current, role, at = r["mid"], r["role"], parse_time(r["at"])
                    content, data = [], _obj(r["mdata"])
                part = _obj(r["pdata"])
                if part.get("type") == "tool":
                    content += opencode_tool_parts(part)
                elif part.get("type") == "text":
                    content.append(part)
            flush()
    titles.into(t)
    return t


def parse_zcode(path: str, *, tools: bool = False) -> Transcript:
    return parse_opencode(path, tools=tools, agent="zcode")


def parse_opencode2(path: str, *, tools: bool = False) -> Transcript:
    """A v2 session: session_v2 and its session_message rows by time and sequence
    (opencode2/session-scanner-opencode2-sqlite.ts:98-124,195-226, -message.ts:10-55). A message
    is `text`, or `content` with text and tool items; some releases keep the items in
    session_part instead."""
    found = split(path, "opencode2")
    if found is None:
        raise ValueError("not a database session")
    db_path, sid = found
    with closing(_open(db_path)) as conn:
        tables = _tables(conn)
        if not _can_list_v2(conn, tables):
            raise ValueError("no session_v2 table")
        cols = _cols(conn, "session_v2")
        wanted = ("title", "directory", "model") + tuple(c for c in cols if c.startswith("tokens_"))
        select = ", ".join(c for c in wanted if c in cols)
        row = conn.execute(
            f"SELECT id, time_created, time_updated{', ' + select if select else ''}"
            " FROM session_v2 WHERE id = ? LIMIT 1",
            (sid,),
        ).fetchone()
        if row is None:
            raise ValueError("session not found")
        t = Transcript("opencode2", sid, path)
        titles = Titles()
        titles.name(row["title"] if "title" in cols else None)
        t.cwd = _s(row["directory"]) if "directory" in cols else None
        t.model = _model_id(row["model"]) if "model" in cols else None
        t.total_tokens = _session_tokens(row, cols)
        _stamp(t, parse_time(row["time_created"]))
        _stamp(t, parse_time(row["time_updated"]))
        mcols = _cols(conn, "session_message") if "session_message" in tables else set()
        if {"id", "session_id", "type", "data", "time_created", "seq"} <= mcols:
            pcols = _cols(conn, "session_part") if "session_part" in tables else set()
            has_parts = {"message_id", "data"} <= pcols
            order = "time_created, id" if "time_created" in pcols else "rowid"
            for m in conn.execute(
                "SELECT id, type, data, time_created FROM session_message WHERE session_id = ?"
                " AND type IN ('user','assistant','tool') ORDER BY time_created, seq",
                (sid,),
            ):
                data = _obj(m["data"])
                content: Any = (
                    data.get("content") if isinstance(data.get("content"), list) else None
                )
                if content is None:
                    text = data.get("text")
                    content = (
                        "\n".join(p for p in text if isinstance(p, str))
                        if isinstance(text, list)
                        else text
                    )
                if content is None and has_parts:
                    content = [
                        _obj(p["data"])
                        for p in conn.execute(
                            f"SELECT data FROM session_part WHERE message_id = ? ORDER BY {order}",
                            (m["id"],),
                        )
                    ]
                if isinstance(content, list):
                    flat: list[Any] = []
                    for item in content:
                        if isinstance(item, dict) and item.get("type") == "tool":
                            state = _rec(item.get("state"))
                            flat.append(
                                {
                                    "type": "tool_use",
                                    "name": item.get("name"),
                                    "input": state.get("input"),
                                }
                            )
                            outcome = state.get("content")
                            flat.append(
                                {
                                    "type": "tool_result",
                                    "content": outcome if isinstance(outcome, (str, list)) else "",
                                }
                            )
                        else:
                            flat.append(item)
                    content = flat
                role = m["type"]
                text = add(
                    t, role, content, parse_time(m["time_created"]), tools, count=role != "tool"
                )
                if role == "user":
                    titles.prompt(text)
    titles.into(t)
    return t


# ------------------------------------------------------------------ Hermes

HERMES_SESSION_COLUMNS = (
    "id",
    "parent_session_id",
    "started_at",
    "source",
    "session_key",
    "model",
    "model_config",
    "cwd",
    "title",
    "ended_at",
    "end_reason",
    "last_activity_at",
    "hidden",
    "archived",
)


def _hermes_rows(conn: sqlite3.Connection) -> dict[str, dict[str, Any]] | None:
    """Every session row with the columns this release has (hermes/hermes-state-db-schema.ts:
    4-21,74-92); None when the file is not a Hermes session store."""
    tables = _tables(conn)
    if not {"sessions", "messages"} <= tables:
        return None
    cols = _cols(conn, "sessions")
    mcols = _cols(conn, "messages")
    if not {"id", "parent_session_id", "started_at"} <= cols:
        return None
    if not {"id", "session_id", "role", "content", "timestamp"} <= mcols:
        return None
    select = ", ".join(c if c in cols else f"NULL AS {c}" for c in HERMES_SESSION_COLUMNS)
    return {r["id"]: dict(r) for r in conn.execute(f"SELECT {select} FROM sessions")}


def _markers(row: dict[str, Any]) -> tuple[bool, bool, bool]:
    config = _obj(row.get("model_config"))
    return (
        config.get("_branched_from") is not None,
        config.get("_reset_from") is not None,
        config.get("_delegate_from") is not None,
    )


def _is_reset_child(row: dict[str, Any], parent: dict[str, Any] | None) -> bool:
    return _markers(row)[1] or (
        parent is not None
        and (parent.get("end_reason") or "") in HERMES_RESET_ENDS
        and bool(row.get("session_key"))
        and row.get("session_key") == parent.get("session_key")
    )


def _is_branch_child(row: dict[str, Any], parent: dict[str, Any] | None) -> bool:
    return _markers(row)[0] or (
        parent is not None
        and parent.get("end_reason") == "branched"
        and parent.get("ended_at") is not None
        and (row.get("started_at") or 0) >= parent["ended_at"]
    )


def _is_continuation(child: dict[str, Any], parent: dict[str, Any]) -> bool:
    """A compression rotated the conversation into `child` (hermes-state-db-conversations.ts:
    65-74)."""
    branched, _reset, delegated = _markers(child)
    return (
        parent.get("end_reason") == "compression"
        and not branched
        and not delegated
        and not _is_reset_child(child, parent)
        and child.get("source") != "tool"
    )


def _hermes_chain(root: dict[str, Any], rows: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """The listed segment and the continuation each compression rotated into, oldest first."""
    children: dict[str, list[dict[str, Any]]] = {}
    for row in rows.values():
        if row.get("parent_session_id"):
            children.setdefault(row["parent_session_id"], []).append(row)

    def rank(r: dict[str, Any]) -> tuple[Any, ...]:
        # Hermes' own order: one that compressed again, else an open one, else the most recent
        kind = 0 if r.get("end_reason") == "compression" else 1 if r.get("ended_at") is None else 2
        activity = max(r.get("last_activity_at") or 0, r.get("started_at") or 0)
        return (kind, -activity, -(r.get("started_at") or 0), r["id"])

    chain, seen, row = [root], {root["id"]}, root
    while row.get("end_reason") == "compression":
        nexts = sorted(
            (c for c in children.get(row["id"], []) if _is_continuation(c, row)), key=rank
        )
        if not nexts or nexts[0]["id"] in seen:
            break
        row = nexts[0]
        seen.add(row["id"])
        chain.append(row)
    return chain


def _hermes_listable(row: dict[str, Any], rows: dict[str, dict[str, Any]]) -> bool:
    """hermes-state-db-conversations.ts:211-227: a conversation's first segment, a branch or a
    reset; never a delegated run, a tool session, a hidden or an archived one."""
    parent = rows.get(row.get("parent_session_id") or "")
    if row.get("parent_session_id") and parent is not None and _is_continuation(row, parent):
        return False
    listable = (
        not row.get("parent_session_id")
        or _is_branch_child(row, parent)
        or _is_reset_child(row, parent)
    )
    return (
        listable
        and not _markers(row)[2]
        and row.get("source") != "tool"
        and not int(row.get("hidden") or 0)
        and not int(row.get("archived") or 0)
    )


def list_hermes(db_path: str) -> list[Row]:
    with closing(_open(db_path)) as conn:
        rows = _hermes_rows(conn)
    if rows is None:
        return []
    out = []
    for row in rows.values():
        if not _hermes_listable(row, rows):
            continue
        chain = _hermes_chain(row, rows)
        changed = max(
            max(parse_time(r.get("last_activity_at")) or 0, parse_time(r.get("started_at")) or 0)
            for r in chain
        )
        out.append(Row(join(db_path, row["id"]), changed))
    return out


def _hermes_content(value: Any) -> Any:
    """A message body: text, or "\\0json:" + a JSON array of parts with images left out
    (hermes/hermes-state-db-messages.ts:15-21)."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str) and value.startswith("\x00json:"):
        try:
            items = json.loads(value[6:])
        except ValueError:
            return value[6:]
        return [i for i in items if not (isinstance(i, dict) and i.get("type") == "image_url")]
    return value


def parse_hermes(path: str, *, tools: bool = False) -> Transcript:
    """One conversation: its first segment and the segments compression continued it in
    (hermes/session-scanner-hermes-sqlite.ts:52-66,212-276). The profile is the folder of the
    state.db, so `hermes --resume` is run for that profile (pepo.sessions.sources)."""
    found = split(path, "hermes")
    if found is None:
        raise ValueError("not a database session")
    db_path, sid = found
    with closing(_open(db_path)) as conn:
        rows = _hermes_rows(conn)
        if rows is None or sid not in rows:
            raise ValueError("session not found")
        chain = _hermes_chain(rows[sid], rows)
        t = Transcript("hermes", sid, path)
        titles = Titles()
        for segment in reversed(chain):  # the newest segment's name stands for the chat
            if title_of(segment.get("title") or ""):
                titles.name(segment["title"])
                break
        for segment in chain:
            cwd = _s(segment.get("cwd")) or _s(_obj(segment.get("model_config")).get("cwd"))
            if cwd:
                t.cwd = cwd
                break
        t.model = _s(chain[-1].get("model"))
        for segment in chain:
            _stamp(t, parse_time(segment.get("started_at")))
            _stamp(t, parse_time(segment.get("last_activity_at")))
        mcols = _cols(conn, "messages")
        extra = "".join(
            f", m.{c}" if c in mcols else f", NULL AS {c}"
            for c in ("tool_calls", "reasoning", "active", "display_metadata")
        )
        for segment in chain:
            for m in conn.execute(
                f"SELECT m.role, m.content, m.timestamp{extra} FROM messages m"
                " WHERE m.session_id = ? AND m.role IN ('user','assistant','tool') ORDER BY m.id",
                (segment["id"],),
            ):
                if m["active"] is not None and not m["active"]:
                    continue  # rewound: Hermes no longer shows it
                if _obj(m["display_metadata"]).get("model_only"):
                    continue
                at = parse_time(m["timestamp"])
                _stamp(t, at)
                content = _hermes_content(m["content"])
                role = m["role"]
                if role == "tool":
                    if tools:
                        add(t, "tool", [{"type": "tool_result", "content": content}], at, tools)
                    continue
                text = add(t, role, content, at, tools, count=True)
                if role == "user":
                    titles.prompt(text)
                elif tools:
                    try:
                        calls = json.loads(m["tool_calls"]) if m["tool_calls"] else []
                    except ValueError:
                        calls = []
                    for call in calls if isinstance(calls, list) else []:
                        fn = _rec(_rec(call).get("function"))
                        name = _s(fn.get("name")) or _s(_rec(call).get("name")) or "tool"
                        t.messages.append(
                            Message("tool", f"{name} {fn.get('arguments') or ''}"[:700], at)
                        )
    titles.into(t)
    return t


def hermes_profile(db_path: str) -> str | None:
    """The profile a state.db belongs to: <home>/profiles/<name>/state.db, None for the root."""
    folder = os.path.dirname(db_path)
    if os.path.basename(os.path.dirname(folder)) == "profiles":
        return os.path.basename(folder)
    return None


# ------------------------------------------------------------------ Devin

DEVIN_OPTIONAL = ("working_directory", "title", "model", "created_at", "last_activity_at", "hidden")


def devin_index(db_path: str) -> dict[str, dict[str, Any]]:
    """sessions.db beside Devin's transcripts: per session its folder, title, model, times and
    whether Devin hides it (devin/session-scanner-devin-db.ts:21-29,131-163). Empty when the file
    or its sessions table is not there."""
    if not os.path.isfile(db_path):
        return {}
    try:
        with closing(_open(db_path)) as conn:
            if "sessions" not in _tables(conn):
                return {}
            cols = _cols(conn, "sessions")
            if "id" not in cols:
                return {}
            select = ", ".join(c if c in cols else f"NULL AS {c}" for c in DEVIN_OPTIONAL)
            extra = ", main_chain_id" if "main_chain_id" in cols else ", NULL AS main_chain_id"
            return {
                r["id"]: dict(r)
                for r in conn.execute(f"SELECT id, {select}{extra} FROM sessions")
                if isinstance(r["id"], str)
            }
    except sqlite3.Error:
        return {}


def list_devin(db_path: str) -> list[Row]:
    """Sessions Devin does not hide, for the ones that have no transcript file of their own
    (devin/session-scanner-devin-sqlite.ts:144-150)."""
    out = []
    for sid, row in devin_index(db_path).items():
        if int(_n(row.get("hidden"))):
            continue
        changed = parse_time(row.get("last_activity_at")) or parse_time(row.get("created_at")) or 0
        out.append(Row(join(db_path, sid), changed))
    return out


def parse_devin_db(path: str, *, tools: bool = False) -> Transcript:
    """The session's main chain, read from its head back through each parent node
    (devin/session-scanner-devin-sqlite.ts:185-298): assistant turns and the user turns the
    person typed (metadata.is_user_input)."""
    found = split(path, "devin")
    if found is None:
        raise ValueError("not a database session")
    db_path, sid = found
    row = devin_index(db_path).get(sid)
    if row is None or int(_n(row.get("hidden"))):
        raise ValueError("session not found")
    t = Transcript("devin", sid, path)
    titles = Titles()
    titles.name(_s(row.get("title")))
    t.cwd = _s(row.get("working_directory"))
    t.model = _s(row.get("model"))
    t.created_at = parse_time(row.get("created_at"))
    t.updated_at = parse_time(row.get("last_activity_at")) or t.created_at
    chain: list[tuple[str, Any, int | None]] = []
    with closing(_open(db_path)) as conn:
        if "message_nodes" in _tables(conn):
            seen: set[int] = set()
            node = row.get("main_chain_id")
            while isinstance(node, int) and node not in seen and len(seen) < 100_000:
                seen.add(node)
                r = conn.execute(
                    "SELECT parent_node_id, created_at, chat_message FROM message_nodes"
                    " WHERE session_id = ? AND node_id = ?",
                    (sid, node),
                ).fetchone()
                if r is None:
                    break
                node = r["parent_node_id"]
                message = _obj(r["chat_message"])
                role = message.get("role")
                typed = _rec(message.get("metadata")).get("is_user_input") in (True, 1)
                if role == "assistant" or (role == "user" and typed):
                    chain.append((role, message.get("content"), parse_time(r["created_at"])))
    for role, content, at in reversed(chain):
        text = add(t, role, content, at, tools)
        if text:
            t.message_count += 1
        if role == "user":
            titles.prompt(text)
    titles.into(t)
    return t
