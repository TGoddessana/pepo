"""ID and time helpers. IDs are '<prefix>_<12 hex>'. Times are integer milliseconds since the epoch
everywhere (wire and DB). orca's bot tables use ms ints; its orchestration tables use TEXT datetimes,
pepo unifies on ms ints (decision, contracts v1)."""

from __future__ import annotations

import secrets
import time

PREFIXES = {
    "project": "prj",
    "worktree": "wt",
    "terminal": "term",
    "agent_session": "ag",
    "chat_session": "chat",
    "bot": "bot",
    "bot_chat": "bc",
    "bot_item": "item",
    "bot_work": "bw",
    "bot_group": "grp",
    "run": "run",
    "task": "task",
    "dispatch": "dsp",
    "message": "msg",
    "delivery": "dlv",
    "gate": "gate",
    "activity": "act",
    # v2.3 / v2.4
    "automation": "auto",
    "automation_run": "arun",
    "connector": "conn",
    "connector_offer": "offer",
    "outbox": "out",
    "access_request": "acc",
    "suggestion": "sug",
    # v2.6
    "bot_activity": "bact",
    # v2.8
    "approval": "apr",
    "request": "req",
}


def new_id(kind: str) -> str:
    return f"{PREFIXES[kind]}_{secrets.token_hex(6)}"


def now_ms() -> int:
    return time.time_ns() // 1_000_000
