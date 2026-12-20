"""Reading usage out of the agents' own records, one line (or row) at a time.

- Claude Code: <claude home>/projects/<folder>/<session>.jsonl. Every `assistant` line carries
  `message.usage`. Rules from orca (tmp/orca/src/main/claude-usage/transcript-record-parser.ts:
  104-160, claude-usage-dedupe-key.ts:2-20).
- Codex: <codex home>/sessions/YYYY/MM/DD/rollout-*.jsonl. `event_msg` lines of type
  `token_count` carry running totals and the last step; `session_meta` and `turn_context` say
  where and with which model. Rules from orca (tmp/orca/src/main/codex-usage/
  codex-usage-record-parser.ts:65-172, codex-usage-token-delta.ts:15-172). The same lines carry
  the plan usage (`rate_limits`), which read_codex_limits picks up.
- OpenCode: <data home>/opencode/opencode*.db, assistant rows of `message` (older) or
  `session_message` (newer) with `data.tokens` (tmp/orca/src/main/opencode-usage/
  opencode-usage-row-parsing.ts:71-115, opencode-database-discovery.ts:66-71).

Everything here is pure: it gets text and returns rows. Files are read in scanner.py.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .pricing import (
    CODEX_LONG_CONTEXT_THRESHOLD,
    claude_cost,
    claude_long_context,
    codex_cost,
)


@dataclass
class UsageEvent:
    provider: str
    event_key: str
    session_id: str
    at: int  # ms
    model: str | None
    cwd: str | None
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cache_write_1h: int = 0
    reasoning: int = 0
    long_context: bool = False
    cost_usd: float | None = None

    @property
    def day(self) -> str:
        return datetime.fromtimestamp(self.at / 1000).strftime("%Y-%m-%d")

    @property
    def weight(self) -> int:
        return self.input + self.output + self.cache_read + self.cache_write


def parse_time(value: Any) -> int | None:
    """An ISO time ("2026-12-01T10:00:00.000Z") or epoch seconds / ms, as ms."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if value <= 0:
            return None
        return int(value * 1000) if value < 10_000_000_000 else int(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return int(datetime.fromisoformat(text).timestamp() * 1000)
    except ValueError:
        return None


def _num(value: Any) -> int:
    """orca ensureNumber (usage-record-coercion.ts): a finite number, else 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value) if value == value and abs(value) != float("inf") else 0


def _text(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


# ------------------------------------------------------------------ claude


def claude_dedupe_key(rec: dict[str, Any]) -> str | None:
    """One key per Claude response: forks copy history under a new session id, the message id and
    request id stay (claude-usage-dedupe-key.ts:2-20)."""
    message = rec.get("message") if isinstance(rec.get("message"), dict) else {}
    message_id = _text(message.get("id"))
    request_id = _text(rec.get("requestId"))
    if message_id and request_id:
        return f"{message_id}:{request_id}"
    if message_id:
        return f"msg:{message_id}"
    uuid = _text(rec.get("uuid"))
    return f"uuid:{uuid}" if uuid else None


def parse_claude_line(line: str, fallback_session: str, fallback_key: str) -> UsageEvent | None:
    """transcript-record-parser.ts:104-160. Only `assistant` lines carry usage; a line that
    cannot say so is skipped before it is parsed (tool results can be megabytes)."""
    if "assistant" not in line:
        return None
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    if not isinstance(rec, dict) or rec.get("type") != "assistant":
        return None
    session_id = _text(rec.get("sessionId")) or fallback_session
    at = parse_time(rec.get("timestamp"))
    if not session_id or at is None:
        return None
    message = rec.get("message") if isinstance(rec.get("message"), dict) else {}
    usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
    input_ = _num(usage.get("input_tokens"))
    output = _num(usage.get("output_tokens"))
    cache_read = _num(usage.get("cache_read_input_tokens"))
    cache_write = _num(usage.get("cache_creation_input_tokens"))
    split = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    # the implied 5 minute rest never goes below zero on a partial row
    cache_write_1h = min(_num(split.get("ephemeral_1h_input_tokens")), cache_write)
    if input_ + output + cache_read + cache_write <= 0:
        return None
    model = _text(message.get("model"))
    long_context = claude_long_context(model, input_, cache_read, cache_write)
    return UsageEvent(
        provider="claude",
        event_key=claude_dedupe_key(rec) or fallback_key,
        session_id=session_id,
        at=at,
        model=model,
        cwd=_text(rec.get("cwd")),
        input=input_,
        output=output,
        cache_read=cache_read,
        cache_write=cache_write,
        cache_write_1h=cache_write_1h,
        long_context=long_context,
        cost_usd=claude_cost(
            model,
            input_=input_,
            output=output,
            cache_read=cache_read,
            cache_write=cache_write,
            cache_write_1h=cache_write_1h,
            long_context=long_context,
        ),
    )


# ------------------------------------------------------------------ codex

Raw = dict[str, int]  # input, cached, output, reasoning, total


@dataclass
class CodexContext:
    """What a rollout file has said so far (codex-usage-record-parser.ts:16-24). Kept between
    scans so a growing file is read from where the last scan stopped."""

    session_id: str = ""
    session_cwd: str | None = None
    cwd: str | None = None
    model: str | None = None
    turn_id: str | None = None
    previous: Raw | None = None
    limits: dict[str, Any] | None = field(default=None)  # the newest rate_limits and its time

    def dump(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "session_cwd": self.session_cwd,
            "cwd": self.cwd,
            "model": self.model,
            "turn_id": self.turn_id,
            "previous": self.previous,
            "limits": self.limits,
        }

    @classmethod
    def load(cls, data: dict[str, Any] | None, session_id: str = "") -> CodexContext:
        data = data if isinstance(data, dict) else {}
        prev = data.get("previous")
        return cls(
            session_id=str(data.get("session_id") or session_id),
            session_cwd=_text(data.get("session_cwd")),
            cwd=_text(data.get("cwd")),
            model=_text(data.get("model")),
            turn_id=_text(data.get("turn_id")),
            previous=prev if isinstance(prev, dict) else None,
            limits=data.get("limits") if isinstance(data.get("limits"), dict) else None,
        )


def _raw(value: Any) -> Raw | None:
    """codex-usage-token-delta.ts:15-38 (normalizeRawUsage)."""
    if not isinstance(value, dict):
        return None
    input_ = _num(value.get("input_tokens"))
    output = _num(value.get("output_tokens"))
    total = _num(value.get("total_tokens"))
    cached = value.get("cached_input_tokens")
    return {
        "input": input_,
        "cached": _num(cached if cached is not None else value.get("cache_read_input_tokens")),
        "output": output,
        "reasoning": _num(value.get("reasoning_output_tokens")),
        # older logs leave the total out; reasoning is already part of output
        "total": total if total > 0 else input_ + output,
    }


_PARTS = ("input", "cached", "output", "reasoning")


def _same(a: Raw, b: Raw) -> bool:
    return all(a[k] == b[k] for k in _PARTS)


def _monotonic(cur: Raw, prev: Raw) -> bool:
    return all(cur[k] >= prev[k] for k in _PARTS)


def _magnitude(u: Raw) -> int:
    return sum(u[k] for k in _PARTS)


def _stale_regression(cur: Raw, prev: Raw, last: Raw) -> bool:
    """codex-usage-token-delta.ts:92-105."""
    p, c, step = _magnitude(prev), _magnitude(cur), _magnitude(last)
    if p <= 0 or c <= 0 or step <= 0:
        return False
    return c * 100 >= p * 98 or c + step * 2 >= p


def codex_delta(
    total: Raw | None, last: Raw | None, previous: Raw | None
) -> tuple[str, Raw | None, Raw | None] | None:
    """codex-usage-token-delta.ts:107-153 (resolveCodexUsageDelta): ("event", delta, next totals)
    or ("baseline", None, next totals), or None when the line adds nothing."""
    if total and last and previous:
        if _same(total, previous):
            return None
        if not _monotonic(total, previous) and _stale_regression(total, previous, last):
            return None
        # compaction and resume can rewrite totals; the last step is what was billed
        return "event", last, total
    if total and last:
        return "event", last, total
    if total and previous:
        if _same(total, previous):
            return None
        if not _monotonic(total, previous):
            return "baseline", None, total
        delta = {k: max(total[k] - previous[k], 0) for k in (*_PARTS, "total")}
        return "event", delta, total
    if total:
        return "event", total, total
    if last and previous:
        return "event", last, {k: previous[k] + last[k] for k in (*_PARTS, "total")}
    if last:
        return "event", last, None
    return None


def _tuple(u: Raw | None) -> str:
    return ",".join(str(u[k]) for k in (*_PARTS, "total")) if u else ""


def _codex_model(payload: dict[str, Any]) -> str | None:
    """codex-usage-record-parser.ts:26-63 (extractModel)."""
    for key in ("model", "model_name"):
        if found := _text(payload.get(key)):
            return found
    info = payload.get("info")
    if isinstance(info, dict):
        for key in ("model", "model_name"):
            if found := _text(info.get(key)):
                return found
        meta = info.get("metadata")
        if isinstance(meta, dict) and (found := _text(meta.get("model"))):
            return found
    meta = payload.get("metadata")
    return _text(meta.get("model")) if isinstance(meta, dict) else None


def parse_codex_line(line: str, ctx: CodexContext) -> UsageEvent | None:
    """codex-usage-record-parser.ts:65-172. Changes ctx as the file goes on."""
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    if not isinstance(rec, dict) or not rec.get("type") or not isinstance(rec.get("payload"), dict):
        return None
    payload: dict[str, Any] = rec["payload"]
    kind = rec["type"]
    if kind == "session_meta":
        ctx.session_id = _text(payload.get("id")) or ctx.session_id
        ctx.session_cwd = _text(payload.get("cwd"))
        if not ctx.cwd and ctx.session_cwd:
            ctx.cwd = ctx.session_cwd
        return None
    if kind == "turn_context":
        ctx.turn_id = _text(payload.get("turn_id"))
        ctx.cwd = _text(payload.get("cwd")) or ctx.cwd or ctx.session_cwd
        ctx.model = _codex_model(payload) or ctx.model
        return None
    at = parse_time(rec.get("timestamp"))
    if kind != "event_msg" or payload.get("type") != "token_count" or at is None:
        return None
    limits = payload.get("rate_limits")
    if isinstance(limits, dict) and (ctx.limits is None or at >= _num(ctx.limits.get("at"))):
        ctx.limits = {"at": at, "rate_limits": limits}
    info = payload.get("info")
    if not isinstance(info, dict):
        return None  # a rate limit update: token_count with no info
    total = _raw(info.get("total_token_usage"))
    last = _raw(info.get("last_token_usage"))
    resolved = codex_delta(total, last, ctx.previous)
    if resolved is None:
        return None
    what, delta, nxt = resolved
    if what == "baseline" or delta is None:
        ctx.previous = nxt
        return None
    cached = min(delta["cached"], delta["input"])
    if not any((delta["input"], cached, delta["output"], delta["reasoning"], delta["total"])):
        return None
    ctx.previous = nxt
    # long context is priced per request; a totals-only delta may span several
    long_context = last is not None and delta["input"] > CODEX_LONG_CONTEXT_THRESHOLD
    model = _codex_model(payload) or ctx.model
    # forks rewrite times but keep turn ids; a last-only step needs the time to stay distinct
    identity = ctx.turn_id if (total and ctx.turn_id) else str(rec.get("timestamp"))
    return UsageEvent(
        provider="codex",
        event_key="|".join((identity, _tuple(total), _tuple(last))),
        session_id=ctx.session_id,
        at=at,
        model=model,
        cwd=ctx.cwd or ctx.session_cwd,
        input=delta["input"],
        output=delta["output"],
        cache_read=cached,
        reasoning=delta["reasoning"],
        long_context=long_context,
        cost_usd=codex_cost(
            model,
            input_=delta["input"],
            cached_input=cached,
            output=delta["output"],
            long_context=long_context,
        ),
    )


def codex_windows(rate_limits: dict[str, Any], at: int) -> tuple[list[dict[str, Any]], str | None]:
    """The windows of a Codex `rate_limits` object as RateLimitWindow fields, and the plan.
    primary/secondary carry used_percent, window_minutes and either resets_at (epoch seconds) or
    resets_in_seconds counted from the record's own time. The 5 hour window is "session", the
    7 day one "weekly" (orca: tmp/orca/src/main/rate-limits/providers/codex/
    codex-rate-limit-window-classification.ts, codex-rate-limit-window-mapper.ts)."""
    out: list[dict[str, Any]] = []
    for slot in ("primary", "secondary"):
        w = rate_limits.get(slot)
        if not isinstance(w, dict):
            continue
        used = w.get("used_percent")
        if isinstance(used, bool) or not isinstance(used, (int, float)):
            continue
        minutes = _num(w.get("window_minutes")) or None
        resets_at: int | None = None
        if _num(w.get("resets_at")) > 0:
            resets_at = parse_time(w.get("resets_at"))
        elif _num(w.get("resets_in_seconds")) > 0:
            resets_at = at + _num(w.get("resets_in_seconds")) * 1000
        name = slot
        if minutes is not None:
            name = "session" if minutes <= 6 * 60 else "weekly" if minutes >= 6 * 24 * 60 else slot
        out.append(
            {
                "name": name,
                "used_percent": max(0.0, min(100.0, float(used))),
                "window_minutes": minutes,
                "resets_at": resets_at,
            }
        )
    return out, _text(rate_limits.get("plan_type"))


def claude_windows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Claude's status line payload: rate_limits.five_hour / seven_day, each used_percentage
    (or utilization) 0-100 and resets_at in epoch seconds or as a date string
    (tmp/orca/src/shared/agent-usage/rate-limits/claude-statusline-rate-limits.ts:31-104)."""
    limits = payload.get("rate_limits")
    if not isinstance(limits, dict):
        return []
    out: list[dict[str, Any]] = []
    for key, name, minutes in (("five_hour", "session", 300), ("seven_day", "weekly", 10080)):
        w = limits.get(key)
        if not isinstance(w, dict):
            continue
        used = w.get("used_percentage")
        if isinstance(used, bool) or not isinstance(used, (int, float)) or used != used:
            used = w.get("utilization")
        if isinstance(used, bool) or not isinstance(used, (int, float)) or used != used:
            continue
        out.append(
            {
                "name": name,
                "used_percent": max(0.0, min(100.0, float(used))),
                "window_minutes": minutes,
                "resets_at": parse_time(w.get("resets_at")),
            }
        )
    return out


# ------------------------------------------------------------------ opencode


def _obj(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def parse_opencode_row(row: dict[str, Any]) -> UsageEvent | None:
    """opencode-usage-row-parsing.ts:71-115. OpenCode reports uncached input apart; input here
    includes both cache buckets, as orca's does. Its own recorded cost is kept."""
    data = _obj(row.get("data"))
    tokens = _obj(data.get("tokens")) if data else None
    if not data or not tokens:
        return None
    cache = _obj(tokens.get("cache")) or {}
    cache_write = _num(cache.get("write"))
    cache_read = _num(cache.get("read"))
    input_ = _num(tokens.get("input")) + cache_read + cache_write
    output = _num(tokens.get("output"))
    reasoning = _num(tokens.get("reasoning"))
    if input_ + output + reasoning <= 0:
        return None
    time = _obj(data.get("time")) or {}
    at = (
        parse_time(time.get("completed"))
        or parse_time(time.get("created"))
        or parse_time(row.get("time_updated"))
        or parse_time(row.get("time_created"))
    )
    if at is None:
        return None
    model = _text(data.get("modelID")) or _text(data.get("modelId"))
    provider = _text(data.get("providerID")) or _text(data.get("providerId"))
    if not model:
        nested = _obj(data.get("model")) or {}
        model = _text(nested.get("modelID")) or _text(nested.get("id"))
        provider = _text(nested.get("providerID"))
    path = _obj(data.get("path")) or {}
    cost = data.get("cost")
    return UsageEvent(
        provider="opencode",
        event_key=str(row.get("id")),
        session_id=str(row.get("session_id")),
        at=at,
        model=f"{provider}/{model}" if provider and model else model,
        cwd=_text(path.get("cwd")) or _text(row.get("directory")),
        input=input_,
        output=output + reasoning,
        cache_read=cache_read,
        cache_write=cache_write,
        reasoning=reasoning,
        cost_usd=float(cost) if isinstance(cost, (int, float)) and cost > 0 else None,
    )


def read_opencode_db(path: str, after_rowid: int = 0) -> tuple[list[UsageEvent], int]:
    """Assistant rows newer than `after_rowid`, read with a read-only connection so OpenCode's
    own database is never written or locked for writing."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    conn.row_factory = sqlite3.Row
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        table = "session_message" if "session_message" in tables else "message"
        if table not in tables:
            return [], after_rowid
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if not {"id", "session_id", "data"} <= cols:
            return [], after_rowid
        times = ", ".join(
            f"m.{c} AS {c}" if c in cols else f"NULL AS {c}"
            for c in ("time_created", "time_updated")
        )
        join, directory = "", "NULL AS directory"
        if "session" in tables:
            scols = {r[1] for r in conn.execute("PRAGMA table_info(session)")}
            if "directory" in scols:
                join = " LEFT JOIN session s ON s.id = m.session_id"
                directory = "s.directory AS directory"
        rows = conn.execute(
            f"SELECT m.rowid AS rowid_, m.id, m.session_id, m.data, {times}, {directory}"
            f" FROM {table} m{join} WHERE m.rowid > ? ORDER BY m.rowid",
            (after_rowid,),
        ).fetchall()
    finally:
        conn.close()
    events: list[UsageEvent] = []
    last = after_rowid
    for r in rows:
        row = dict(r)
        last = max(last, int(row.pop("rowid_")))
        data = _obj(row.get("data"))
        if not data or data.get("role") not in (None, "assistant"):
            continue
        if ev := parse_opencode_row(row):
            events.append(ev)
    return events, last


# ------------------------------------------------------------------ muse

MUSE_MARKERS = (
    "model_completed",
    "runtime.session.metadata",
    "runtime.session.route_facts",
    "run.model.configured",
    "runtime.model_reconfigure.completed",
)


def parse_muse_line(line: str, state: dict[str, Any], session_id: str) -> list[UsageEvent]:
    """Usage of one line of a Muse session log (orca: tmp/orca/src/main/muse-usage/
    muse-usage-record-parser.ts:16-120). `state` carries the folder and the model between lines:
    some model_completed records leave the model out. Cached and reasoning tokens are part of the
    input and output counts. Muse gives no prices (muse-usage/types.ts:9), so the cost stays
    unpriced."""
    if not any(marker in line for marker in MUSE_MARKERS):
        return []
    try:
        parsed = json.loads(line)
    except ValueError:
        return []
    if not isinstance(parsed, dict):
        return []
    entries: list[Any] = [parsed]
    if isinstance(parsed.get("children"), list):  # a retained_frame of records kept as strings
        entries = []
        for child in parsed["children"]:
            raw = child.get("record_json") if isinstance(child, dict) else None
            try:
                entries.append(json.loads(raw) if isinstance(raw, str) else raw)
            except ValueError:
                continue
    out: list[UsageEvent] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
        inner = payload.get("record") if isinstance(payload.get("record"), dict) else None
        kind = entry.get("payload_type")
        if inner is not None:
            if kind == "runtime.session.metadata":
                state["cwd"] = _text(inner.get("workspace_root")) or state.get("cwd")
                state["model"] = state.get("model") or _text(inner.get("model_id"))
            elif kind == "runtime.session.route_facts":
                state["cwd"] = state.get("cwd") or _text(inner.get("cwd"))
            elif kind == "run.model.configured":
                state["model"] = _text(inner.get("model_id")) or state.get("model")
            elif kind == "runtime.model_reconfigure.completed":
                effective = (
                    inner.get("effective") if isinstance(inner.get("effective"), dict) else {}
                )
                state["model"] = _text(effective.get("model_id")) or state.get("model")
        if kind != "runtime.session":
            continue
        event = payload.get("event") if isinstance(payload.get("event"), dict) else {}
        usage = event.get("usage")
        recorded = entry.get("recorded_at")
        if event.get("kind") != "model_completed" or not isinstance(usage, dict):
            continue
        if isinstance(recorded, bool) or not isinstance(recorded, (int, float)) or recorded <= 0:
            continue
        inp, outp = _num(usage.get("input_tokens")), _num(usage.get("output_tokens"))
        if inp + outp == 0:
            continue
        cached = min(_num(usage.get("cached_tokens")) or _num(usage.get("cache_read_tokens")), inp)
        reasoning = min(_num(usage.get("reasoning_tokens")), outp)
        out.append(
            UsageEvent(
                provider="muse",
                event_key=f"{session_id}:{int(recorded)}:{inp}:{cached}:{outp}:{reasoning}",
                session_id=session_id,
                at=int(recorded // 1000),  # recorded_at is microseconds
                model=_text(event.get("model")) or state.get("model"),
                cwd=state.get("cwd"),
                input=inp - cached,
                output=outp,
                cache_read=cached,
                reasoning=reasoning,
                cost_usd=None,
            )
        )
    return out
