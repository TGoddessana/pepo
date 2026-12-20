"""Tool policies for bot runs that must not act (contracts v2.3, models.ToolPolicy).

- "none" (Tidy up): no built-in tools at all (SDK `tools=[]`), and can_use_tool denies anything
  that still asks. orca: "You have no tools in this run" (tmp/orca/src/main/bots/
  bot-memory-tidy-up-ops-prompt.ts:44-46).
- "read_only" (Look around): Read, Grep, Glob and a read-only shell. orca's rule: read-only `gh`,
  `git` and `orca` reads, chained with `;`, `&&`, `||`, optional trailing `2>&1`; pipes, `$(...)` and
  other redirects refused; anything else refused, never asked (tmp/orca/src/main/bots/
  bot-look-around-prompt.ts:62-64, bot-look-around-shell-syntax.ts). pepo reads are `pepo bot
  item list|show`, `pepo bot list|get|chats`, `pepo automations list|show|runs`,
  `pepo connectors list|threads`, `pepo worktree list`, `pepo orchestration worker-list|inbox`,
  plus `pepo bot suggest ...` (the run's only write).

Decisions are made without a card: refused means deny with a message the model reads.

can_use_tool alone is not enough: Claude Code never calls it for a tool that an allow rule in the
user's own settings already allows (found in the hands-on check 2026-12-12: an allow rule
`Bash(touch:*)` ran `touch` in a read-only chat with no callback). So policy chats also get a
PreToolUse hook, which runs before allow rules, and denies there.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Awaitable, Callable
from typing import Any

POLICIES = ("default", "read_only", "none")
READ_TOOLS = ("Read", "Grep", "Glob")
READ_ONLY_TOOLS = [*READ_TOOLS, "Bash"]

DENY_NONE = "This run has no tools. Answer from what is in the prompt."
DENY_READ_ONLY = (
    "This run only reads. That command is refused; do not retry it. If it is worth doing, "
    "suggest it with `pepo bot suggest`."
)

_GH_READ = {
    "pr": {"view", "list", "checks", "diff", "status"},
    "issue": {"view", "list", "status"},
    "run": {"view", "list"},
    "repo": {"view"},
    "search": {"issues", "prs", "repos", "code", "commits"},
}
_GIT_READ = {"log", "show", "diff", "status", "rev-parse", "ls-files", "branch", "blame"}
_PEPO_READ: dict[tuple[str, ...], set[str] | None] = {
    ("bot", "item"): {"list", "show"},
    ("bot",): {"list", "get", "chats", "suggest"},
    ("automations",): {"list", "show", "runs", "trigger-options"},
    ("connectors",): {"list", "threads"},
    ("worktree",): {"list"},
    ("orchestration",): {"worker-list", "inbox", "task-list"},
}
_SIMPLE_READ = {"ls", "cat", "head", "tail", "wc", "pwd", "date", "find", "grep", "rg"}
_FIND_WRITES = {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fls"}

_SPLIT = re.compile(r"\s*(?:;|&&|\|\|)\s*")

# orca: tmp/orca/src/shared/agent-session/requests/tool-call-side-effects.ts:107-133 (gitReads),
# :54 (rg), :63 (date). Options that make a read write a file, run a program or reach out.
_GIT_REFUSED = (
    "--output",
    "--exec",
    "--ext-diff",
    "--textconv",
    "--open-files-in-pager",
    "--upload-pack",
    "--receive-pack",
)
_GIT_LISTING = re.compile(r"^(-a|-r|-v|-vv|--all|--remotes|--list|--verbose)$")


def _names(word: str, options: tuple[str, ...]) -> bool:
    return any(word == o or word.startswith(o + "=") for o in options)


def _git_reads(args: list[str]) -> bool:
    if any(
        w.startswith("-c") or re.match(r"^-[^-]*[oO]", w) or _names(w, _GIT_REFUSED) for w in args
    ):
        return False
    if not args or args[0] not in _GIT_READ:
        return False
    if args[0] == "branch":  # `git branch <name>` makes one, `-D` deletes: listing flags only
        return all(_GIT_LISTING.match(w) for w in args[1:])
    return True


def _words_ok(words: list[str]) -> bool:
    if not words:
        return False
    if words[-1] == "2>&1":
        words = words[:-1]
    if not words:
        return False
    head = words[0]
    if head == "gh":
        if len(words) < 3:
            return False
        return words[2] in _GH_READ.get(words[1], set())
    if head == "git":
        return _git_reads(words[1:])
    if head == "rg" and any(re.match(r"^--(pre|hostname-bin)", w) for w in words[1:]):
        return False
    if head == "date":  # only formats and plain flags: `-s`, `--set` or a bare time sets the clock
        return all(w.startswith("+") or re.match(r"^-[uR]$", w) for w in words[1:])
    if head == "pepo":
        for prefix, verbs in _PEPO_READ.items():
            n = len(prefix)
            if tuple(words[1 : 1 + n]) == prefix and len(words) > n + 1:
                return verbs is None or words[1 + n] in verbs
        return False
    if head == "find":
        return not any(w in _FIND_WRITES for w in words)
    return head in _SIMPLE_READ


def read_only_command(command: Any) -> bool:
    """True for one or more read-only commands chained with ; && || (orca's look-around shell)."""
    if not isinstance(command, str) or not command.strip():
        return False
    # Anything that could run or write something hidden, outside or inside quotes: refuse.
    if any(tok in command for tok in ("`", "$(", "\n", "|&", ">>", "<(", ">(")):
        return False
    stripped = command.replace("2>&1", "")
    if re.search(r"(?<![|&])[|](?![|])", stripped) or re.search(r"[<>]", stripped):
        return False
    if re.search(r"(?<!&)&(?!&)", stripped):
        return False
    for part in _SPLIT.split(command.strip()):
        try:
            words = shlex.split(part)
        except ValueError:
            return False
        if not _words_ok(words):
            return False
    return True


def sdk_tools(policy: str) -> list[str] | None:
    """The SDK `tools` option: None keeps the default set."""
    if policy == "none":
        return []
    if policy == "read_only":
        return list(READ_ONLY_TOOLS)
    return None


def decide(policy: str, tool_name: str, inp: dict[str, Any]) -> tuple[bool, str] | None:
    """(allowed, deny message) for a policy chat; None for "default" (ask as usual)."""
    if policy == "none":
        return False, DENY_NONE
    if policy == "read_only":
        if tool_name in READ_TOOLS:
            return True, ""
        if tool_name == "Bash" and read_only_command(inp.get("command")):
            return True, ""
        return False, DENY_READ_ONLY
    return None


PreToolUse = Callable[[dict[str, Any], str | None, Any], Awaitable[dict[str, Any]]]


def pre_tool_use_hook(policy: str) -> PreToolUse | None:
    """A PreToolUse hook that denies what the policy refuses, ahead of the user's allow rules.

    An allowed call gets no opinion ({}), so the user's deny rules and can_use_tool still apply.
    None for "default"."""
    if policy not in ("read_only", "none"):
        return None

    async def hook(
        input_data: dict[str, Any], tool_use_id: str | None, context: Any
    ) -> dict[str, Any]:
        tool_input = input_data.get("tool_input")
        verdict = decide(
            policy,
            str(input_data.get("tool_name") or ""),
            tool_input if isinstance(tool_input, dict) else {},
        )
        if verdict is None or verdict[0]:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": verdict[1],
            }
        }

    return hook
