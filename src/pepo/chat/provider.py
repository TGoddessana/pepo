"""The adapter for structured sessions that are not the Claude Agent SDK: Codex's app-server and
every ACP agent (docs/10-p5.html sections 1 and 2).

pepo.chat.service talks to one adapter per chat. The Claude one is pepo.chat.adapter (SDK types);
this module is the other, and has the same function names. Its clients (CodexClient, AcpClient)
have the surface of ClaudeSDKClient that the service uses: connect, query, receive_response,
interrupt, disconnect. They yield the three message types below instead of SDK messages, and they
call `can_use_tool(tool_name, input, ctx)` for every approval and question, which answers with a
Reply. Tool names are Claude's where one fits (Bash, Edit, AskUserQuestion), so tool policies, the
`pepo ...` auto-allow and the cards work the same for every agent.

Nothing here imports claude_agent_sdk.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from pepo.contracts.models import PermissionDecision, Question, QuestionOption
from pepo.contracts.status import TurnOutcome

SUMMARY_MAX = 120
RESULT_TEXT_MAX = 8000
_SUMMARY_KEYS = ("command", "file_path", "path", "pattern", "url", "query", "description", "prompt")

# ---------------------------------------------------------------------------- messages


@dataclass
class SessionStarted:
    """The provider's own id of the conversation (Codex thread id, ACP session id)."""

    session_id: str


@dataclass
class SessionEvents:
    """ChatEvent (kind, data) pairs, in order."""

    events: list[tuple[str, dict[str, Any]]]


@dataclass
class TurnEnd:
    outcome: TurnOutcome
    error: str | None = None
    session_id: str | None = None
    duration_ms: int | None = None
    cost_usd: float | None = None
    usage: dict[str, Any] | None = None


@dataclass
class RequestContext:
    """What can_use_tool gets as its third argument (the SDK's ToolPermissionContext shape)."""

    tool_use_id: str
    display_name: str | None = None
    title: str | None = None
    description: str | None = None
    blocked_path: str | None = None
    decision_reason: str | None = None
    suggestions: list[Any] = field(default_factory=list)


@dataclass
class Reply:
    """An answer to an approval or a question, before it is put in a provider's own words."""

    kind: Literal["allow", "allow_session", "deny", "cancel", "answers"]
    message: str | None = None
    updated_input: dict[str, Any] | None = None
    answers: dict[str, str | list[str]] | None = None
    by: str | None = None

    @property
    def allowed(self) -> bool:
        return self.kind in ("allow", "allow_session", "answers")


class ReplyError(ValueError):
    pass


# ---------------------------------------------------------------------------- summaries


