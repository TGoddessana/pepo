"""Putting pepo's servers into an agent's own MCP file and taking them out again, without
touching anything that is the person's.

Ownership is orca's scheme (tmp/orca/src/main/mcp-servers/agent-files/mcp-agent-file-text.ts,
mcp-agent-file-ledger.ts):
- TOML (Codex, Grok): pepo's tables sit in one block between two marker lines,
  `# BEGIN PEPO MCP SERVERS <tag>` and `# END PEPO MCP SERVERS <tag>`, at the end of the file.
  The tag comes from PEPO_HOME, so a second pepo home never claims this one's block. Every byte
  outside the block stays as written.
- JSON (everyone else): JSON cannot carry a marker, so an entry is pepo's only while it still
  holds exactly what pepo wrote, as the ledger (PEPO_HOME/mcp/ledger.json) remembers it. An
  entry the person edited is theirs from then on and is left alone.
- A name the person already uses in that file stays theirs: pepo reports "name-taken" and does
  not write a second one.
- A file that does not parse is left as it is. A file pepo created is removed again once
  nothing but pepo's entries was ever in it.

JSON files are rewritten whole with two-space indents (what the agents themselves write);
comments in a .jsonc file cannot be kept, so such a file is never written ("unreadable").
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pepo.accounts import jsonfile
from pepo.contracts.paths import PepoPaths

from .dialects import AgentSpec, Server, servers_key, to_entry

LEDGER_VERSION = 1
_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


# ------------------------------------------------------------------ ledger


@dataclass
class FileRecord:
    agent: str
    created: bool = False  # no file was there before pepo's first entry
    added_table: bool = False  # the JSON had no servers table before pepo added one
    entries: dict[str, Any] = field(default_factory=dict)  # name -> the value as written


class Ledger:
    """What pepo last wrote into each agent file. Unreadable means "nothing recorded", so the
    worst case leaves an entry behind and never takes one of the person's."""

    def __init__(self, path: Path):
        self.path = path

    def read(self) -> dict[str, FileRecord]:
        data = jsonfile.read_object(self.path)
        if not isinstance(data, dict) or data.get("version") != LEDGER_VERSION:
            return {}
        out: dict[str, FileRecord] = {}
        files = data.get("files")
        for path, rec in files.items() if isinstance(files, dict) else ():
            if isinstance(rec, dict) and isinstance(rec.get("entries"), dict):
                out[path] = FileRecord(
                    agent=str(rec.get("agent", "")),
                    created=bool(rec.get("created")),
                    added_table=bool(rec.get("added_table")),
                    entries=rec["entries"],
                )
        return out

    def write(self, records: dict[str, FileRecord]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.path.parent, 0o700)
        data = {
            "version": LEDGER_VERSION,
            "files": {
                path: {
                    "agent": r.agent,
                    "created": r.created,
                    "added_table": r.added_table,
                    "entries": r.entries,
                }
                for path, r in sorted(records.items())
            },
        }
        # owner-only: it holds copies of entries, which can carry tokens
        jsonfile.write_text_atomic(self.path, jsonfile.dump(data), 0o600)


# ------------------------------------------------------------------ toml


def markers(paths: PepoPaths) -> tuple[str, str]:
    tag = hashlib.sha256(str(paths.home).encode()).hexdigest()[:12]
    return f"# BEGIN PEPO MCP SERVERS {tag}", f"# END PEPO MCP SERVERS {tag}"


def strip_block(text: str, marks: tuple[str, str]) -> str:
    """`text` without pepo's block. A block with no end marker is not pepo's to cut."""
    start, end = marks
    out = text
    while True:
        a = out.find(start)
        if a < 0:
            return out
        b = out.find(end, a)
        if b < 0:
            return out
        tail = out[b + len(end) :]
        tail = tail[1:] if tail.startswith("\n") else tail[2:] if tail.startswith("\r\n") else tail
        head = out[:a]
        # the blank line pepo put before its block goes with it
        if head.endswith("\n\n"):
            head = head[:-1]
        elif head.endswith("\r\n\r\n"):
            head = head[:-2]
        out = head + tail


