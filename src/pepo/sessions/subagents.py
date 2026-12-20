"""Claude subagent transcripts, listed on demand under their parent session as orca does
(tmp/orca/src/main/ai-vault/scanners/claude/session-scanner-claude-subagents.ts).

Claude keeps a Task's own conversation at <project>/<session id>/subagents/agent-<id>.jsonl,
with an optional agent-<id>.meta.json (description, agentType). They are not sessions of their
own in the list (the main scan skips that folder); a parent row says how many it has.

Status, orca's rule (:155-167): what the parent's records report for the task (a
<task-notification> user turn, or a tool result with agentId and status), else "running" while
the transcript changed in the last five minutes, else unknown.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass

from .transcripts import Transcript, _lines, parse_claude, title_of

DIR_NAME = "subagents"
PREFIX = "agent-"
RUNNING_RECENCY_S = 5 * 60
TERMINAL = {"completed": "completed", "failed": "failed", "killed": "stopped", "stopped": "stopped"}
NOTIFICATION = "<task-notification>"
_TASK_ID = re.compile(r"<task-id>([^<]+)</task-id>")
_STATUS = re.compile(r"<status>([a-z_]+)</status>")


@dataclass
class Subagent:
    agent_id: str
    path: str
    transcript: Transcript
    agent_type: str | None
    status: str | None
    modified_at: int


def folder_of(parent_path: str) -> str:
    """subagentTranscriptsDirFor: <dir>/<session file stem>/subagents."""
    stem = os.path.splitext(os.path.basename(parent_path))[0]
    return os.path.join(os.path.dirname(parent_path), stem, DIR_NAME)


def names(parent_path: str) -> list[str]:
    try:
        entries = sorted(os.scandir(folder_of(parent_path)), key=lambda e: e.name)
    except OSError:
        return []
    return [
        e.name
        for e in entries
        if e.name.startswith(PREFIX) and e.name.lower().endswith(".jsonl") and e.is_file()
    ]


def count(parent_path: str) -> int:
    return len(names(parent_path))


def _notification_text(rec: dict) -> str:
    if isinstance(rec.get("content"), str) and rec["content"].strip():
        return rec["content"].strip()
    message = rec.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                value = block.get("text") or block.get("content")
                if isinstance(value, str):
                    parts.append(value.strip())
        return " ".join(p for p in parts if p).strip()
    return ""


def task_statuses(parent_path: str) -> dict[str, str]:
    """agent id -> the status the parent's records report (collectSubagentTaskStatuses)."""
    out: dict[str, str] = {}
    try:
        for rec in _lines(parent_path):
            text = _notification_text(rec)
            if text.startswith(NOTIFICATION):
                found = _TASK_ID.search(text)
                if found:
                    # the status before <summary>: the output may hold a status tag of its own
                    head = text.split("<summary>", 1)[0]
                    status = _STATUS.search(head)
                    if status:
                        out[found.group(1).strip()] = status.group(1)
                    continue
            result = rec.get("toolUseResult")
            if isinstance(result, dict):
                agent_id, status = result.get("agentId"), result.get("status")
                if isinstance(agent_id, str) and isinstance(status, str) and agent_id and status:
                    out[agent_id.strip()] = status.strip()
    except OSError:
        pass
    return out


def list_subagents(parent_path: str, now: float | None = None) -> list[Subagent]:
    """Newest first."""
    now = time.time() if now is None else now
    statuses = task_statuses(parent_path)
    folder = folder_of(parent_path)
    out: list[Subagent] = []
    for name in names(parent_path):
        path = os.path.join(folder, name)
        agent_id = name[len(PREFIX) : -len(".jsonl")]
        try:
            st = os.stat(path)
            t = parse_claude(path)
        except (OSError, ValueError):
            continue
        description = agent_type = None
        try:
            with open(path[: -len(".jsonl")] + ".meta.json", encoding="utf-8") as f:
                meta = json.load(f)
            if isinstance(meta, dict):
                description = title_of(str(meta.get("description") or "")) or None
                agent_type = (
                    meta.get("agentType") if isinstance(meta.get("agentType"), str) else None
                )
        except (OSError, ValueError):
            pass
        if description:
            t.title = description
        status = TERMINAL.get(statuses.get(agent_id, ""))
        if status is None and now - st.st_mtime <= RUNNING_RECENCY_S:
            status = "running"
        out.append(Subagent(agent_id, path, t, agent_type, status, int(st.st_mtime * 1000)))
    out.sort(key=lambda s: -(s.transcript.updated_at or s.modified_at))
    return out