def one_line(text: Any, limit: int = SUMMARY_MAX) -> str:
    s = " ".join(str(text).split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def tool_summary(name: str, inp: dict[str, Any] | None) -> str:
    inp = inp or {}
    if name == "AskUserQuestion":
        qs = inp.get("questions") or []
        if qs and isinstance(qs[0], dict):
            return one_line(qs[0].get("question", ""))
    for k in _SUMMARY_KEYS:
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            return one_line(v)
    for v in inp.values():
        if isinstance(v, str) and v.strip():
            return one_line(v)
    return ""


def clip(text: Any) -> str:
    s = "" if text is None else str(text)
    return s if len(s) <= RESULT_TEXT_MAX else s[:RESULT_TEXT_MAX] + "\n…"


def tool_use(tool_use_id: str, name: str, inp: dict[str, Any], **extra: Any) -> tuple[str, dict]:
    data = {"tool_use_id": tool_use_id, "name": name, "input": inp, **extra}
    data.setdefault("summary", tool_summary(name, inp))
    return "tool_use", data


def tool_result(tool_use_id: str, text: Any, *, is_error: bool = False) -> tuple[str, dict]:
    return "tool_result", {"tool_use_id": tool_use_id, "is_error": is_error, "text": clip(text)}


# ---------------------------------------------------------------------------- adapter surface
# (the names pepo.chat.service calls on whichever adapter a chat has)


def message_events(msg: Any) -> list[tuple[str, dict[str, Any]]]:
    return list(msg.events) if isinstance(msg, SessionEvents) else []


def init_session_id(msg: Any) -> str | None:
    return msg.session_id if isinstance(msg, SessionStarted) else None


def turn_end(msg: Any) -> TurnEnd | None:
    return msg if isinstance(msg, TurnEnd) else None


def is_plan(tool_name: str | None, inp: dict[str, Any] | None) -> bool:
    return False


def permission_data(
    request_id: str, tool_name: str, inp: dict[str, Any], ctx: Any
) -> dict[str, Any]:
    """permission_request data (models.ChatEventKind comment)."""
    data: dict[str, Any] = {
        "request_id": request_id,
        "tool_name": tool_name,
        "input": inp,
        "summary": tool_summary(tool_name, inp),
    }
    for key in ("display_name", "description", "blocked_path", "decision_reason", "title"):
        v = getattr(ctx, key, None)
        if v:
            data[key] = v
    return data


def question_id(q: dict[str, Any], index: int) -> str:
    for k in ("question", "header"):
        v = q.get(k)
        if isinstance(v, str) and v.strip():
            return v
    return f"question-{index + 1}"


def _questions(inp: dict[str, Any]) -> list[dict[str, Any]]:
    return [q for q in (inp.get("questions") or []) if isinstance(q, dict)]


def to_questions(inp: dict[str, Any]) -> list[Question]:
    out = []
    for i, q in enumerate(_questions(inp)):
        opts = [
            QuestionOption(label=str(o["label"]), description=o.get("description") or None)
            for o in q.get("options") or []
            if isinstance(o, dict) and o.get("label")
        ]
        out.append(
            Question(
                text=question_id(q, i),
                header=q.get("header") or None,
                options=opts,
                multi=bool(q.get("multiSelect")),
            )
        )
    return out


def permission_reply(
    decision: PermissionDecision,
    suggestions: list[Any],
    *,
    plan: bool = False,
    by: str | None = None,
) -> Reply:
    if decision.decision == "allow_session":
        return Reply("allow_session", updated_input=decision.updated_input, by=by)
    if decision.decision == "allow_once":
        return Reply("allow", updated_input=decision.updated_input, by=by)
    return Reply("deny", message=decision.message, by=by)


def question_reply(
    inp: dict[str, Any], answers: dict[str, str | list[str]]
) -> tuple[Reply, dict[str, str | list[str]]]:
    """Keys are the question text, as for Claude; q1, q2 ... and the header are accepted too."""
    out: dict[str, str | list[str]] = {}
    for i, q in enumerate(_questions(inp)):
        qid = question_id(q, i)
        raw = answers.get(qid)
        if raw is None and isinstance(q.get("header"), str):
            raw = answers.get(q["header"])
        if raw is None:
            raw = answers.get(f"q{i + 1}")
        if raw is None:
            continue
        values = [raw] if isinstance(raw, str) else [str(v) for v in raw]
        values = [v.strip() for v in values if v and v.strip()]
        if not values:
            continue
        out[qid] = values if q.get("multiSelect") else ", ".join(values)
    if not out:
        raise ReplyError("no answer for any question")
    return Reply("answers", answers=out), out


def canceled_reply() -> Reply:
    return Reply("cancel")


def deny_text(reply: Reply, *, what: str = "this action") -> str | None:
    """The words an agent is told after a deny with a reason (the same as pepo.chat.adapter)."""
    if not reply.message:
        return None
    who = "Your coordinator" if reply.by == "coordinator" else "The user"
    return f"{who} denied {what} and said:\n{reply.message}"


# ---------------------------------------------------------------------------- clients


def full_env(own: dict[str, str]) -> dict[str, str]:
    """The process env of a chat: the daemon's, with the session's values on top. A value blanked
    by pepo.chat.service.process_env (the daemon's own identity) is dropped."""
    from pepo.contracts.launchenv import apply_removed

    env = {**os.environ, **own}
    # v2.14: and the variables the launch asked to be left out (pepo.contracts.launchenv)
    return apply_removed({k: v for k, v in env.items() if not (k in own and own[k] == "")})


class ProviderClient:
    """What CodexClient and AcpClient share: the message queue of the running turn."""

    name = "agent"

    def __init__(self) -> None:
        self._out: asyncio.Queue[Any] = asyncio.Queue()
        self._turn_open = False

    def _emit(self, *events: tuple[str, dict[str, Any]]) -> None:
        if events:
            self._out.put_nowait(SessionEvents(list(events)))

    def _end(self, end: TurnEnd) -> None:
        if self._turn_open:
            self._turn_open = False
            self._out.put_nowait(end)

    def _begin(self) -> None:
        while not self._out.empty():  # nothing of an earlier turn is this turn's
            self._out.get_nowait()
        self._turn_open = True

    async def receive_response(self) -> AsyncIterator[Any]:
        while True:
            msg = await self._out.get()
            yield msg
            if isinstance(msg, TurnEnd):
                return


def make_client(*, agent: str, **kw: Any) -> Any:
    """The client for a chat of `agent` (catalog `chat` kind "codex" or "acp")."""
    from pepo.agents.catalog import get_spec

    spec = get_spec(agent)
    if spec.chat == "codex":
        from .codex_client import CodexClient

        return CodexClient(agent=agent, **kw)
    if spec.chat == "acp":
        from .acp_client import AcpClient

        return AcpClient(agent=agent, **kw)
    raise ValueError(f"{agent} has no structured session")


CanUseTool = Callable[[str, dict[str, Any], Any], Any]
