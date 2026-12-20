"""What each ACP agent says beyond the protocol (contracts v2.14, docs/10-p5.html section 2).

The Agent Client Protocol covers messages, tool calls and permission requests. Agents add their
own: who their subagents are, which commands went on running in the background, and that the
account ran out of quota. orca reads each agent's additions in a "dialect"
(tmp/orca/src/main/acp/acp-dialects/, the interface in acp-dialect.ts:219-437). pepo ports the
three kinds a chat shows:

- helpers: subagents and background tasks, as a roster the chat keeps and tells
  (orca toolSubagents, toolBackgroundTasks, notification):
    Grok       session updates subagent_spawned / subagent_progress / subagent_finished
               (grok-subagents.ts:8-106) and task_backgrounded / task_completed
               (grok-background-tasks.ts:5-45);
    Droid      its Task tool call is the subagent, keyed by the call id (droid-subagents.ts:20-53);
    OpenCode   child sessions, once the client opts in: opencode/session/child_update
               (opencode-child-sessions.ts:5-103), and background shells: a completed call whose
               metadata still says running (opencode-background-shells.ts:6-103);
- quota: a turn that ended because the account or the model is out of quota, with the time it
  resets when the agent names one (orca promptFailure):
    Antigravity its notice line in the reply, or the same words in a prompt error
               (antigravity-quota-notice.ts:5-38);
    Devin      "Reached free model rate limit", "usage quota has been exhausted", with a relative
               or a UTC reset (devin-rate-limit.ts:6-52);
    OpenCode   error data errorName provider.quota / provider.rate-limit (opencode-dialect.ts:34-96);
    Gemini     error code 429 (gemini-dialect.ts:6); Grok its rate-limit error code
               (grok-dialect.ts:293-294);
- the wait a notice names: "Resets in 2h30m0s", "retry in 3 hours and 5 minutes"
  (provider-reset-wait.ts:1-37).

Not ported: what orca's dialects do for its own chat window (model menus and effort variants,
context-usage meters, conversation copies, steering a running prompt, stopping one subagent from
the window). pepo's chat has no such controls.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any

HelperState = str  # "working" | "completed" | "failed" | "stopped"


@dataclass
class Helper:
    id: str
    kind: str  # "subagent" | "background"
    label: str | None = None
    state: HelperState = "working"
    tokens: int | None = None
    detail: str | None = None  # a finished subagent's reply, or why it failed

    def to_dict(self) -> dict[str, Any]:
        out = {"id": self.id, "kind": self.kind, "label": self.label, "state": self.state}
        if self.tokens:
            out["tokens"] = self.tokens
        return out


@dataclass(frozen=True)
class HelperUpdate:
    id: str
    kind: str
    state: HelperState | None = None
    label: str | None = None
    tokens: int | None = None
    detail: str | None = None
    known_only: bool = False  # applies only to a helper already in the roster


@dataclass(frozen=True)
class QuotaFailure:
    """A turn ended on a usage limit. resets_at: epoch milliseconds, when the agent named it."""

    detail: str
    resets_at: int | None = None
    window: str | None = None  # "weekly"


# ---------------------------------------------------------------------------- the wait

_RESET_LEAD = re.compile(r"\b(?:resets? (?:in|after)|retry in)\s+", re.IGNORECASE)
_PART = re.compile(
    r"^(\d{1,9}(?:\.\d{1,12})?)\s*"
    r"(milliseconds?|ms|days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)(?![a-z])"
    r"(?:\s*,)?(?:\s*and)?\s*",
    re.IGNORECASE,
)
_UNIT_MS = {"ms": 1, "d": 86_400_000, "h": 3_600_000, "m": 60_000, "s": 1_000}


def _unit_ms(unit: str) -> int:
    low = unit.lower()
    if low == "ms" or low.startswith("milli"):
        return 1
    if low.startswith("mi") or low == "m":
        return 60_000
    return _UNIT_MS[low[0]]


def reset_wait_ms(text: str) -> float | None:
    """provider-reset-wait.ts:22-37: the wait a notice names after its lead, None for none."""
    lead = _RESET_LEAD.search(text)
    if not lead:
        return None
    rest = text[lead.end() :]
    total, parts = 0.0, 0
    while parts < 6:
        part = _PART.match(rest)
        if not part:
            break
        total += float(part.group(1)) * _unit_ms(part.group(2))
        parts += 1
        rest = rest[part.end() :]
    return total if parts and total > 0 else None


def _resets_at(text: str, at_ms: int) -> int | None:
    wait = reset_wait_ms(text)
    return None if wait is None else int(at_ms + wait + 0.999)


def describe_reset(resets_at: int | None, now_ms: int | None = None) -> str:
    if resets_at is None:
        return ""
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    left = max(0, resets_at - now_ms) // 60_000
    hours, minutes = divmod(left, 60)
    span = f"{hours} h {minutes} min" if hours else f"{minutes} min"
    at = time.strftime("%H:%M", time.localtime(resets_at / 1000))
    return f" It resets at {at} (in {span})."


# ---------------------------------------------------------------------------- quota per agent

# antigravity-quota-notice.ts:11-12: only these leads are agy's own lines
_AGY_NOTICE = re.compile(
    r"^\u26a0 (?:Individual quota reached|You have exhausted your (?:quota|capacity) on this model)\b"
)
_AGY_WORDS = re.compile(
    r"Individual quota reached|exhausted your (?:quota|capacity) on this model", re.IGNORECASE
)
_DEVIN_FREE = re.compile(r"\bReached free model rate limit\b", re.IGNORECASE)
_DEVIN_QUOTA = re.compile(r"\busage quota has been exhausted\b", re.IGNORECASE)
_DEVIN_WEEKLY = re.compile(r"\bweekly usage quota has been exhausted\b", re.IGNORECASE)
_DEVIN_UTC = re.compile(r"\bat (\d{1,2}):(\d{2}) UTC\b", re.IGNORECASE)
GROK_RATE_LIMITED = -32003  # grok-dialect.ts RATE_LIMITED_ERROR_CODE


def is_agy_quota_notice(text: str) -> bool:
    """antigravity-quota-notice.ts:16-22: a reply chunk that is wholly agy's notice."""
    if len(text) > 2048:
        return False
    line = text.strip()
    return "\n" not in line and bool(_AGY_NOTICE.match(line))


