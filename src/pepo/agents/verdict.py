"""How a terminal agent's turn ended, read from its transcript (docs/10-p5.html section 4).

A hook that ends a turn does not always say how: Claude's plain Stop has "unknown outcome"
(tmp/orca/src/shared/agent-hook-listener/providers/claude/claude-events.ts:84-95), and Codex's Stop
does not come at all for some ends. orca settles those from the transcript the agent writes, and so
does pepo: the hook names the file (transcript_path), and the last rows of it say whether the turn
finished, was stopped by the person, or failed.

Rules:
- Claude (JSONL of user / assistant rows): an assistant row written to report an API or sign-in
  failure is a failure (isClaudeTranscriptErrorRow, .../claude/transcripts/
  claude-synthetic-message.ts:39-49); a user row "[Request interrupted by user..." is a stop by the
  person (claude-completed-turn.ts:8); an assistant row with a stop_reason is a finished reply
  (claude-completed-turn.ts:11-22).
- Codex (rollout JSONL of {type, payload} rows): turn_aborted with reason "interrupted" is a stop
  by the person, task_complete / turn_complete a finished turn
  (.../codex/codex-turn-transcript.ts:40-47).

Only the tail of the file is read (a transcript grows without bound), and a row that does not
parse is skipped: a verdict is a best reading, and None means the hook's own word stands.
"""

from __future__ import annotations

import json
import os
from typing import Any

from pepo.contracts.status import TurnOutcome

TAIL_BYTES = 256 * 1024
INTERRUPTED_PREFIX = "[Request interrupted by user"
_ERROR_FIELDS = ("error", "apiError", "api_error")
_ERROR_STATUS_FIELDS = ("apiErrorStatus", "api_error_status")


def tail_rows(path: str, limit: int = TAIL_BYTES) -> list[dict[str, Any]]:
    """The JSON rows in the last `limit` bytes of a JSONL file, oldest first."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - limit))
            data = f.read()
    except OSError:
        return []
    lines = data.split(b"\n")
    if size > limit:
        lines = lines[1:]  # the first line is cut in the middle
    rows = []
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _is_error_row(row: dict[str, Any]) -> bool:
    if row.get("isApiErrorMessage") is True or row.get("is_api_error_message") is True:
        return True
    if any(row.get(k) not in (None, False, "") for k in _ERROR_FIELDS):
        return True
    return any(row.get(k) is not None for k in _ERROR_STATUS_FIELDS)


def _user_texts(row: dict[str, Any]) -> list[str] | None:
    """The texts of a user row the person (or Claude, for them) wrote; None for a tool result."""
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
        return None
    return [
        str(b.get("text"))
        for b in content
        if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
    ]


def claude_outcome(rows: list[dict[str, Any]]) -> TurnOutcome | None:
    for row in reversed(rows):
        kind = row.get("type")
        if kind == "assistant":
            if _is_error_row(row):
                return TurnOutcome.FAILURE
            message = row.get("message")
            stop = message.get("stop_reason") if isinstance(message, dict) else None
            if isinstance(stop, str):
                return TurnOutcome.SUCCESS
            continue  # a reply still being written says nothing yet
        if kind == "user" and row.get("isMeta") is not True:
            texts = _user_texts(row)
            if texts is None:
                continue  # a tool result: the turn went on
            if any(t.lstrip().startswith(INTERRUPTED_PREFIX) for t in texts):
                return TurnOutcome.CANCELLATION
            if any(t.strip() for t in texts):
                return None  # a new prompt is the last thing: this turn has no end yet
    return None


def codex_outcome(rows: list[dict[str, Any]]) -> TurnOutcome | None:
    for row in reversed(rows):
        payload = row.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = payload.get("type")
        if kind == "turn_aborted":
            return TurnOutcome.CANCELLATION if payload.get("reason") == "interrupted" else None
        if kind in ("task_complete", "turn_complete"):
            return TurnOutcome.SUCCESS
        if kind in ("task_started", "turn_started"):
            return None  # a turn is running: nothing ended
    return None


_READERS = {"claude": claude_outcome, "fake": claude_outcome, "codex": codex_outcome}


def transcript_outcome(agent: str, path: str | None) -> TurnOutcome | None:
    """The outcome of the turn that just ended in `path`, or None when the file does not say."""
    reader = _READERS.get(agent)
    if reader is None or not path:
        return None
    return reader(tail_rows(path))
