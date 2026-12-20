"""Secrets never leave the P4 code in an error, a result message or a log line.

Every workspace.* failure passes through mask() (workspace/rpc.py), and so does tool output that
pepo shows as a message (git, gh, a generator's stderr, CI logs). Diff text is not masked: it is
the user's own file content and they have to read it as it is.

orca: tmp/orca/src/shared/git/remotes/git-remote-error.ts:4-6,27-49 (credentials in URLs),
tmp/orca/src/shared/source-control/ai/generation/commit-message-agent-output.ts
sanitizeAgentFailureDetail (key-looking values in agent output).
"""

from __future__ import annotations

import re
from typing import Any

from pepo.contracts.connectors import redact

_KEY_WORDS = (
    r"token|secret|password|passwd|pwd|api[_-]?key|access[_-]?key|private[_-]?key|"
    r"client[_-]?secret|credential|auth"
)
_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S
        ),
        "***",
    ),
    # user:password@ on any scheme
    (re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^\s/@:?#]+:[^\s/?#@]+@"), r"\1***@"),
    # a lone token@ on http(s) only: ssh's git@host user is part of the address
    (re.compile(r"(https?://)[^\s/@:?#]+@", re.I), r"\1***@"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{10,}"), "***"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"), "***"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "***"),
    (re.compile(r"\bASIA[0-9A-Z]{16}\b"), "***"),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}"), "***"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), "***"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "***"),
    (re.compile(r"(?i)\b((?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{12,}"), r"\1***"),
    (re.compile(rf"(?i)(--(?:{_KEY_WORDS})(?:=|\s+))(\"[^\"]*\"|'[^']*'|\S+)"), r"\1***"),
    (
        re.compile(
            # the key word ends the name or a separator follows it: "tokens: 3" and
            # "author: x" are not secrets, "API_KEY_ID=..." and "token=..." are
            rf"(?i)\b([A-Za-z0-9_.-]*(?:{_KEY_WORDS})(?:[_.-][A-Za-z0-9_.-]*)?\s*[=:]\s*)"
            r"(\"[^\"]*\"|'[^']*'|[^\s,;&\"']+)"
        ),
        r"\1***",
    ),
]


def mask(text: Any) -> str:
    """The text with anything shaped like a credential replaced by ***."""
    out = redact(str(text or ""))
    for pattern, repl in _PATTERNS:
        out = pattern.sub(repl, out)
    return out


def mask_data(value: Any) -> Any:
    """mask() through an error's data payload (git stderr travels there)."""
    if isinstance(value, str):
        return mask(value)
    if isinstance(value, dict):
        return {k: mask_data(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [mask_data(v) for v in value]
    return value