def toml_string(value: str) -> str:
    out = ['"']
    for ch in value:
        if ch in ('"', "\\"):
            out.append("\\" + ch)
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\r":
            out.append("\\r")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _toml_key(key: str) -> str:
    return key if _BARE_KEY.match(key) else toml_string(key)


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return toml_string(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        inner = ", ".join(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in value.items())
        return "{ " + inner + " }" if inner else "{}"
    return json.dumps(value)


def toml_table(name: str, entry: dict[str, Any], eol: str = "\n") -> str:
    lines = [f"[mcp_servers.{_toml_key(name)}]"]
    lines += [f"{_toml_key(k)} = {_toml_value(v)}" for k, v in entry.items()]
    return eol.join(lines)


def toml_servers(text: str) -> dict[str, Any] | None:
    """The file's mcp_servers table; None when the text is not TOML."""
    try:
        parsed = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError):
        return None
    servers = parsed.get("mcp_servers")
    return servers if isinstance(servers, dict) else {}


def remove_toml_tables(text: str, name: str) -> str | None:
    """`text` without the person's `[mcp_servers.<name>]` table (and its sub-tables), every
    other byte kept (orca: toml-mcp-server-removal.ts). None when it cannot be done exactly: the
    result must parse to the same file minus that one server."""
    try:
        before = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError):
        return None
    quoted = re.escape(name)
    header = re.compile(
        rf"^\s*\[\s*mcp_servers\s*\.\s*(?:{quoted}|\"{quoted}\"|'{quoted}')\s*(?:\.[^\]]*)?\]\s*(?:#.*)?$"
    )
    any_header = re.compile(r"^\s*\[")
    out: list[str] = []
    skipping = False
    for line in text.splitlines(keepends=True):
        if header.match(line.rstrip("\r\n")):
            skipping = True
            continue
        # the table ends at the next table, and at a comment line: a comment below it may
        # belong to what follows (pepo's own marker lines are comments too)
        if skipping and (any_header.match(line) or line.lstrip().startswith("#")):
            skipping = False
        if not skipping:
            out.append(line)
    result = "".join(out)
    try:
        after = tomllib.loads(result)
    except (tomllib.TOMLDecodeError, ValueError):
        return None
    servers = before.get("mcp_servers")
    if not isinstance(servers, dict) or name not in servers:
        return None
    expected = {**before, "mcp_servers": {k: v for k, v in servers.items() if k != name}}
    if not expected["mcp_servers"] and "mcp_servers" not in after:
        expected.pop("mcp_servers")
    return result if after == expected else None


def sync_toml(
    spec: AgentSpec,
    path: Path,
    wanted: dict[str, Server],
    record: FileRecord | None,
    paths: PepoPaths,
) -> tuple[FileRecord | None, dict[str, str]]:
    marks = markers(paths)
    try:
        text: str | None = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = None
    except OSError:
        return record, dict.fromkeys(wanted, "unreadable")
    if text is None and not wanted:
        return None, {}
    base = strip_block(text or "", marks)
    existing = toml_servers(base)
    if existing is None:
        return record, dict.fromkeys(wanted, "unreadable")
    status: dict[str, str] = {}
    adding: dict[str, dict[str, Any]] = {}
    for name, server in wanted.items():
        if name in existing:
            status[name] = "name-taken"
        else:
            adding[name] = to_entry(spec, server)
            status[name] = "written"
    new = base
    if adding:
        eol = "\r\n" if "\r\n" in base else "\n"
        tables = (eol + eol).join(toml_table(n, e, eol) for n, e in adding.items())
        lead = "" if not base else eol if base.endswith("\n") else eol + eol
        new = f"{base}{lead}{marks[0]}{eol}{tables}{eol}{marks[1]}{eol}"
        if toml_servers(new) is None:
            return record, dict.fromkeys(wanted, "unreadable")
    created = text is None or bool(record and record.created)
    if not adding and created and not new.strip():
        with contextlib.suppress(OSError):
            path.unlink()  # a file pepo made, with nothing of the person's in it
        return None, status
    if new != (text or ""):
        try:
            # the version before pepo's change stays beside the file as <name>.bak, as orca
            # keeps one (tmp/orca/src/main/mcp-servers/agent-configs/agent-config-file-write.ts:
            # 67-81,142-150)
            # (not for a file pepo made itself: nothing of the person's began in it)
            jsonfile.write_text_atomic(path, new, backup=not created)
        except jsonfile.BackupRefused:
            return record, dict.fromkeys(wanted, "unreadable")
    if not adding:
        return None, status
    return FileRecord(spec.id, created=created, entries=adding), status