def _devin(words: str, at_ms: int) -> QuotaFailure | None:
    if not _DEVIN_FREE.search(words) and not _DEVIN_QUOTA.search(words):
        return None
    resets = _resets_at(words, at_ms)
    if resets is None:
        m = _DEVIN_UTC.search(words)
        if m and int(m.group(1)) <= 23 and int(m.group(2)) <= 59:
            day = time.gmtime(at_ms / 1000)
            import calendar

            base = calendar.timegm((day.tm_year, day.tm_mon, day.tm_mday, 0, 0, 0)) * 1000
            # the text drops seconds: the end of its minute is never before the real reset
            resets = base + (int(m.group(1)) * 60 + int(m.group(2)) + 1) * 60_000
            if resets <= at_ms:
                resets += 86_400_000
    return QuotaFailure(words.strip(), resets, "weekly" if _DEVIN_WEEKLY.search(words) else None)


def prompt_failure(
    agent: str, code: Any, message: str, data: Any, at_ms: int | None = None
) -> QuotaFailure | None:
    """A session/prompt error that is a usage limit, per agent (orca promptFailure)."""
    at_ms = int(time.time() * 1000) if at_ms is None else at_ms
    words = "\n".join(
        str(x)
        for x in (
            data.get("message")
            if isinstance(data, dict)
            else data
            if isinstance(data, str)
            else "",
            message,
        )
        if x
    )
    if agent == "antigravity":
        if _AGY_WORDS.search(words):
            return QuotaFailure(words.strip().lstrip("\u26a0").strip(), _resets_at(words, at_ms))
        return None
    if agent == "devin":
        return _devin(words, at_ms)
    if agent in ("opencode", "opencode2"):
        name = data.get("errorName") if isinstance(data, dict) else None
        if name in ("provider.quota", "provider.rate-limit"):
            retry = data.get("retryAfterMs") if isinstance(data, dict) else None
            resets = int(at_ms + retry) if isinstance(retry, int | float) and retry > 0 else None
            return QuotaFailure(words.strip() or str(name), resets or _resets_at(words, at_ms))
        return None
    if agent == "gemini":
        return QuotaFailure(words.strip() or "rate limited") if code == 429 else None
    if agent == "grok":
        return QuotaFailure(words.strip() or "rate limited") if code == GROK_RATE_LIMITED else None
    return None


def reply_notice(agent: str, text: str, at_ms: int | None = None) -> QuotaFailure | None:
    """A reply chunk that is the agent's own notice of a usage limit (agy)."""
    if agent != "antigravity" or not is_agy_quota_notice(text):
        return None
    at_ms = int(time.time() * 1000) if at_ms is None else at_ms
    line = text.strip()
    return QuotaFailure(line.lstrip("\u26a0").strip(), _resets_at(line, at_ms))


