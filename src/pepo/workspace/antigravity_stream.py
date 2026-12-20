"""Reading `agy --output-format=stream-json` for the AI commit / PR generators (docs/09-p4.html
"생성 에이전트"). Ported from orca
(tmp/orca/src/shared/text-generation/output/antigravity-generation-stream.ts:68-293).

agy prints one JSON event per line, but not always: a log line can sit between events, and an
event can be pretty-printed over several lines. v2.11 read the output one line at a time and gave
up on the first line that was not JSON. orca recovers the objects by their braces instead:

- a line that starts like an object (`{` then `"` or `}`) and whose braces balance is tried as one
  event; a log line that happens to start with `{` is skipped (:210-221);
- an object that opens on one line and closes on a later one is found by counting braces outside
  strings (analyzeLineBraces, :90-121), and tried as one event when its body looks like an object
  (:123-139). A string never spans lines in JSON, so a line that ends inside a string resets the
  search;
- a candidate that does not parse is not retried forever: at most three failed candidates may
  enclose a line (MAX_MULTILINE_PARSE_DEPTH, :141), which bounds the work to three times the
  output.

Then the events are read as orca reads them (:246-293): the last `result` event with status
SUCCESS carries the answer; an `error` event, or a result that is not SUCCESS, is the failure,
with the first text found under message, error or detail (:28-66).
"""

from __future__ import annotations

import json
from typing import Any

MAX_ERROR_EXTRACT_DEPTH = 16
MAX_ERROR_EXTRACT_VISITS = 64
MAX_MULTILINE_PARSE_DEPTH = 3
INVALID_EVENTS = "Antigravity returned invalid JSON events."
INVALID_RESULT = "Antigravity returned an invalid result."
NO_FINAL_RESULT = "Antigravity returned no final result."
REPORTED_ERROR = "Antigravity reported an error."


class AntigravityOutputError(Exception):
    pass


def extract_error_text(root: Any) -> str | None:
    """:28-58: the first non-empty text, looking at message before error before detail."""
    stack: list[tuple[Any, int]] = [(root, 0)]
    visited: list[int] = []
    while stack:
        value, depth = stack.pop()
        if isinstance(value, str):
            if value.strip():
                return value.strip()
            continue
        if (
            depth >= MAX_ERROR_EXTRACT_DEPTH
            or len(visited) >= MAX_ERROR_EXTRACT_VISITS
            or not isinstance(value, dict)
            or id(value) in visited
        ):
            continue
        visited.append(id(value))
        # pushed in reverse order, so message is looked at first
        for key in ("detail", "error", "message"):
            if key in value:
                stack.append((value[key], depth + 1))
    return None


def _starts_like_object(trimmed: str) -> bool:
    if not trimmed.startswith("{"):
        return False
    for ch in trimmed[1:]:
        if ch in " \t\n\r":
            continue
        return ch in '"}'
    return True


def _braces(line: str) -> tuple[bool, int, int]:
    """(the line does not end inside a string, the change in depth, the lowest depth reached)."""
    depth = low = 0
    in_string = escaped = False
    for ch in line:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            low = min(low, depth)
    return not in_string, depth, low


def parse_json_objects(lines: list[str]) -> list[dict[str, Any]]:
    """Every JSON object in `lines`, whether it sits on one line or is spread over several."""
    count = len(lines)
    single = [False] * count
    match_end = [-1] * count
    open_stack: list[tuple[int, int]] = []  # (line, depth before it)
    depth = 0
    for i, line in enumerate(lines):
        starts = _starts_like_object(line.strip())
        if not open_stack and not starts:
            continue
        valid, delta, low = _braces(line)
        if not valid:
            open_stack.clear()
            depth = 0
            continue
        start_depth, low_depth, end_depth = depth, depth + low, depth + delta
        while open_stack and low_depth <= open_stack[-1][1]:
            index, at = open_stack.pop()
            if low_depth == at and end_depth == at:
                match_end[index] = i
        if starts and low >= 0:
            if delta == 0:
                single[i] = True
            elif delta > 0:
                open_stack.append((i, start_depth))
        depth = end_depth if open_stack else 0
    next_non_blank = [-1] * (count + 1)
    for i in range(count - 1, -1, -1):
        next_non_blank[i] = i if lines[i].strip() else next_non_blank[i + 1]

    def body_looks_like_object(start: int, end: int) -> bool:
        if len(lines[start].strip()) > 1:
            return True
        nxt = next_non_blank[start + 1]
        if nxt < 0 or nxt > end:
            return False
        return lines[nxt].lstrip()[:1] in ('"', "}")

    objects: list[dict[str, Any]] = []
    failed_ends: list[int] = []
    i = 0
    while i < count:
        while failed_ends and failed_ends[-1] < i:
            failed_ends.pop()
        if single[i]:
            try:
                value = json.loads(lines[i].strip())
            except ValueError:
                value = None  # a log line that happens to start with '{'
            if isinstance(value, dict):
                objects.append(value)
                i += 1
                continue
        end = match_end[i]
        if (
            end < 0
            or len(failed_ends) >= MAX_MULTILINE_PARSE_DEPTH
            or not body_looks_like_object(i, end)
        ):
            i += 1
            continue
        try:
            value = json.loads("\n".join(lines[i : end + 1]))
        except ValueError:
            value = None
        if isinstance(value, dict):
            objects.append(value)
            i = end + 1
            continue
        failed_ends.append(end)
        i += 1
    return objects


def parse_output(stdout: str) -> str:
    """The answer of one agy generation run. Raises AntigravityOutputError with orca's words."""
    lines = stdout.removeprefix("\ufeff").replace("\r\n", "\n").split("\n")
    has_content = any(line.strip() for line in lines)
    saw_event = False
    stream_error: str | None = None
    response: str | None = None
    for value in parse_json_objects(lines):
        if not isinstance(value.get("event"), str):
            continue
        saw_event = True
        if value["event"] == "error":
            stream_error = (
                extract_error_text(value.get("error"))
                or extract_error_text(value.get("message"))
                or REPORTED_ERROR
            )
            continue
        if value["event"] == "result":
            result = value.get("result")
            if not isinstance(result, dict) or not isinstance(result.get("status"), str):
                raise AntigravityOutputError(INVALID_RESULT)
            if result["status"] != "SUCCESS":
                raise AntigravityOutputError(
                    extract_error_text(result.get("error"))
                    or extract_error_text(result.get("message"))
                    or stream_error
                    or extract_error_text(result.get("response"))
                    or REPORTED_ERROR
                )
            if not isinstance(result.get("response"), str):
                raise AntigravityOutputError(INVALID_RESULT)
            response = result["response"]
    if response is not None:
        return response
    if stream_error is not None:
        raise AntigravityOutputError(stream_error)
    if has_content and not saw_event:
        raise AntigravityOutputError(INVALID_EVENTS)
    raise AntigravityOutputError(NO_FINAL_RESULT)