# ------------------------------------------------------------------ json


def _table(data: dict[str, Any], key: tuple[str, ...], create: bool) -> dict[str, Any] | None | str:
    """The servers object at `key`: the dict, None when absent (and not created), "bad" when
    something else sits there."""
    node: Any = data
    for part in key:
        if not isinstance(node, dict):
            return "bad"
        if part not in node:
            if not create:
                return None
            node[part] = {}
        node = node[part]
    return node if isinstance(node, dict) else "bad"


def sync_json(
    spec: AgentSpec,
    path: Path,
    wanted: dict[str, Server],
    record: FileRecord | None,
    *,
    claude_lock: bool = False,
) -> tuple[FileRecord | None, dict[str, str]]:
    status: dict[str, str] = {}
    written: dict[str, Any] = {}
    state = {"added_table": bool(record and record.added_table)}
    owned = dict(record.entries) if record else {}
    if not wanted and not owned:
        return None, {}
    existed = path.exists()

    def change(data: dict[str, Any]) -> dict[str, Any] | None:
        status.clear()
        written.clear()
        key = servers_key(spec, data)
        had_table = _table(data, key, create=False)
        table = _table(data, key, create=bool(wanted))
        if table == "bad":
            status.update(dict.fromkeys(wanted, "unreadable"))
            return None
        if table is None:
            return None
        assert isinstance(table, dict)
        if had_table is None:
            state["added_table"] = True
        for name, value in owned.items():
            if name in table and table[name] == value:
                del table[name]  # still exactly what pepo wrote: pepo's to change
        for name, server in wanted.items():
            entry = to_entry(spec, server, key)
            if name in table and table[name] != entry:
                status[name] = "name-taken"
                continue
            table[name] = entry
            written[name] = entry
            status[name] = "written"
        if not table and state["added_table"]:
            parent: Any = data
            for part in key[:-1]:
                parent = parent[part]
            del parent[key[-1]]
            if len(key) > 1 and not data.get(key[0]):
                del data[key[0]]
        return data

    # the version before pepo's change stays beside the person's file as <name>.bak (orca:
    # agent-config-file-write.ts:67-81); a file pepo made itself gets none
    outcome = jsonfile.update_object(
        path,
        change,
        create=bool(wanted),
        claude_lock=claude_lock,
        backup=not (record and record.created),
    )
    if outcome in ("unreadable", "locked"):
        return record, dict.fromkeys(wanted, outcome)
    if outcome == "missing":
        return None, status
    created = (not existed) or bool(record and record.created)
    if not written:
        if created and jsonfile.read_object(path) == {}:
            with contextlib.suppress(OSError):
                path.unlink()
        return None, status
    return (
        FileRecord(
            spec.id, created=created, added_table=state["added_table"], entries=dict(written)
        ),
        status,
    )


def remove_json_entry(
    spec: AgentSpec, path: Path, name: str, expected: Any, *, claude_lock: bool
) -> bool:
    """Take the person's own entry out of a JSON file (import "move"), only while it still is
    what was read."""
    done = {"ok": False}

    def change(data: dict[str, Any]) -> dict[str, Any] | None:
        table = _table(data, servers_key(spec, data), create=False)
        if not isinstance(table, dict) or table.get(name) != expected:
            return None
        del table[name]
        done["ok"] = True
        return data

    jsonfile.update_object(path, change, claude_lock=claude_lock, backup=True)
    return done["ok"]


# ------------------------------------------------------------------ reading


def read_entries(
    spec: AgentSpec, path: Path, record: FileRecord | None, paths: PepoPaths
) -> dict[str, Any] | None:
    """The servers in an agent file that are not pepo's; None when there is no readable file."""
    if spec.format == "toml":
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return None
        return toml_servers(strip_block(text, markers(paths)))
    data = jsonfile.read_object(path)
    if not isinstance(data, dict):
        return None
    table = _table(data, servers_key(spec, data), create=False)
    if not isinstance(table, dict):
        return {}
    owned = record.entries if record else {}
    return {n: v for n, v in table.items() if not (n in owned and owned[n] == v)}
