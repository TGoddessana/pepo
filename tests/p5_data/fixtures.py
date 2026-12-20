"""Synthetic agent records for the P5 data tests, written in the agents' real formats.

Nothing here comes from a real account: ids, folders, emails and text are made up.
- Claude Code transcript: <home>/projects/<folder>/<session>.jsonl, one JSON object per line
  (`user` / `assistant` lines with message, usage, cwd, sessionId, timestamp).
- Codex rollout: <home>/sessions/YYYY/MM/DD/rollout-<time>-<uuid>.jsonl (`session_meta`,
  `turn_context`, `response_item`, `event_msg` lines).
"""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any


def iso(ms: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms / 1000)) + f".{ms % 1000:03d}Z"


def claude_project_dir(home: Path, cwd: str) -> Path:
    """Claude names a project folder after its path with every non-alphanumeric as a dash."""
    name = "".join(c if c.isalnum() else "-" for c in cwd)
    return home / "projects" / name


def claude_user(session: str, cwd: str, at: int, text: str, **extra: Any) -> dict[str, Any]:
    return {
        "type": "user",
        "uuid": f"u-{session}-{at}",
        "sessionId": session,
        "cwd": cwd,
        "gitBranch": "main",
        "timestamp": iso(at),
        "message": {"role": "user", "content": text},
        **extra,
    }


def claude_assistant(
    session: str,
    cwd: str,
    at: int,
    text: str,
    *,
    model: str = "claude-sonnet-4-5-20250929",
    usage: dict[str, Any] | None = None,
    message_id: str | None = None,
    request_id: str | None = None,
    tool: dict[str, Any] | None = None,
) -> dict[str, Any]:
    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    if tool:
        content.append({"type": "tool_use", "id": "toolu_1", **tool})
    return {
        "type": "assistant",
        "uuid": f"a-{session}-{at}",
        "sessionId": session,
        "cwd": cwd,
        "gitBranch": "main",
        "timestamp": iso(at),
        "requestId": request_id or f"req_{session}_{at}",
        "message": {
            "id": message_id or f"msg_{session}_{at}",
            "role": "assistant",
            "model": model,
            "content": content,
            "usage": usage
            or {
                "input_tokens": 100,
                "output_tokens": 50,
                "cache_read_input_tokens": 1000,
                "cache_creation_input_tokens": 200,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 150,
                    "ephemeral_1h_input_tokens": 50,
                },
            },
        },
    }


def write_jsonl(path: Path, lines: list[dict[str, Any]], *, append: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a" if append else "w", encoding="utf-8") as f:
        for line in lines:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    return path


def claude_session(
    home: Path, session: str, cwd: str, start: int, turns: list[tuple[str, str]], **kw: Any
) -> Path:
    """A transcript of (user text, assistant text) turns, one minute apart."""
    lines: list[dict[str, Any]] = []
    at = start
    for ask, answer in turns:
        lines.append(claude_user(session, cwd, at, ask))
        lines.append(claude_assistant(session, cwd, at + 5_000, answer, **kw))
        at += 60_000
    return write_jsonl(claude_project_dir(home, cwd) / f"{session}.jsonl", lines)


def codex_usage(inp: int, cached: int, out: int, reasoning: int = 0) -> dict[str, int]:
    return {
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "output_tokens": out,
        "reasoning_output_tokens": reasoning,
        "total_tokens": inp + out,
    }


def codex_token_count(
    at: int, total: dict[str, int], last: dict[str, int], limits: dict[str, Any] | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "token_count",
        "info": {
            "total_token_usage": total,
            "last_token_usage": last,
            "model_context_window": 272000,
        },
    }
    if limits is not None:
        payload["rate_limits"] = limits
    return {"timestamp": iso(at), "type": "event_msg", "payload": payload}


def codex_session(
    home: Path,
    session: str,
    cwd: str,
    start: int,
    turns: list[tuple[str, str]],
    *,
    model: str = "gpt-5.1-codex",
    limits: dict[str, Any] | None = None,
) -> Path:
    day = time.strftime("%Y/%m/%d", time.gmtime(start / 1000))
    stamp = time.strftime("%Y-%m-%dT%H-%M-%S", time.gmtime(start / 1000))
    lines: list[dict[str, Any]] = [
        {
            "timestamp": iso(start),
            "type": "session_meta",
            "payload": {
                "id": session,
                "timestamp": iso(start),
                "cwd": cwd,
                "originator": "codex_cli_rs",
                "cli_version": "0.50.0",
            },
        }
    ]
    total = codex_usage(0, 0, 0)
    at = start
    for n, (ask, answer) in enumerate(turns):
        last = codex_usage(1000 + n * 100, 400, 200, 50)
        total = {k: total[k] + last[k] for k in total}
        lines += [
            {
                "timestamp": iso(at),
                "type": "turn_context",
                "payload": {
                    "turn_id": f"turn-{session}-{n}",
                    "cwd": cwd,
                    "model": model,
                    "approval_policy": "on-request",
                },
            },
            {
                "timestamp": iso(at),
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": ask}],
                },
            },
            {
                "timestamp": iso(at + 1000),
                "type": "event_msg",
                "payload": {"type": "user_message", "message": ask},
            },
            {
                "timestamp": iso(at + 4000),
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "shell",
                    "arguments": '{"command":["ls"]}',
                    "call_id": f"call_{n}",
                },
            },
            {
                "timestamp": iso(at + 4500),
                "type": "response_item",
                "payload": {
                    "type": "function_call_output",
                    "call_id": f"call_{n}",
                    "output": "TOOL-OUTPUT-NOT-INDEXED",
                },
            },
            {
                "timestamp": iso(at + 5000),
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": answer}],
                },
            },
            codex_token_count(at + 5500, dict(total), last, limits),
        ]
        at += 60_000
    return write_jsonl(home / "sessions" / day / f"rollout-{stamp}-{session}.jsonl", lines)


def fake_jwt(claims: dict[str, Any]) -> str:
    def part(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part(claims)}.c2ln"


def codex_auth(home: Path, email: str, plan: str = "plus") -> Path:
    """auth.json as `codex login` leaves it; every token here is made up."""
    home.mkdir(parents=True, exist_ok=True)
    path = home / "auth.json"
    claims = {
        "email": email,
        "https://api.openai.com/auth": {
            "chatgpt_plan_type": plan,
            "chatgpt_account_id": f"acct-{email}",
        },
    }
    path.write_text(
        json.dumps(
            {
                "OPENAI_API_KEY": None,
                "tokens": {
                    "id_token": fake_jwt(claims),
                    "access_token": "FAKE-ACCESS-TOKEN",
                    "refresh_token": "FAKE-REFRESH-TOKEN",
                    "account_id": f"acct-{email}",
                },
                "last_refresh": "2026-12-01T00:00:00Z",
            }
        )
    )
    return path


def claude_login(
    config_dir: Path, email: str, org: str = "Synthetic Org", state_file: Path | None = None
) -> Path:
    """What `claude auth login` leaves in the folder's .claude.json (no token: Claude keeps that
    in the keychain or .credentials.json)."""
    path = state_file or config_dir / ".claude.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(path.read_text()) if path.exists() else {}
    data["oauthAccount"] = {
        "emailAddress": email,
        "organizationUuid": f"org-{org}",
        "organizationName": org,
        "accountUuid": f"uuid-{email}",
    }
    path.write_text(json.dumps(data, indent=2) + "\n")
    return path
