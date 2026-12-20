"""What orchestration commands print. Agents read this, so the default is short: scalars as
`name=value` on one line, each list row on its own line, then warnings, and `Next:` last.

Port of tmp/orca/src/cli/orchestration/agent-view.ts:23-157 and receipt-next-text.ts. pepo's names
are the flags the next command takes (`dispatch=`, `task=`, `message=`; docs/07 section 3), and a
warning gets its own line.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from typing import Any

Fields = dict[str, Any]


class Clock(int):
    """A time in ms: the local clock time in text (with the date when it is not today), ISO 8601
    with its offset in JSON."""

    def _local(self) -> datetime:
        return datetime.fromtimestamp(int(self) / 1000).astimezone()

    def text(self) -> str:
        t = self._local()
        today = datetime.now().astimezone().date()
        return t.strftime("%H:%M:%S" if t.date() == today else "%Y-%m-%dT%H:%M:%S")

    def iso(self) -> str:
        return self._local().isoformat(timespec="seconds")


def clock(ms: int | None) -> Clock | None:
    return None if ms is None else Clock(ms)


def drop(**fields: Any) -> Fields:
    """The given fields without the ones there is nothing to say about."""
    return {k: v for k, v in fields.items() if v is not None}


# ------------------------------------------------------------------ text


def escape_control(text: str, *, line_breaks: bool = False) -> str:
    """Another agent wrote some of this text: its control bytes must not reach the terminal.
    # tmp/orca/src/shared/terminal/output/terminal-control-character-escape.ts:1-15
    Tabs pass where lines do: a brief or a transcript may hold code."""
    out = []
    for ch in text:
        code = ord(ch)
        if (ch in "\n\t" and not line_breaks) or 0x20 <= code < 0x7F or code > 0x9F:
            out.append(ch)
        else:
            out.append(f"\\x{code:02x}")
    return "".join(out)


def one_line(text: str | None, limit: int = 160) -> str | None:
    """# tmp/orca/src/shared/orchestration/orchestration-task-summary.ts:14-18"""
    if text is None:
        return None
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _value(v: Any) -> str:
    if v is None:
        return "none"
    if isinstance(v, Clock):
        return v.text()
    if isinstance(v, list):
        return ",".join(_value(x) for x in v) if v else "none"
    text = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    # quote anything that would split a name=value pair
    if not re.fullmatch(r"[^\s\"',=]+", text):
        text = json.dumps(text, ensure_ascii=False)
    return escape_control(text)


def pairs(fields: Fields, prefix: str = "") -> str:
    """`name=value` pairs; a nested record gives `outer.inner=value`."""
    return " ".join(
        pairs(v, f"{prefix}{k}.") if isinstance(v, dict) and v else f"{prefix}{k}={_value(v)}"
        for k, v in fields.items()
    )


def fields_text(fields: Fields) -> str:
    head: list[str] = []
    rows: list[str] = []
    for key, value in fields.items():
        if key in ("next", "warnings", "interrupt"):
            continue
        if isinstance(value, list) and any(isinstance(x, dict) for x in value):
            rows += [pairs(x) if isinstance(x, dict) else _value(x) for x in value]
        else:
            head.append(pairs({key: value}))
    return with_trailer("\n".join(x for x in (" ".join(head), *rows) if x) or "none", fields)


def with_trailer(text: str, fields: Fields) -> str:
    """Warnings, what an interrupt did, then `Next:`, each on its own line, after `text`."""
    lines = [text] if text else []
    lines += [
        f"Warning: {escape_control(w, line_breaks=True)}" for w in fields.get("warnings") or []
    ]
    if fields.get("interrupt"):
        lines.append(f"interrupt: {escape_control(fields['interrupt'], line_breaks=True)}")
    if fields.get("next"):
        lines.append(f"Next: {escape_control(fields['next'])}")
    return "\n".join(lines)


# ------------------------------------------------------------------ JSON


def _plain(v: Any) -> Any:
    if isinstance(v, Clock):
        return v.iso()
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_plain(x) for x in v]
    return v


def _next_last(fields: Fields) -> Fields:
    if "next" not in fields:
        return fields
    return {**{k: v for k, v in fields.items() if k != "next"}, "next": fields["next"]}


def print_json(ok: bool, key: str, value: Any, *, indent: int | None = None) -> None:
    print(json.dumps({"ok": ok, key: _plain(value)}, ensure_ascii=False, indent=indent))


# ------------------------------------------------------------------ failures


class Failure(Exception):
    """A command that did not do what was asked. stderr gets one line, `error: <code>: <text>`, so
    an agent that reads only stderr still sees it; `detail` (what to do now) goes to stdout, and
    with --json everything is one {"ok": false, "error": ...} object there.
    # tmp/orca/src/cli/output/cli-error.ts:151-184"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        exit_code: int = 2,
        detail: list[str] | None = None,
        data: Fields | None = None,
        next_step: str | None = None,
        level: str = "error",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.detail = detail or []
        self.data = data
        self.next_step = next_step  # the daemon's own next step for a refusal (data.next)
        self.level = level

    def line(self) -> str:
        first = self.message.splitlines()[0] if self.message else self.code
        return f"{self.level}: {self.code}: {escape_control(first)}"

    def report(self, *, as_json: bool) -> None:
        if as_json:
            message = "\n".join([self.message, *self.detail])
            print_json(False, "error", drop(code=self.code, message=message, data=self.data))
        else:
            rest = [*self.message.splitlines()[1:], *self.detail]
            if self.next_step:
                rest.append(f"Next: {self.next_step}")
            if rest:
                print(escape_control("\n".join(rest)))
        sys.stdout.flush()
        print(self.line(), file=sys.stderr)


def emit(
    a: Any,
    fields: Fields,
    *,
    record: Any = None,
    text: str | None = None,
    full_text: str | None = None,
    failure: Failure | None = None,
) -> int:
    """Print one result and return the exit code. `text` replaces the field text where the result
    is prose (mail, an answer, a brief). --full prints `record`, what the daemon returned.
    `failure` is an outcome that went wrong although the call worked: its fields are printed all
    the same, with ok false, plus the error line."""
    ok = failure is None or failure.exit_code == 0
    if a.full and record is not None:
        if a.json:
            print_json(ok, "result", _next_last(record), indent=2)
        else:
            print(full_text if full_text is not None else fields_text(whole(record)))
    elif a.json:
        print_json(ok, "result", _next_last(fields))
    else:
        print(text if text is not None else fields_text(fields))
    if failure is None:
        return 0
    sys.stdout.flush()
    print(failure.line(), file=sys.stderr)
    return failure.exit_code


def whole(record: Fields) -> Fields:
    """A daemon record as fields: every key that holds something; `*_at` times are readable."""

    def clean(v: Any, key: str = "") -> Any:
        if isinstance(v, dict):
            return {k: clean(x, k) for k, x in v.items() if x not in (None, [], {})}
        if isinstance(v, list):
            return [clean(x) for x in v]
        if key.endswith("_at") and isinstance(v, int) and v > 10**11:
            return Clock(v)
        return v

    return clean(record)