# ---------------------------------------------------------------------------- helpers per agent

# grok-subagents.ts:58-68
_GROK_STATES = {
    "completed": "completed",
    "success": "completed",
    "failed": "failed",
    "error": "failed",
    "cancelled": "stopped",
    "killed": "stopped",
    "stopped": "stopped",
    "pending": "working",
    "running": "working",
}
_GROK_MACHINE = re.compile(r"<subagent_(meta|result)>[\s\S]*?</subagent_\1>")
_GROK_SUBAGENT_TASK = re.compile(r"^\[subagent[:\]]")
# droid-subagents.ts:17: what Droid writes for a call that a Stop or its own shutdown cut off
_DROID_INTERRUPTED = re.compile(r"^Tool execution (?:cancelled by user|was interrupted)$")
OPENCODE_CHILD_CAPABILITY = "opencode/child-session-updates"  # opencode-child-sessions.ts:6
OPENCODE_CHILD_METHOD = "opencode/session/child_update"
# opencode-child-sessions.ts:30-36
_OPENCODE_CHILD = {
    "created": "working",
    "running": "working",
    "completed": "completed",
    "failed": "failed",
    "interrupted": "stopped",
}


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def session_update(agent: str, update: dict[str, Any]) -> list[HelperUpdate]:
    """A session/update the protocol does not define (Grok's)."""
    if agent != "grok":
        return []
    kind = update.get("sessionUpdate")
    sid = _text(update.get("subagent_id"))
    if kind == "subagent_spawned" and sid:
        label = _text(update.get("description")) or _text(update.get("subagent_type"))
        return [HelperUpdate(sid, "subagent", "working", label)]
    if kind == "subagent_progress" and sid:
        tokens = update.get("tokens_used")
        return [HelperUpdate(sid, "subagent", tokens=tokens if isinstance(tokens, int) else None)]
    if kind == "subagent_finished" and sid:
        state = _GROK_STATES.get(str(update.get("status")))
        output = update.get("output")
        reply = _GROK_MACHINE.sub("", output).strip() if isinstance(output, str) else None
        return [
            HelperUpdate(sid, "subagent", state, detail=reply if state == "completed" else None)
        ]
    if kind == "task_backgrounded":
        tid = _text(update.get("task_id"))
        command = update.get("command") or ""
        if not tid or _GROK_SUBAGENT_TASK.match(str(command)):
            return []  # a subagent's own task: the subagent updates tell it
        label = (
            _text(update.get("description"))
            or _text(update.get("display_command"))
            or _text(command)
        )
        return [HelperUpdate(tid, "background", "working", label)]
    if kind == "task_completed":
        snap = update.get("task_snapshot")
        tid = _text(snap.get("task_id")) if isinstance(snap, dict) else None
        if not tid:
            return []
        if snap.get("explicitly_killed") is True:
            state = "stopped"
        else:
            code = snap.get("exit_code")
            state = (
                "failed"
                if isinstance(code, int) and code != 0 or snap.get("error")
                else "completed"
            )
        return [HelperUpdate(tid, "background", state, known_only=True)]
    return []


def tool_update(
    agent: str, update: dict[str, Any], name: str, tool_in: dict[str, Any]
) -> list[HelperUpdate]:
    """What a tool_call or tool_call_update says about helpers. `name` and `tool_in` are the
    call's as pepo read them (pepo.chat.acp_client.tool_input)."""
    tid = str(update.get("toolCallId") or "")
    status = update.get("status")
    raw_out = update.get("rawOutput")
    if agent == "droid":
        raw_in = update.get("rawInput") if isinstance(update.get("rawInput"), dict) else tool_in
        title = str(update.get("title") or name)
        if "Task" not in (name, title) and update.get("_pepo_task") is not True:
            return []
        output = _text(raw_out.get("text")) if isinstance(raw_out, dict) else None
        if status == "failed":
            if output and _DROID_INTERRUPTED.match(output):
                return [HelperUpdate(tid, "subagent", "stopped", known_only=True)]
            # a Task refused before it started never ran a subagent
            return [HelperUpdate(tid, "subagent", "failed", detail=output, known_only=True)]
        if status == "completed":
            # at a turn's end Droid closes a backgrounded Task with no result while its subagent
            # may still run; the result comes on a later update
            if not isinstance(raw_out, dict) or "text" not in raw_out:
                return []
            return [HelperUpdate(tid, "subagent", "completed", detail=output)]
        meta = update.get("_meta")
        linked = isinstance(meta, dict) and isinstance(meta.get("subagent_session_info"), dict)
        if status == "pending" and not linked:
            return []  # may still wait for approval
        label = _text(raw_in.get("description")) or _text(raw_in.get("subagent_type"))
        return [HelperUpdate(tid, "subagent", "working", label)]
    if agent in ("opencode", "opencode2"):
        meta = raw_out.get("metadata") if isinstance(raw_out, dict) else None
        shell = _text(meta.get("shellID")) if isinstance(meta, dict) else None
        if not shell or status not in ("completed", "failed"):
            return []
        shell_status = str(meta.get("status") or "").lower()
        if status == "completed" and shell_status == "running":
            label = _text(tool_in.get("command")) or (name if name and name != "tool" else None)
            return [HelperUpdate(shell, "background", "working", label)]
        if meta.get("killed") is True or shell_status in ("killed", "cancelled"):
            return [HelperUpdate(shell, "background", "stopped", known_only=True)]
        exit_code = meta.get("exit")
        if shell_status in ("failed", "timeout") or (isinstance(exit_code, int) and exit_code != 0):
            return [HelperUpdate(shell, "background", "failed", known_only=True)]
        if shell_status in ("completed", "exited") or exit_code == 0:
            return [HelperUpdate(shell, "background", "completed", known_only=True)]
    return []


