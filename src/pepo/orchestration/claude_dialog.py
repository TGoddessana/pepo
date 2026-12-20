"""Claude Code's own permission dialog: is it on the worker's screen, and how did it close.

- shows_dialog, dialog_warning: tmp/orca/src/main/runtime/terminal/wait/claude-open-dialog-hold.ts
- read_tool_record, close_how, took_answer: tmp/orca/src/main/runtime/orchestration/workers/
  approvals/claude-tool-result-close.ts (probed there on Claude 2.1.322). Hook events do not name
  every close: an allowed command fires PostToolUse only when it finishes, and a deny by a hook
  fires nothing, so the transcript is asked when there is one.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from typing import Any, Literal

DIALOG_REGION_LINES = 14
# Claude 2.1.346 writes them in lower case ("tab to amend · ... · esc to cancel", docs/07 S1)
_FOOTER = re.compile(r"Enter to select|Esc to cancel", re.I)
_CURSORED = re.compile(r"^\s*❯ \d+\. ")
_OPTION = re.compile(r"^\s+\d+\. ")
_RULE = re.compile(r"^\s*╌")
_BOX = re.compile(r"^\s*│ ?")
_PROCEED = re.compile(r"Do you want to proceed\?")
# Claude's words for a check no hook may approve (terminal-worker-approval-hold.ts:74)
_PERSON_ONLY = re.compile(r"\bhooks\b[^.]*\bcannot (?:approve|grant)\b", re.I)


def _region(lines: list[str], n: int) -> list[str]:
    return [ln for ln in lines if ln.strip()][-n:]


def shows_dialog(lines: list[str]) -> bool:
    region = _region(lines, DIALOG_REGION_LINES)
    if any(_FOOTER.search(ln) for ln in region):
        return True
    # plan approval has no footer: a cursored option directly above or below another one
    for i, ln in enumerate(region):
        near = [region[j] for j in (i - 1, i + 1) if 0 <= j < len(region)]
        if _CURSORED.match(ln) and any(_OPTION.match(o) for o in near):
            return True
    return False


def dialog_warning(lines: list[str]) -> str | None:
    """The warning Claude prints under a command it flagged: the boxed paragraph between the rule
    that closes the command's box and "Do you want to proceed?"."""
    region = _region(lines, DIALOG_REGION_LINES * 2)
    proceed = max((i for i, ln in enumerate(region) if _PROCEED.search(ln)), default=-1)
    rules = [i for i, ln in enumerate(region[: max(proceed, 0)]) if _RULE.match(ln)]
    if proceed == -1 or not rules:
        return None
    words = [_BOX.sub("", ln).strip() for ln in region[rules[-1] + 1 : proceed] if _BOX.match(ln)]
    return " ".join(w for w in words if w) or None


def is_person_only(warning: str | None) -> bool:
    return bool(warning and _PERSON_ONLY.search(warning))


# ------------------------------------------------------------------ the transcript

TAIL_BYTES = 512 * 1024
_USER_DENIED = "The user doesn't want to proceed with this tool use"
_AUTO_DENIED = "denied by a built-in Claude Code safety check"
_SCRIPT_DENIED = re.compile(r"^Permission denied for \S+: +")

Close = tuple[str, str | None]  # (closed_by, decision) as in models.WorkerApproval


@dataclass
class ToolRecord:
    """What the transcript holds for one call so far."""

    seen: bool = False  # the call itself is written
    hook_decision: Literal["allow", "deny"] | None = None  # the hook answer Claude took
    result: tuple[bool, str] | None = None  # (is_error, text)


def read_tool_record(path: str | None, tool_use_id: str | None) -> ToolRecord:
    """Empty when there is no such file or call. Blocking: the last 512 KB of a local file."""
    out = ToolRecord()
    if not path or not tool_use_id:
        return out
    try:
        # the path came with a hook event: a FIFO or a device would never finish a read
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode):
                return out
            f.seek(max(0, st.st_size - TAIL_BYTES))
            text = f.read(TAIL_BYTES).decode("utf-8", "replace")
    except OSError:
        return out
    for line in text.split("\n"):
        if tool_use_id not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            _read_entry(entry, tool_use_id, out)
    return out


def _read_entry(entry: dict[str, Any], tool_use_id: str, out: ToolRecord) -> None:
    att = entry.get("attachment")
    if (
        isinstance(att, dict)
        and att.get("type") == "hook_permission_decision"
        and att.get("toolUseID") == tool_use_id
        and att.get("decision") in ("allow", "deny")
    ):
        out.hook_decision = out.hook_decision or att["decision"]
    msg = entry.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use" and block.get("id") == tool_use_id:
            out.seen = True
        elif block.get("type") == "tool_result" and block.get("tool_use_id") == tool_use_id:
            out.result = out.result or (block.get("is_error") is True, _text(block.get("content")))


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            p["text"] for p in content if isinstance(p, dict) and isinstance(p.get("text"), str)
        )
    return ""


def close_how(record: ToolRecord) -> Close | None:
    """Who closed a prompt pepo did not answer; None when the transcript names no one."""
    if record.result is None:
        return None
    is_error, text = record.result
    if not is_error:
        return ("worker-terminal", "allow")
    if text.startswith(_USER_DENIED):
        return ("worker-terminal", "deny")
    if _AUTO_DENIED in text:
        return ("auto", "deny")
    return None


def took_answer(record: ToolRecord, decision: str, message: str) -> bool | None:
    """Whether Claude took the answer pepo's hook gave for this call; None: nothing says yet."""
    if record.hook_decision:
        return record.hook_decision == decision
    if record.result is None:
        return None
    is_error, text = record.result
    if decision == "deny":
        text = text.strip()
        return is_error and message.strip() in (text, _SCRIPT_DENIED.sub("", text))
    how = close_how(record)  # an allowed command that fails is an error result too
    return not (how is not None and how[1] == "deny")
