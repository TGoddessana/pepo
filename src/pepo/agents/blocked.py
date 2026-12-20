"""Startup dialogs that block an agent before its first hook (trust prompt and friends).

Ported from orca's terminal wait rules, simplified to the words pepo needs:
- sentinel words:  tmp/orca/src/main/runtime/agent-state-rules/blocked-text-layer.ts:14-15
- tail window:     blocked-text-layer.ts:27-29 (only the last 12 non-blank lines count, answered
                   dialogs and quoted prompts stay higher up)
- trust wording:   blocked-text-layer.ts:59-74 ("do you trust" / "trust this" / "trusted
                   workspace" followed by workspace|folder|directory|repo)
"""

from __future__ import annotations

import re

LIVE_PROMPT_TAIL_LINES = 12

_TRUST = ("do you trust", "trust this", "trusted workspace")
_TRUST_OBJECT = ("workspace", "folder", "directory", "repo")
# a subset of orca's BUILT_IN_SENTINEL_RE: startup dialogs that wait for a key press
_OTHER = re.compile(
    r"hooks need review|press t to trust|bypass\s*permissions\s*mode|custom\s*api\s*key"
    r"|new\s*mcp\s*servers?\s*found|external\s*claude\.md|choose working directory to"
)


# Claude's screen before a user's first full-access start (docs/07 S2): its title and the answer
# that accepts it. Both, so neither the footer "bypass permissions on" nor a sentence about the mode
# counts. The title may sit above the live tail when the paragraphs wrap.
_BYPASS_TITLE = "warning: claude code running in bypass permissions mode"
_BYPASS_ACCEPT = "yes, i accept"
BYPASS_TITLE_LINES = 30


def _tail(lines: list[str], n: int = LIVE_PROMPT_TAIL_LINES) -> str:
    nonblank = [ln for ln in lines if ln.strip()]
    text = "\n".join(nonblank[-n:])
    return re.sub(r"[ \t]+", " ", text).lower()


def _is_bypass_warning(lines: list[str]) -> bool:
    if _BYPASS_ACCEPT not in _tail(lines):
        return False
    words = " ".join(_tail(lines, BYPASS_TITLE_LINES).split())  # it may wrap in a narrow terminal
    return _BYPASS_TITLE in words


def blocked_reason(lines: list[str]) -> str | None:
    """'agent-bypass-warning', 'agent-trust-workspace', 'agent-startup-dialog' or None, from the
    screen text."""
    if _is_bypass_warning(lines):
        return "agent-bypass-warning"
    text = _tail(lines)
    idx = max(text.rfind(w) for w in _TRUST)
    if idx != -1 and any(o in text[idx:] for o in _TRUST_OBJECT):
        return "agent-trust-workspace"
    if _OTHER.search(text):
        return "agent-startup-dialog"
    return None


# What the Needs you entry says. pepo types nothing into any of these: on the full-access warning
# Enter means "No, exit".
REASON_TEXT = {
    "agent-bypass-warning": (
        "waiting for you to read Claude's full-access warning: open it once, read it and accept it"
    ),
    "agent-trust-workspace": "waiting for you to trust this folder",
    "agent-startup-dialog": "waiting on a startup dialog",
}


def reason_of(shown: str | None) -> str | None:
    """The reason behind a blocked agent's short line (its row keeps only the text)."""
    return next((r for r, t in REASON_TEXT.items() if t == shown), None)