def notification(agent: str, method: str, params: Any) -> list[HelperUpdate]:
    """A notification that is not session/update (OpenCode's child sessions)."""
    if agent not in ("opencode", "opencode2") or method != OPENCODE_CHILD_METHOD:
        return []
    if not isinstance(params, dict) or params.get("type") != "status":
        return []
    meta = params.get("_meta")
    if isinstance(meta, dict) and meta.get("isReplay") is True:
        return []
    child = _text(params.get("childSessionId"))
    state = _OPENCODE_CHILD.get(str(params.get("status")))
    if not child or state is None:
        return []
    error = params.get("error")
    detail = _text(error.get("message")) if isinstance(error, dict) else None
    return [HelperUpdate(child, "subagent", state, _text(params.get("title")), detail=detail)]


def client_meta(agent: str) -> dict[str, Any] | None:
    """What the client says it understands, for an agent that reports more once asked
    (opencode-child-sessions.ts:6: opted in through clientCapabilities._meta)."""
    if agent in ("opencode", "opencode2"):
        return {OPENCODE_CHILD_CAPABILITY: True}
    return None


class Roster:
    """A chat's helpers: who runs, and what changed with one update."""

    def __init__(self) -> None:
        self.helpers: dict[str, Helper] = {}

    def apply(self, update: HelperUpdate) -> str | None:
        """The words for the chat when this update changed what a person would see: a start or
        an ending. None for progress, a repeat, or an update about a helper nobody knows."""
        known = self.helpers.get(update.id)
        if known is None:
            if update.known_only or update.state is None:
                return None
            self.helpers[update.id] = Helper(
                update.id, update.kind, update.label, update.state, update.tokens, update.detail
            )
            return self._words(self.helpers[update.id], started=True)
        if update.label and not known.label:
            known.label = update.label
        if update.tokens:
            known.tokens = update.tokens
        if update.detail:
            known.detail = update.detail
        if update.state is None or update.state == known.state:
            return None
        restarted = known.state != "working" and update.state == "working"
        known.state = update.state
        return self._words(known, started=restarted)

    @staticmethod
    def _words(h: Helper, *, started: bool) -> str:
        what = "Subagent" if h.kind == "subagent" else "Background task"
        name = f": {h.label}" if h.label else ""
        if started or h.state == "working":
            return f"{what} started{name}"
        ending = {"completed": "finished", "failed": "failed", "stopped": "stopped"}[h.state]
        why = f" ({h.detail.splitlines()[0][:200]})" if h.state == "failed" and h.detail else ""
        return f"{what} {ending}{name}{why}"

    def running(self, kind: str | None = None) -> list[Helper]:
        return [
            h
            for h in self.helpers.values()
            if h.state == "working" and (kind is None or h.kind == kind)
        ]

    def snapshot(self) -> list[dict[str, Any]]:
        return [h.to_dict() for h in self.helpers.values()]

    def settle_turn(self, outcome_ok: bool) -> None:
        """A turn ended: helpers that finished are forgotten. One still working stays, whether a
        background task or a subagent: both can outlive the turn that started them (Droid closes
        a backgrounded Task's call with no result while its subagent runs on,
        droid-subagents.ts:36-41), and their endings come on a later update."""
        for h in list(self.helpers.values()):
            if h.state != "working":
                del self.helpers[h.id]
