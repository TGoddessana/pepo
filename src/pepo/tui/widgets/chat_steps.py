"""Folding a turn's tool events into rows for a bot chat (v2.6 Bots UI, Chat board).

Pure functions, no Textual: input is ChatEvents (dicts shaped like models.ChatEvent), output is a
StepFold: one StepRow per tool call (plain label from contracts.steps.step_label, state done /
failed / running, the permission record beside it) and the numbers for the folded line
("scout worked - 3 steps - 8m"). The raw command stays in StepRow.command, shown only in the
expanded detail.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from pepo.contracts.steps import step_label

StepState = Literal["done", "failed", "running"]
STEP_KINDS = frozenset(
    {"tool_use", "tool_result", "permission_request", "permission_resolved", "thinking"}
)


@dataclass
class StepRow:
    tool_use_id: str
    tool_name: str
    label: str
    command: str = ""  # the raw command / input line: expanded detail only
    state: StepState = "running"
    # "allow_once" | "allow_session" | "deny" | "canceled" | "waiting" | None
    record: str | None = None
    message: str | None = None  # the deny reason
    result: str | None = None
    request_id: str | None = None


@dataclass
class StepFold:
    steps: list[StepRow] = field(default_factory=list)
    duration_ms: int = 0
    running: bool = False  # the turn is not over yet
    thought: bool = False  # there was thinking


def is_step_event(ev: dict[str, Any]) -> bool:
    d = ev.get("data") or {}
    if ev.get("kind") == "tool_use" and d.get("name") == "AskUserQuestion":
        return False
    return ev.get("kind") in STEP_KINDS


def raw_command(tool_name: str, inp: dict[str, Any], summary: str = "") -> str:
    if tool_name == "Bash" and inp.get("command"):
        return str(inp["command"])
    for key in ("file_path", "path", "pattern", "url", "query", "command"):
        if inp.get(key):
            return str(inp[key])
    return summary


def fold_steps(
    events: list[dict[str, Any]],
    now_ms: int,
    *,
    started_at: int | None = None,
    duration_ms: int | None = None,
) -> StepFold:
    """Fold the step events of one stretch of a turn.

    duration_ms: turn_finished.duration_ms when the turn is over (then running is False);
    otherwise the duration is now_ms - started_at (turn_started, else the first event).
    """
    fold = StepFold()
    by_tool: dict[str, StepRow] = {}
    by_request: dict[str, StepRow] = {}
    first_at = None
    for ev in events:
        kind = ev.get("kind")
        d: dict[str, Any] = ev.get("data") or {}
        at = int(ev.get("at") or 0)
        if first_at is None and at:
            first_at = at
        if kind == "thinking":
            fold.thought = True
        elif kind == "tool_use":
            if d.get("name") == "AskUserQuestion":
                continue
            inp = d.get("input") if isinstance(d.get("input"), dict) else {}
            name = str(d.get("name") or "tool")
            summary = str(d.get("summary") or "")
            row = StepRow(
                tool_use_id=str(d.get("tool_use_id") or ""),
                tool_name=name,
                label=step_label(name, inp, summary),
                command=raw_command(name, inp, summary),
            )
            fold.steps.append(row)
            if row.tool_use_id:
                by_tool[row.tool_use_id] = row
        elif kind == "tool_result":
            row = by_tool.get(str(d.get("tool_use_id") or ""))
            if row is not None:
                row.result = str(d.get("text") or "")
                row.state = "failed" if d.get("is_error") else "done"
        elif kind == "permission_request":
            rid = str(d.get("request_id") or "")
            row = by_tool.get(str(d.get("tool_use_id") or rid))
            if row is None:
                # the daemon's request id need not be the tool_use id: the newest step of that
                # tool that has no request yet and no result
                for cand in reversed(fold.steps):
                    if (
                        cand.request_id is None
                        and cand.result is None
                        and cand.tool_name == d.get("tool_name")
                    ):
                        row = cand
                        break
            if row is not None:
                row.record = "waiting"
                row.request_id = rid
                by_request[rid] = row
        elif kind == "permission_resolved":
            row = by_request.get(str(d.get("request_id") or ""))
            if row is not None:
                decision = str(d.get("decision") or "")
                row.record = decision or None
                if decision == "deny":
                    row.message = d.get("message") or None
                    if row.result is None:
                        row.state = "failed"
                elif decision == "canceled" and row.result is None:
                    row.state = "failed"
    if duration_ms is not None:
        fold.duration_ms = int(duration_ms)
        fold.running = False
        for row in fold.steps:  # a step that never got a result in a finished turn is over
            if row.state == "running" and row.record != "waiting":
                row.state = "done"
    else:
        start = started_at if started_at is not None else first_at
        fold.duration_ms = max(0, now_ms - start) if start else 0
        fold.running = True
    return fold


def short_duration(ms: int | None) -> str:
    """8m, 12s, 1h 5m: the folded line and the posted line (no seconds once past a minute)."""
    s = max(0, int((ms or 0) / 1000))
    if s < 60:
        return f"{s}s"
    m = s // 60
    if m < 60:
        return f"{m}m"
    h, m = divmod(m, 60)
    return f"{h}h {m}m" if m else f"{h}h"
