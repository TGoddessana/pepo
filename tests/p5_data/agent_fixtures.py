"""Synthetic sessions of every agent Agent Session History reads, each written in that agent's
own on-disk format (files, folders and record shapes as orca's scanners read them at 19f0a42).

Nothing here comes from a real machine: the ids, folders and sentences are invented. Every
writer puts one session below `home` (the test's PEPO_AGENT_HOME) and returns what a reader
should find: {"agent", "session_id", "cwd", "title", "user", "assistant"}.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .fixtures import iso

T0 = 1_796_000_000_000  # 2026-11-29, ms
CWD = "/Users/me/acme/web"


def _w(path: Path, value: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def _jl(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def _expect(agent: str, sid: str, title: str, user: str, assistant: str, cwd: str | None = CWD):
    return {
        "agent": agent,
        "session_id": sid,
        "cwd": cwd,
        "title": title,
        "user": user,
        "assistant": assistant,
    }


def codebuddy(home: Path) -> dict[str, Any]:
    sid = "c0de0001-0000-4000-8000-000000000001"
    _jl(
        home / ".codebuddy" / "projects" / "-Users-me-acme-web" / f"{sid}.jsonl",
        [
            {
                "type": "message",
                "role": "user",
                "sessionId": sid,
                "cwd": CWD,
                "gitBranch": "main",
                "timestamp": iso(T0),
                "content": [
                    {"type": "input_text", "text": "<system-reminder>ctx</system-reminder>"}
                ],
                "providerData": {"skipRun": True},
            },
            {
                "type": "message",
                "role": "user",
                "sessionId": sid,
                "cwd": CWD,
                "timestamp": iso(T0 + 1000),
                "content": [{"type": "input_text", "text": "rename the buddy helper"}],
            },
            {
                "type": "message",
                "role": "assistant",
                "sessionId": sid,
                "timestamp": iso(T0 + 2000),
                "content": [{"type": "output_text", "text": "Renamed buddyHelper in two files."}],
                "providerData": {"model": "buddy-large"},
            },
            {"type": "ai-title", "aiTitle": "Rename buddy helper", "sessionId": sid},
        ],
    )
    # a nested subagent transcript is not a session of its own
    _jl(
        home
        / ".codebuddy"
        / "projects"
        / "-Users-me-acme-web"
        / sid
        / "subagents"
        / "agent-x.jsonl",
        [{"type": "message", "role": "user", "content": "child"}],
    )
    return _expect(
        "codebuddy",
        sid,
        "Rename buddy helper",
        "rename the buddy helper",
        "Renamed buddyHelper in two files.",
    )


def qoder(home: Path) -> dict[str, Any]:
    sid = "90de0001-0000-4000-8000-000000000002"
    _jl(
        home / ".qoder" / "projects" / "-Users-me-acme-web" / f"{sid}.jsonl",
        [
            {"type": "workspace-directories", "directories": [CWD]},
            {"type": "runtime-config", "model": "qoder-pro", "timestamp": iso(T0)},
            {
                "type": "user",
                "sessionId": sid,
                "timestamp": iso(T0 + 1000),
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "list the flaky qoder tests"}],
                },
            },
            {
                "type": "assistant",
                "sessionId": sid,
                "timestamp": iso(T0 + 2000),
                "message": {
                    "role": "assistant",
                    "model": "qoder-pro",
                    "content": [
                        {"type": "text", "text": "Three tests are flaky."},
                        {
                            "type": "tool_use",
                            "id": "t1",
                            "name": "Bash",
                            "input": {"command": "pytest"},
                        },
                    ],
                },
            },
        ],
    )
    return _expect(
        "qoder",
        sid,
        "list the flaky qoder tests",
        "list the flaky qoder tests",
        "Three tests are flaky.",
    )


def gemini(home: Path) -> dict[str, Any]:
    sid = "9e410001-0000-4000-8000-000000000003"
    _jl(
        home
        / ".gemini"
        / "tmp"
        / "acme-web"
        / "chats"
        / f"session-2026-11-29T10-00-{sid[:8]}.jsonl",
        [
            {"sessionId": sid, "startTime": iso(T0), "lastUpdated": iso(T0)},
            {
                "id": "m0",
                "type": "user",
                "timestamp": iso(T0),
                "content": [
                    {
                        "text": f"<session_context>\n**Workspace Directories:**\n  - {CWD}\n</session_context>"
                    }
                ],
            },
            {
                "id": "m1",
                "type": "user",
                "timestamp": iso(T0 + 1000),
                "content": [{"text": "explain the gemini cache"}],
            },
            {
                "id": "m2",
                "type": "gemini",
                "timestamp": iso(T0 + 2000),
                "model": "gemini-3-pro",
                "content": "",
                "tokens": {"input": 10, "output": 1},
            },
            # the same message rewritten as its tool calls went on: tokens replace, text is added once
            {
                "id": "m2",
                "type": "gemini",
                "timestamp": iso(T0 + 3000),
                "model": "gemini-3-pro",
                "content": "The cache is keyed by file hash.",
                "tokens": {"input": 10, "output": 9},
            },
            {"$set": {"lastUpdated": iso(T0 + 4000)}},
        ],
    )
    # a project's logs are not sessions
    _w(home / ".gemini" / "tmp" / "acme-web" / "logs.json", [])
    out = _expect(
        "gemini",
        sid,
        "explain the gemini cache",
        "explain the gemini cache",
        "The cache is keyed by file hash.",
    )
    out["total_tokens"] = 19
    return out


def gemini_legacy(home: Path) -> dict[str, Any]:
    sid = "9e410002-0000-4000-8000-000000000004"
    _w(
        home / ".gemini" / "tmp" / "old-project" / "chats" / f"session-{sid}.json",
        {
            "sessionId": sid,
            "startTime": iso(T0),
            "lastUpdated": iso(T0 + 5000),
            "messages": [
                {
                    "type": "user",
                    "timestamp": iso(T0),
                    "content": "summarize the legacy gemini file",
                },
                {
                    "type": "gemini",
                    "timestamp": iso(T0 + 1000),
                    "content": "It is one JSON document.",
                    "model": "gemini-2.5-pro",
                },
            ],
        },
    )
    return _expect(
        "gemini",
        sid,
        "summarize the legacy gemini file",
        "summarize the legacy gemini file",
        "It is one JSON document.",
        cwd=None,
    )


def copilot(home: Path) -> dict[str, Any]:
    sid = "c0b10001-0000-4000-8000-000000000005"
    _jl(
        home / ".copilot" / "session-state" / sid / "events.jsonl",
        [
            {
                "type": "session.start",
                "timestamp": iso(T0),
                "data": {
                    "sessionId": sid,
                    "startTime": iso(T0),
                    "context": {"cwd": CWD, "branch": "feat/x"},
                },
            },
            {"type": "session.model_change", "timestamp": iso(T0), "data": {"newModel": "gpt-5.2"}},
            {
                "type": "user.message",
                "timestamp": iso(T0 + 500),
                "data": {"content": "", "source": "memory"},
            },
            {
                "type": "user.message",
                "timestamp": iso(T0 + 1000),
                "data": {"content": "add a copilot retry"},
            },
            {
                "type": "assistant.message",
                "timestamp": iso(T0 + 2000),
                "data": {"content": "Added a retry with backoff."},
            },
            {
                "type": "session.shutdown",
                "timestamp": iso(T0 + 3000),
                "data": {
                    "currentModel": "gpt-5.2",
                    "accountingSnapshot": {},
                    "modelMetrics": {
                        "gpt-5.2": {"usage": {"inputTokens": 100, "outputTokens": 20}}
                    },
                },
            },
            {
                "type": "session.shutdown",
                "timestamp": iso(T0 + 4000),
                "data": {
                    "accountingSnapshot": {},
                    "modelMetrics": {
                        "gpt-5.2": {"usage": {"inputTokens": 150, "outputTokens": 30}}
                    },
                },
            },
        ],
    )
    out = _expect(
        "copilot", sid, "add a copilot retry", "add a copilot retry", "Added a retry with backoff."
    )
    out["total_tokens"] = 180  # the second shutdown repeats the first one's usage
    out["branch"] = "feat/x"
    return out


def cursor(home: Path) -> dict[str, Any]:
    sid = "c4250001-0000-4000-8000-000000000006"
    _jl(
        home
        / ".cursor"
        / "projects"
        / "Users-me-acme-web"
        / "agent-transcripts"
        / sid
        / f"{sid}.jsonl",
        [
            {
                "role": "user",
                "message": {
                    "content": [
                        {
                            "type": "text",
                            "text": "<timestamp>Sunday</timestamp>\n<user_query>\nwire the cursor shortcut\n</user_query>",
                        }
                    ]
                },
            },
            {
                "role": "assistant",
                "message": {"content": [{"type": "text", "text": "Bound it to Ctrl+K."}]},
            },
        ],
    )
    _w(
        home / ".cursor" / "chats" / "0a1b2c3d" / sid / "meta.json",
        {"title": "Cursor shortcut", "cwd": CWD, "createdAtMs": T0, "updatedAtMs": T0 + 9000},
    )
    return _expect(
        "cursor", sid, "wire the cursor shortcut", "wire the cursor shortcut", "Bound it to Ctrl+K."
    )


def grok_legacy(home: Path) -> dict[str, Any]:
    sid = "920c0001-0000-4000-8000-000000000007"
    folder = home / ".grok" / "sessions" / "%2FUsers%2Fme%2Facme%2Fweb" / sid
    _w(
        folder / "summary.json",
        {
            "info": {"id": sid, "cwd": CWD},
            "generated_title": "Grok tidy imports",
            "current_model_id": "grok-code-fast-1",
            "head_branch": "main",
            "num_chat_messages": 2,
            "created_at": iso(T0),
            "updated_at": iso(T0 + 2000),
        },
    )
    _jl(
        folder / "chat_history.jsonl",
        [
            {"type": "user", "content": "<user_info>os: test</user_info>", "timestamp": iso(T0)},
            {
                "type": "user",
                "content": "<user_query>tidy the grok imports</user_query>",
                "timestamp": iso(T0 + 1000),
            },
            {
                "type": "user",
                "content": "wake",
                "synthetic_reason": "reminder",
                "timestamp": iso(T0 + 1500),
            },
            {
                "type": "assistant",
                "content": "Sorted and removed two imports.",
                "timestamp": iso(T0 + 2000),
            },
        ],
    )
    return _expect(
        "grok", sid, "Grok tidy imports", "tidy the grok imports", "Sorted and removed two imports."
    )


def grok_host(home: Path) -> dict[str, Any]:
    sid = "920c0002-0000-4000-8000-000000000008"
    host = home / ".grok" / "agent-host"
    _jl(
        host / "projects" / "acme-web" / "agent-transcripts" / sid / f"{sid}.jsonl",
        [
            {"role": "user", "content": "<user_info>bootstrap</user_info>"},
            {
                "role": "user",
                "content": "<user_query>profile the grok host</user_query>",
                "timestamp": iso(T0 + 1000),
            },
            {
                "role": "assistant",
                "message": {"content": "The host spends its time in IO."},
                "timestamp": iso(T0 + 2000),
            },
        ],
    )
    _w(
        host / "sessions" / sid / "meta.json",
        {
            "sessionId": sid,
            "workspacePaths": [CWD],
            "title": "Grok host profile",
            "createdAtMs": T0,
            "updatedAtMs": T0 + 5000,
        },
    )
    return _expect(
        "grok", sid, "Grok host profile", "profile the grok host", "The host spends its time in IO."
    )


def devin(home: Path) -> dict[str, Any]:
    sid = "de710001-0000-4000-8000-000000000009"
    cli = home / ".local" / "share" / "devin" / "cli"
    _w(
        cli / "transcripts" / f"{sid}.json",
        {
            "session_id": sid,
            "agent": {"model_name": "devin-2"},
            "steps": [
                {
                    "source": "system",
                    "message": "boot",
                    "metadata": {"metrics": {"input_tokens": 5, "output_tokens": 1}},
                },
                {
                    "source": "user",
                    "timestamp": iso(T0 + 1000),
                    "message": "plan the devin migration",
                },
                {
                    "source": "agent",
                    "timestamp": iso(T0 + 2000),
                    "message": {"content": "Three steps, starting with the schema."},
                    "metrics": {"input_tokens": 40, "output_tokens": 12},
                },
            ],
        },
    )
    db = sqlite3.connect(cli / "sessions.db")
    db.execute(
        "CREATE TABLE sessions(id TEXT PRIMARY KEY, working_directory TEXT, title TEXT, model TEXT,"
        " created_at INTEGER, last_activity_at INTEGER, hidden INTEGER DEFAULT 0, main_chain_id INTEGER)"
    )
    db.execute(
        "CREATE TABLE message_nodes(session_id TEXT, node_id INTEGER, parent_node_id INTEGER,"
        " created_at INTEGER, chat_message TEXT)"
    )
    db.execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,0,NULL)",
        (sid, CWD, None, None, T0 // 1000, T0 // 1000 + 2),
    )
    # a session only the database has, and one Devin hides
    only = "de710002-0000-4000-8000-00000000000a"
    db.execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,0,2)",
        (only, CWD, "Devin db only", "devin-2", T0 // 1000, T0 // 1000 + 9),
    )
    db.execute(
        "INSERT INTO message_nodes VALUES (?,1,NULL,?,?)",
        (
            only,
            T0 // 1000 + 1,
            json.dumps(
                {
                    "role": "user",
                    "content": "check the devin database row",
                    "metadata": {"is_user_input": True},
                }
            ),
        ),
    )
    db.execute(
        "INSERT INTO message_nodes VALUES (?,2,1,?,?)",
        (
            only,
            T0 // 1000 + 2,
            json.dumps({"role": "assistant", "content": "The row is read from its main chain."}),
        ),
    )
    hidden = "de710003-0000-4000-8000-00000000000b"
    db.execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,1,NULL)", (hidden, CWD, "hidden", None, 1, 2)
    )
    _w(cli / "transcripts" / f"{hidden}.json", {"session_id": hidden, "steps": []})
    db.commit()
    db.close()
    out = _expect(
        "devin",
        sid,
        "plan the devin migration",
        "plan the devin migration",
        "Three steps, starting with the schema.",
    )
    out["total_tokens"] = 58
    out["also"] = {
        "session_id": only,
        "title": "Devin db only",
        "user": "check the devin database row",
        "assistant": "The row is read from its main chain.",
    }
    out["absent"] = hidden
    return out


def jcode(home: Path) -> dict[str, Any]:
    sid = "session_jc0de001"
    _w(
        home / ".jcode" / "sessions" / f"{sid}.json",
        {
            "id": sid,
            "model": "jcode-max",
            "working_dir": CWD,
            "created_at": iso(T0),
            "updated_at": iso(T0 + 3000),
            "messages": [
                {"role": "user", "display_role": "system", "content": "internal"},
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "trim the jcode log"}],
                    "timestamp": iso(T0 + 1000),
                },
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Trimmed to the last 200 lines."}],
                    "timestamp": iso(T0 + 2000),
                    "token_usage": {"input_tokens": 7, "output_tokens": 3},
                },
            ],
        },
    )
    _w(home / ".jcode" / "sessions" / "journal_x.json", {"id": "journal"})
    return _expect(
        "jcode", sid, "trim the jcode log", "trim the jcode log", "Trimmed to the last 200 lines."
    )


def kiro_v2(home: Path) -> dict[str, Any]:
    sid = "c1200001-0000-4000-8000-00000000000c"
    base = home / ".kiro" / "sessions" / "cli"
    _w(
        base / f"{sid}.json",
        {
            "cwd": CWD,
            "title": "Kiro lint fix",
            "created_at": iso(T0),
            "updated_at": iso(T0 + 2000),
            "session_state": {"rts_model_state": {"model_info": {"model_id": "kiro-sonnet"}}},
        },
    )
    _jl(
        base / f"{sid}.jsonl",
        [
            {
                "kind": "Prompt",
                "data": {
                    "meta": {"timestamp": T0 // 1000 + 1},
                    "content": [{"kind": "text", "data": "fix the kiro lint errors"}],
                },
            },
            {
                "kind": "AssistantMessage",
                "data": {
                    "content": [
                        {"kind": "text", "data": "Fixed four lint errors."},
                        {
                            "kind": "toolUse",
                            "data": {"name": "fs_write", "input": {"path": "a.py"}},
                        },
                    ]
                },
            },
            {
                "kind": "ToolResults",
                "data": {
                    "content": [
                        {
                            "kind": "toolResult",
                            "data": {"content": [{"kind": "text", "data": "ok"}]},
                        }
                    ]
                },
            },
        ],
    )
    child = "c1200009-0000-4000-8000-00000000000d"
    _w(base / f"{child}.json", {"cwd": CWD, "parent_session_id": sid})
    out = _expect(
        "kiro", sid, "Kiro lint fix", "fix the kiro lint errors", "Fixed four lint errors."
    )
    out["absent"] = child
    return out


def kiro_v3(home: Path) -> dict[str, Any]:
    sid = "sess_c1200002-0000-4000-8000-00000000000e"
    base = home / ".kiro" / "sessions" / "a1b2c3" / sid
    _w(
        base / "session.json",
        {
            "workspacePaths": [CWD],
            "modelId": "kiro-auto",
            "createdAt": iso(T0),
            "lastModifiedAt": iso(T0 + 2000),
        },
    )
    _jl(
        base / "messages.jsonl",
        [
            {
                "timestamp": iso(T0 + 1000),
                "payload": {"type": "user", "content": "describe the kiro v3 store"},
            },
            {
                "timestamp": iso(T0 + 1500),
                "payload": {
                    "type": "assistant",
                    "operationType": "Reasoning",
                    "content": "thinking",
                },
            },
            {
                "timestamp": iso(T0 + 2000),
                "payload": {
                    "type": "assistant",
                    "operationType": "Say",
                    "content": "One folder per session.",
                },
            },
        ],
    )
    return _expect(
        "kiro",
        sid,
        "describe the kiro v3 store",
        "describe the kiro v3 store",
        "One folder per session.",
    )


def rovo(home: Path) -> dict[str, Any]:
    sid = "20f00001-0000-4000-8000-00000000000f"
    base = home / ".rovodev" / "sessions" / sid
    _w(
        base / "metadata.json",
        {
            "title": "Rovo board sync",
            "workspace_path": CWD,
            "created_at": iso(T0),
            "updated_at": iso(T0 + 2000),
        },
    )
    _w(
        base / "session_context.json",
        {
            "message_history": [
                {
                    "kind": "request",
                    "timestamp": iso(T0 + 1000),
                    "parts": [
                        {"part_kind": "system-prompt", "content": "you are rovo"},
                        {"part_kind": "user-prompt", "content": "sync the rovo board"},
                    ],
                },
                {
                    "kind": "response",
                    "timestamp": iso(T0 + 2000),
                    "parts": [
                        {"part_kind": "text", "content": "Synced twelve cards."},
                        {"part_kind": "tool-call", "content": "x"},
                    ],
                },
            ]
        },
    )
    return _expect("rovo", sid, "Rovo board sync", "sync the rovo board", "Synced twelve cards.")


def _graph(
    path: Path, sid: str, user: str, assistant: str, extra: list[dict[str, Any]] | None = None
) -> None:
    _jl(
        path,
        [
            {"type": "session", "id": sid, "cwd": CWD, "timestamp": iso(T0)},
            *(extra or []),
            {
                "type": "message",
                "timestamp": iso(T0 + 1000),
                "message": {"role": "user", "content": [{"type": "text", "text": user}]},
            },
            {
                "type": "message",
                "timestamp": iso(T0 + 2000),
                "message": {
                    "role": "assistant",
                    "model": "graph-model",
                    "content": [{"type": "text", "text": assistant}],
                    "usage": {"input": 11, "output": 4},
                },
            },
        ],
    )


def pi(home: Path) -> dict[str, Any]:
    sid = "91000001-0000-4000-8000-000000000010"
    _graph(
        home
        / ".pi"
        / "agent"
        / "sessions"
        / "--Users-me-acme-web--"
        / f"2026-11-29T10-00-00-000Z_{sid}.jsonl",
        sid,
        "sketch the pi parser",
        "Sketched in parser.py.",
        [
            {"type": "model_change", "modelId": "pi-fast"},
            {"type": "session_info", "name": "Pi parser sketch"},
        ],
    )
    return _expect("pi", sid, "Pi parser sketch", "sketch the pi parser", "Sketched in parser.py.")


def omp(home: Path) -> dict[str, Any]:
    sid = "0a900001-0000-4000-8000-000000000011"
    stem = f"2026-11-29T10-00-00-000Z_{sid}"
    folder = home / ".omp" / "agent" / "sessions" / "--Users-me-acme-web--"
    _graph(
        folder / f"{stem}.jsonl",
        sid,
        "tune the omp planner",
        "Raised the planner depth.",
        [
            {"type": "title", "v": 1, "title": "OMP planner", "source": "auto", "updatedAt": T0},
            {"type": "model_change", "model": "omp-large"},
        ],
    )
    # a task's own transcript lives in the artifact folder and is not a top-level session
    _graph(folder / stem / "task-a.jsonl", "task-a", "child", "child reply")
    return _expect("omp", sid, "OMP planner", "tune the omp planner", "Raised the planner depth.")


def prime_agent(home: Path) -> dict[str, Any]:
    sid = "92130001-0000-4000-8000-000000000012"
    _graph(
        home / ".prime" / "agent" / "sessions" / "web" / f"{sid}.jsonl",
        sid,
        "audit the prime agent hooks",
        "Two hooks were unused.",
    )
    return _expect(
        "prime-agent",
        sid,
        "audit the prime agent hooks",
        "audit the prime agent hooks",
        "Two hooks were unused.",
    )


def openclaw(home: Path) -> dict[str, Any]:
    sid = "0c1a0001-0000-4000-8000-000000000013"
    _graph(
        home / ".openclaw" / "agents" / "main" / "sessions" / f"{sid}.jsonl",
        sid,
        "greet the openclaw channel",
        "Posted a greeting.",
    )
    # an embedded tool's history under the agent folder is not a session
    _graph(
        home / ".openclaw" / "agents" / "main" / "tools" / "sessions" / "x.jsonl",
        "x",
        "tool",
        "tool",
    )
    return _expect(
        "openclaw",
        sid,
        "greet the openclaw channel",
        "greet the openclaw channel",
        "Posted a greeting.",
    )


def droid(home: Path) -> dict[str, Any]:
    sid = "d2010001-0000-4000-8000-000000000014"
    base = home / ".factory" / "sessions" / "-Users-me-acme-web"
    _jl(
        base / f"{sid}.jsonl",
        [
            {
                "type": "session_start",
                "id": sid,
                "title": "Droid cache fix",
                "cwd": CWD,
                "timestamp": iso(T0),
            },
            {
                "type": "message",
                "timestamp": iso(T0 + 1000),
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "fix the droid cache"}],
                },
            },
            {
                "type": "message",
                "timestamp": iso(T0 + 2000),
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "The cache key now holds the branch."}],
                },
            },
        ],
    )
    _w(
        base / f"{sid}.settings.json",
        {
            "model": "droid-core",
            "tokenUsage": {
                "inputTokens": 30,
                "outputTokens": 9,
                "cacheReadTokens": 1,
                "thinkingTokens": 4,
            },
        },
    )
    out = _expect(
        "droid",
        sid,
        "Droid cache fix",
        "fix the droid cache",
        "The cache key now holds the branch.",
    )
    out["total_tokens"] = 40
    out["model"] = "droid-core"
    return out


def cline(home: Path) -> dict[str, Any]:
    sid = "c11e0001-0000-4000-8000-000000000015"
    base = home / ".cline" / "data" / "sessions" / sid
    _w(
        base / f"{sid}.json",
        {
            "session_id": sid,
            "cwd": CWD,
            "model": "cline-default",
            "started_at": iso(T0),
            "prompt": "document the cline flag",
        },
    )
    _w(
        base / f"{sid}.messages.json",
        {
            "updated_at": iso(T0 + 2000),
            "messages": [
                {
                    "role": "user",
                    "ts": T0 + 1000,
                    "content": [{"type": "text", "text": "document the cline flag"}],
                },
                {
                    "role": "assistant",
                    "ts": T0 + 2000,
                    "content": [{"type": "text", "text": "Documented --plan in the README."}],
                },
            ],
        },
    )
    return _expect(
        "cline",
        sid,
        "document the cline flag",
        "document the cline flag",
        "Documented --plan in the README.",
    )


def kimi(home: Path) -> dict[str, Any]:
    sid = "session_c1a10001"
    root = home / ".kimi-code"
    base = root / "sessions" / "wd_ab12" / sid
    _w(
        base / "state.json",
        {
            "title": "Kimi tokenizer",
            "lastPrompt": "later prompt",
            "createdAt": T0,
            "updatedAt": T0 + 3000,
            "agents": {"main": {"type": "main", "parentAgentId": None}},
        },
    )
    _jl(
        base / "agents" / "main" / "wire.jsonl",
        [
            {"type": "config.update", "modelAlias": "kimi-k2"},
            {
                "type": "context.append_message",
                "message": {"role": "user", "origin": {"kind": "system"}, "content": "reminder"},
            },
            {
                "type": "context.append_message",
                "message": {
                    "role": "user",
                    "origin": {"kind": "user"},
                    "content": [{"type": "text", "text": "speed up the kimi tokenizer"}],
                },
            },
            {
                "type": "context.append_loop_event",
                "event": {"type": "content.part", "part": {"type": "text", "text": "Cached the "}},
            },
            {
                "type": "context.append_loop_event",
                "event": {"type": "content.part", "part": {"type": "text", "text": "vocabulary."}},
            },
            {"type": "context.append_loop_event", "event": {"type": "step.end"}},
            {"type": "usage.record", "model": "kimi-k2", "usage": {"inputOther": 20, "output": 5}},
            {
                "type": "usage.record",
                "usageScope": "session",
                "usage": {"inputOther": 999, "output": 999},
            },
        ],
    )
    _jl(
        root / "session_index.jsonl",
        [{"sessionId": sid, "workDir": "/Users/me/old"}, {"sessionId": sid, "workDir": CWD}],
    )
    out = _expect(
        "kimi", sid, "Kimi tokenizer", "speed up the kimi tokenizer", "Cached the vocabulary."
    )
    out["total_tokens"] = 25
    return out


def muse(home: Path) -> dict[str, Any]:
    sid = "019ad000-0000-7000-8000-000000000016"
    us = T0 * 1000
    inner = [
        {
            "record_type": "event",
            "payload_type": "runtime.session.metadata",
            "recorded_at": us,
            "payload": {"record": {"workspace_root": CWD}},
        },
        {
            "record_type": "event",
            "payload_type": "run.model.configured",
            "recorded_at": us,
            "payload": {"record": {"model_id": "muse-1"}},
        },
    ]
    _jl(
        home
        / ".local"
        / "share"
        / "muse"
        / "sessions"
        / "2026"
        / "11"
        / "29"
        / sid
        / "session.jsonl",
        [
            {
                "record_type": "retained_frame",
                "children": [{"record_json": json.dumps(r)} for r in inner],
            },
            {
                "payload_type": "runtime.user_intent.accepted",
                "recorded_at": us + 1_000_000,
                "payload": {"refill_blocks": [{"text": "compose the muse release note"}]},
            },
            {
                "payload_type": "runtime.session",
                "recorded_at": us + 1_200_000,
                "payload": {
                    "event": {"kind": "started", "prompt": "compose the muse release note"}
                },
            },
            {
                "payload_type": "runtime.session",
                "recorded_at": us + 2_000_000,
                "payload": {
                    "event": {
                        "kind": "assistant_message_committed",
                        "text": "Drafted four bullet points.",
                    }
                },
            },
            {
                "payload_type": "runtime.session",
                "recorded_at": us + 2_100_000,
                "payload": {
                    "event": {
                        "kind": "model_completed",
                        "usage": {"input_tokens": 50, "output_tokens": 14},
                    }
                },
            },
        ],
    )
    out = _expect(
        "muse",
        sid,
        "compose the muse release note",
        "compose the muse release note",
        "Drafted four bullet points.",
    )
    out["total_tokens"] = 64
    out["message_count"] = 2
    return out


def dsh(home: Path) -> dict[str, Any]:
    sid = "d5a00001-0000-4000-8000-000000000017"
    base = home / ".dsh" / "sessions" / "Users-me-acme-web" / sid
    rows = [
        {"type": "session", "version": 3, "id": sid, "cwd": CWD, "createdAt": T0},
        {
            "type": "session/title",
            "time": T0 + 500,
            "data": {"title": "DSH index rebuild", "source": {"kind": "model"}},
        },
        {
            "type": "user/message",
            "time": T0 + 1000,
            "data": {
                "source": {"kind": "user"},
                "content": [{"type": "input_text", "text": "rebuild the dsh index"}],
            },
        },
        {
            "type": "user/message",
            "time": T0 + 1100,
            "data": {"source": {"kind": "hook"}, "content": "injected"},
        },
        {
            "type": "assistant/message",
            "time": T0 + 2000,
            "data": {
                "message": {
                    "source": {"provider": "deepseek", "model": "v4"},
                    "content": [{"type": "text", "text": "Index rebuilt in 3 seconds."}],
                },
                "usage": {"inputTokens": 12, "outputTokens": 6},
            },
        },
    ]
    _jl(base / "session.v3.jsonl", rows)
    _jl(
        base / "session.jsonl", [{"type": "session", "version": 0, "id": sid, "cwd": "/old"}]
    )  # an older generation
    sub = home / ".dsh" / "sessions" / "Users-me-acme-web" / "d5a00002-0000-4000-8000-000000000018"
    _jl(
        sub / "session.jsonl",
        [{"type": "session", "version": 3, "id": "sub", "origin": "subagent"}],
    )
    out = _expect(
        "dsh", sid, "DSH index rebuild", "rebuild the dsh index", "Index rebuilt in 3 seconds."
    )
    out["model"] = "deepseek/v4"
    out["absent"] = "sub"
    return out


def antigravity(home: Path) -> dict[str, Any]:
    sid = "a9100001-0000-4000-8000-000000000019"
    agy = home / ".gemini" / "antigravity-cli"
    _jl(
        agy / "brain" / sid / ".system_generated" / "logs" / "transcript_full.jsonl",
        [
            {
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": iso(T0 + 1000),
                "content": "<USER_REQUEST>\nmap the antigravity routes\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>",
            },
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": iso(T0 + 2000),
                "content": "There are nine routes.",
            },
            {"source": "MODEL", "type": "TOOL_CALL", "created_at": iso(T0 + 2500), "content": "ls"},
        ],
    )
    _jl(
        agy / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl",
        [{"source": "USER", "type": "REQUEST", "content": "short"}],
    )
    _jl(
        agy / "history.jsonl",
        [
            {
                "display": "map the antigravity routes",
                "workspace": CWD,
                "timestamp": T0 + 1000,
                "conversationId": sid,
            }
        ],
    )
    _w(
        agy / "cache" / "conversation_metadata.json",
        {"conversations": {sid: {"summary": {"Title": "Antigravity routes"}}}},
    )
    # a chunked conversation with no monolithic transcript
    chunked = "a9100002-0000-4000-8000-00000000001a"
    chunks = agy / "brain" / chunked / ".system_generated" / "logs" / "chunks" / "transcript"
    _jl(
        chunks / "chunk_2.jsonl",
        [
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": iso(T0 + 4000),
                "content": "Second chunk reply.",
            }
        ],
    )
    _jl(
        chunks / "chunk_10.jsonl",
        [
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": iso(T0 + 5000),
                "content": "Tenth chunk reply.",
            }
        ],
    )
    _jl(
        chunks / "chunk_1.jsonl",
        [
            {
                "source": "USER",
                "type": "REQUEST",
                "created_at": iso(T0 + 3000),
                "content": "read the antigravity chunks",
            }
        ],
    )
    _jl(
        agy / "history.jsonl",
        [
            {
                "display": "map the antigravity routes",
                "workspace": CWD,
                "timestamp": T0 + 1000,
                "conversationId": sid,
            },
            {
                "display": "read the antigravity chunks",
                "workspace": "/Users/me/acme/api",
                "timestamp": T0 + 3500,
            },
        ],
    )
    out = _expect(
        "antigravity",
        sid,
        "Antigravity routes",
        "map the antigravity routes",
        "There are nine routes.",
    )
    out["also"] = {
        "session_id": chunked,
        "title": "read the antigravity chunks",
        "user": "read the antigravity chunks",
        "assistant": "Tenth chunk reply.",
        "cwd": "/Users/me/acme/api",
    }
    return out


def hermes(home: Path) -> dict[str, Any]:
    root = home / ".hermes"
    root.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(root / "state.db")
    db.execute(
        "CREATE TABLE sessions(id TEXT PRIMARY KEY, parent_session_id TEXT, started_at REAL, source TEXT,"
        " session_key TEXT, model TEXT, model_config TEXT, cwd TEXT, title TEXT, ended_at REAL, end_reason TEXT,"
        " last_activity_at REAL, hidden INTEGER, archived INTEGER)"
    )
    db.execute(
        "CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, timestamp REAL,"
        " tool_calls TEXT, reasoning TEXT)"
    )
    s = T0 / 1000
    sid, cont = "20261129_100000_ab12cd", "20261129_101000_ef34ab"
    db.execute(
        "INSERT INTO sessions VALUES (?,NULL,?,?,?,?,?,?,?,?,?,?,0,0)",
        (
            sid,
            s,
            "cli",
            "k1",
            "hermes-4",
            None,
            CWD,
            "Hermes relay plan",
            s + 5,
            "compression",
            s + 5,
        ),
    )
    db.execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,0)",
        (cont, sid, s + 6, "cli", "k1", "hermes-4-turbo", None, None, None, None, None, s + 9),
    )
    db.execute(
        "INSERT INTO sessions VALUES (?,NULL,?,?,?,?,?,?,?,?,?,?,0,0)",
        ("toolrun", s, "tool", None, None, None, None, "tool session", None, None, s),
    )
    db.execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,0)",
        (
            "delegated",
            sid,
            s,
            "cli",
            None,
            None,
            json.dumps({"_delegate_from": sid}),
            None,
            "delegate",
            None,
            None,
            s,
        ),
    )
    rows = [
        (sid, "user", "draft the hermes relay plan", s + 1),
        (sid, "assistant", "The relay has three hops.", s + 2),
        (sid, "tool", "tool output", s + 3),
        (
            cont,
            "user",
            "\x00json:"
            + json.dumps(
                [
                    {"type": "text", "text": "continue with hop two"},
                    {"type": "image_url", "image_url": {"url": "data:x"}},
                ]
            ),
            s + 7,
        ),
        (cont, "assistant", "Hop two forwards to the gateway.", s + 8),
    ]
    db.executemany(
        "INSERT INTO messages(session_id, role, content, timestamp) VALUES (?,?,?,?)", rows
    )
    db.commit()
    db.close()
    out = _expect(
        "hermes",
        sid,
        "Hermes relay plan",
        "draft the hermes relay plan",
        "The relay has three hops.",
    )
    out["model"] = "hermes-4-turbo"
    out["message_count"] = 4
    out["later"] = "Hop two forwards to the gateway."
    out["absent"] = "toolrun"
    return out


def _opencode_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE IF NOT EXISTS session(id TEXT PRIMARY KEY, parent_id TEXT, title TEXT, directory TEXT,"
        " time_created INTEGER, time_updated INTEGER, time_archived INTEGER, model TEXT,"
        " tokens_input INTEGER DEFAULT 0, tokens_output INTEGER DEFAULT 0)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS message(id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS part(id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, time_created INTEGER, data TEXT)"
    )
    return db


def opencode(home: Path) -> dict[str, Any]:
    data = home / ".local" / "share" / "opencode"
    sid = "ses_0c0de0001"
    db = _opencode_db(data / "opencode.db")
    db.execute(
        "INSERT INTO session VALUES (?,NULL,?,?,?,?,NULL,?,?,?)",
        (
            sid,
            "OpenCode router",
            CWD,
            T0,
            T0 + 3000,
            json.dumps({"id": "oc-model", "providerID": "x"}),
            70,
            20,
        ),
    )
    db.execute(
        "INSERT INTO session VALUES (?,?,?,?,?,?,NULL,NULL,0,0)",
        ("ses_child", sid, "child", CWD, T0, T0),
    )
    db.execute(
        "INSERT INTO message VALUES (?,?,?,?)",
        ("msg_1", sid, T0 + 1000, json.dumps({"role": "user"})),
    )
    db.execute(
        "INSERT INTO message VALUES (?,?,?,?)",
        ("msg_2", sid, T0 + 2000, json.dumps({"role": "assistant", "modelID": "oc-model"})),
    )
    db.execute(
        "INSERT INTO part VALUES (?,?,?,?,?)",
        (
            "prt_1",
            "msg_1",
            sid,
            T0 + 1000,
            json.dumps({"type": "text", "text": "split the opencode router"}),
        ),
    )
    db.execute(
        "INSERT INTO part VALUES (?,?,?,?,?)",
        (
            "prt_2",
            "msg_2",
            sid,
            T0 + 2000,
            json.dumps(
                {
                    "type": "tool",
                    "tool": "read",
                    "state": {
                        "status": "completed",
                        "input": {"path": "r.ts"},
                        "output": "file body",
                    },
                }
            ),
        ),
    )
    db.execute(
        "INSERT INTO part VALUES (?,?,?,?,?)",
        (
            "prt_3",
            "msg_2",
            sid,
            T0 + 2100,
            json.dumps({"type": "text", "text": "Split into two modules."}),
        ),
    )
    db.commit()
    db.close()
    # a legacy JSON session, and a stale legacy file of the database's session (shown once)
    legacy = "ses_legacy0001"
    storage = data / "storage"
    _w(
        storage / "session" / "proj1" / f"{legacy}.json",
        {
            "id": legacy,
            "title": "OpenCode legacy",
            "directory": CWD,
            "time": {"created": T0, "updated": T0 + 2000},
        },
    )
    _w(
        storage / "message" / legacy / "msg_a.json",
        {"id": "msg_a", "role": "user", "time": {"created": T0 + 1000}},
    )
    _w(
        storage / "part" / "msg_a" / "prt_a.json",
        {"type": "text", "text": "read the opencode legacy store"},
    )
    _w(
        storage / "message" / legacy / "msg_b.json",
        {
            "id": "msg_b",
            "role": "assistant",
            "time": {"created": T0 + 2000},
            "modelID": "oc-old",
            "tokens": {"input": 5, "output": 2, "cache": {"read": 1, "write": 0}},
        },
    )
    _w(
        storage / "part" / "msg_b" / "prt_b.json",
        {"type": "text", "text": "It is a tree of JSON files."},
    )
    _w(storage / "session" / "proj1" / f"{sid}.json", {"id": sid, "title": "stale copy"})
    out = _expect(
        "opencode", sid, "OpenCode router", "split the opencode router", "Split into two modules."
    )
    out["total_tokens"] = 90
    out["also"] = {
        "session_id": legacy,
        "title": "OpenCode legacy",
        "user": "read the opencode legacy store",
        "assistant": "It is a tree of JSON files.",
    }
    out["absent"] = "ses_child"
    return out


def opencode2(home: Path) -> dict[str, Any]:
    data = home / ".local" / "share" / "opencode"
    sid = "ses_v2c0de0001"
    db = _opencode_db(data / "opencode.db")
    db.execute(
        "CREATE TABLE session_v2(id TEXT PRIMARY KEY, parent_id TEXT, title TEXT, directory TEXT, model TEXT,"
        " time_created INTEGER, time_updated INTEGER, time_archived INTEGER, tokens_input INTEGER, tokens_output INTEGER)"
    )
    db.execute(
        "CREATE TABLE session_message(id TEXT PRIMARY KEY, session_id TEXT, type TEXT, data TEXT, time_created INTEGER, seq INTEGER)"
    )
    db.execute(
        "INSERT INTO session_v2 VALUES (?,NULL,?,?,?,?,?,NULL,?,?)",
        (sid, "OpenCode 2 queue", CWD, "oc2-model", T0, T0 + 3000, 33, 11),
    )
    db.execute(
        "INSERT INTO session_message VALUES (?,?,?,?,?,?)",
        ("m1", sid, "user", json.dumps({"text": "drain the opencode2 queue"}), T0 + 1000, 1),
    )
    db.execute(
        "INSERT INTO session_message VALUES (?,?,?,?,?,?)",
        (
            "m2",
            sid,
            "assistant",
            json.dumps(
                {
                    "content": [
                        {
                            "type": "tool",
                            "name": "bash",
                            "state": {"input": {"cmd": "ls"}, "content": "a b"},
                        },
                        {"type": "text", "text": "The queue is empty now."},
                    ]
                }
            ),
            T0 + 2000,
            2,
        ),
    )
    db.commit()
    db.close()
    out = _expect(
        "opencode2", sid, "OpenCode 2 queue", "drain the opencode2 queue", "The queue is empty now."
    )
    out["total_tokens"] = 44
    return out


def zcode(home: Path) -> dict[str, Any]:
    sid = "ses_2c0de0001"
    db = _opencode_db(home / ".zcode" / "cli" / "db" / "db.sqlite")
    db.execute(
        "INSERT INTO session VALUES (?,NULL,?,?,?,?,NULL,?,?,?)",
        (sid, "ZCode schema check", CWD, T0, T0 + 3000, None, 8, 2),
    )
    db.execute(
        "INSERT INTO message VALUES (?,?,?,?)", ("m1", sid, T0 + 1000, json.dumps({"role": "user"}))
    )
    db.execute(
        "INSERT INTO message VALUES (?,?,?,?)",
        (
            "m0",
            sid,
            T0 + 900,
            json.dumps({"role": "user", "semantics": {"transcriptVisibility": "hidden"}}),
        ),
    )
    db.execute(
        "INSERT INTO message VALUES (?,?,?,?)",
        ("m2", sid, T0 + 2000, json.dumps({"role": "assistant"})),
    )
    db.execute(
        "INSERT INTO part VALUES (?,?,?,?,?)",
        ("p0", "m0", sid, T0 + 900, json.dumps({"type": "text", "text": "hidden zcode context"})),
    )
    db.execute(
        "INSERT INTO part VALUES (?,?,?,?,?)",
        (
            "p1",
            "m1",
            sid,
            T0 + 1000,
            json.dumps({"type": "text", "text": "check the zcode schema"}),
        ),
    )
    db.execute(
        "INSERT INTO part VALUES (?,?,?,?,?)",
        (
            "p2",
            "m2",
            sid,
            T0 + 2000,
            json.dumps({"type": "text", "text": "The schema matches the models."}),
        ),
    )
    db.commit()
    db.close()
    out = _expect(
        "zcode",
        sid,
        "ZCode schema check",
        "check the zcode schema",
        "The schema matches the models.",
    )
    out["never"] = "hidden zcode context"
    return out


WRITERS = [
    codebuddy,
    qoder,
    gemini,
    gemini_legacy,
    copilot,
    cursor,
    grok_legacy,
    grok_host,
    devin,
    jcode,
    kiro_v2,
    kiro_v3,
    rovo,
    pi,
    omp,
    prime_agent,
    openclaw,
    droid,
    cline,
    kimi,
    muse,
    dsh,
    antigravity,
    hermes,
    opencode,
    opencode2,
    zcode,
]
