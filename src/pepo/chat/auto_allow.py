"""Which tool calls a bot chat or a chat worker may run without asking: a Bash call that is one
plain `pepo ...` command that gives nobody more than the chat already has. Bots work through the pepo CLI (`pepo bot reply`, `pepo bot item ...`,
`pepo orchestration ...`), and a card for every such call buries the cards that matter.

orca has no such rule: its bots reach their own actions through MCP tools
(tmp/orca/src/main/bots/bot-tools-claude.ts) and its can_use_tool only auto-allows under Full
access (tmp/orca/src/main/claude/structured/permissions/claude-structured-inbound-control.ts:66-69).
This is pepo's (user decision). It never edits ~/.claude/settings.json; it answers can_use_tool.

Anything that could run a second program or touch a file is refused, and refused means "ask as
before", never "deny":
- command substitution (backticks, `$(`) outside single quotes (bash runs it, also inside double
  quotes), and newlines outside quotes (a newline ends a command). Inside single quotes they are
  text: bots put Markdown with `code` in `--comment '...'`, which asked every time in the
  hands-on check (2026-12-11);
- shell operators outside quotes (; & && | || < > >> ( ) and the like), found with shlex's
  punctuation tokens; a quoted operator alone is refused too, since shlex cannot tell it apart;
- the first word must be exactly `pepo`: no env prefix (FOO=1 pepo), no path, no subshell.

Not every pepo command (docs/07 section 1: terminal send, agent stop, orchestration reset and
approve ask). QUIET below is the list of commands that run quietly; a command that is not on it
shows a card, so a new or an unknown one asks until somebody has thought about it. Left out is what
- answers a prompt or a question that waits for a person (orchestration approve, chat respond, chat
  interrupt, terminal send, attach, bot item answer, bot access approve);
- starts, ends or speaks to a program or agent that may do more than this chat (rpc, agent launch
  and stop, chat start and send, terminal create and close, orchestration dispatch, bot chat send);
- runs a repository's or the caller's own script unasked (project add, worktree rm's archive hook,
  automations --precheck);
- changes settings, bots, who may ask them, connectors, skills or the daemon, or erases records.
Some commands are quiet only without certain options (_OPTION_RULES). The command's words are
matched exactly and where they stand, as argparse wants them: an option between them, an
abbreviation or anything else out of place asks.
"""

from __future__ import annotations

import os
import shlex
from collections.abc import Callable
from typing import Any

PEPO = "pepo"
_OPERATOR_CHARS = frozenset("();<>|&")


def _runs_something_hidden(command: str) -> bool:
    """True when the shell (bash or zsh) could run a substitution or a second command, or would
    read the quotes differently from this function and shlex:
    - a backtick or `$(` outside single quotes, a newline outside any quotes;
    - `$'` and `$"` outside quotes: in `$'..\\'..'` the `\\'` does not end the quote, so what follows it
      looks quoted here and runs there;
    - `${` and `$[`: their forms can evaluate text (`${(e)..}`, `${x@P}`);
    - a `#` that begins a word: the shell drops the rest of the line, quotes included, and goes on
      with the next line;
    - other control characters. Unbalanced quotes count as unsafe."""
    quote: str | None = None
    i = 0
    while i < len(command):
        ch = command[i]
        if ch < " " and ch not in "\t\n\r":
            return True
        if quote == "'":
            if ch == "'":
                quote = None
        elif ch == "\\" and i + 1 < len(command):
            if command[i + 1] in "\n\r" and quote is None:
                return True  # a line continuation: keep it simple and ask
            i += 2
            continue
        elif ch == "`" or command.startswith(("$(", "${", "$["), i):
            return True
        elif quote == '"':
            if ch == '"':
                quote = None
        elif (ch == "$" and command[i + 1 : i + 2] in ("'", '"')) or (
            ch == "#" and (i == 0 or command[i - 1].isspace())
        ):
            return True
        elif ch in "'\"":
            quote = ch
        elif ch in "\n\r":
            return True
        i += 1
    return quote is not None


def is_plain_pepo_command(command: Any) -> bool:
    if not isinstance(command, str) or _runs_something_hidden(command):
        return False
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""  # `#` is not a comment start inside a word; keep what follows visible
    try:
        words = list(lex)
    except ValueError:  # unbalanced quotes
        return False
    if not words or words[0] != PEPO:
        return False
    return not any(w and set(w) <= _OPERATOR_CHARS for w in words)


# ------------------------------------------------------------------ which pepo command it is

_HELP = ("-h", "--help")

# A group with a default action (`pepo bot suggestions`) is listed under its own path. tests/chat/test_v28_d_auto_allow.py holds the whole CLI against this.
QUIET: frozenset[tuple[str, ...]] = frozenset(
    tuple(line.split())
    for line in """
version
status
doctor
project list
worktree list
worktree ls
worktree create
agent list
agent catalog
agent show
agent hooks
agent hooks status
agent teams
terminal list
terminal snapshot
terminal resize
chat history
daemon status
daemon logs
skills list
skills get
skills show
orchestration run-create
orchestration run-current
orchestration run-list
orchestration run-show
orchestration task-create
orchestration task-list
orchestration task-update
orchestration worker-start
orchestration worker-list
orchestration worker-show
orchestration worker-read
orchestration worker-stop
orchestration worker-keep-open
orchestration worker-release
orchestration worker-abandon
orchestration deny
orchestration send
orchestration reply
orchestration ask
orchestration check
orchestration inbox
orchestration gate-create
orchestration gate-resolve
orchestration gate-list
orchestration dispatch-show
orchestration brief
orchestration request-show
automations list
automations ls
automations show
automations create
automations edit
automations remove
automations delete
automations run
automations cancel-run
automations runs
automations trigger-options
connectors list
connectors threads
connectors outbox
connectors test
bot list
bot ls
bot show
bot get
bot chats
bot reply
bot chat open
bot connectors
bot suggest
bot suggestions
bot suggestions list
bot access
bot access list
bot members
bot members list
bot look-around
bot look-around run
bot tidy-up
bot tidy-up run
bot templates
bot templates list
bot templates show
bot group list
bot group members
bot item add
bot item set
bot item comment
bot item done
bot item cancel
bot item link
bot item list
bot item show
""".strip().splitlines()
)
_GROUPS = frozenset(p[:n] for p in QUIET for n in range(1, len(p)))
_KNOWN = QUIET | _GROUPS


def _option(word: str) -> tuple[str, str | None]:
    name, eq, value = word.partition("=")
    return name, value if eq else None


def _names(word: str, option: str) -> bool:
    """Whether argparse may read `word` as `option`: it takes "--opt=value" and any beginning of a
    long option that is clear. An unclear one counts too; argparse refuses it anyway."""
    name, _ = _option(word)
    return len(name) > 2 and name.startswith("--") and option.startswith(name)


def _has(args: list[str], *options: str) -> bool:
    return any(_names(w, o) for w in args for o in options)


def _values(args: list[str], option: str) -> list[str | None]:
    """Every value given for `option`; None for one that is missing."""
    out: list[str | None] = []
    for i, w in enumerate(args):
        if _names(w, option):
            value = _option(w)[1]
            out.append(value if value is not None else args[i + 1] if i + 1 < len(args) else None)
    return out


def _skips_setup(args: list[str]) -> bool:
    setup = _values(args, "--setup")
    return _has(args, "--no-setup") or (bool(setup) and setup[-1] == "skip")


def _setup_ok(args: list[str], base: str) -> bool:
    """A new worktree runs the repository's own setup script, as the user's worktrees do. Not
    quietly from a branch this chat picks: that branch brings its own script."""
    return _skips_setup(args) or not (_has(args, base) or "run" in _values(args, "--setup"))


def _worker_start(args: list[str], starts_chats: Callable[[], bool]) -> bool:
    agents = _values(args, "--agent")
    if not agents:
        # a retry takes the first try's agent, else the CLI takes PEPO_DEFAULT_AGENT: both may be
        # one with no chat here, which starts in a terminal of its own
        if _has(args, "--retry-of"):
            return False
        agents = [os.environ.get("PEPO_DEFAULT_AGENT") or "claude"]
    # an open terminal agent may do more than this chat; an agent with no chat here starts in a
    # terminal under its own settings, and a terminal worker under worker_permission
    if _has(args, "--terminal", "--permission-mode"):
        return False
    if any(v not in CHAT_AGENTS for v in agents):
        return False
    if not _setup_ok(args, "--base-branch"):
        return False
    surface = _values(args, "--surface")
    return starts_chats() or (bool(surface) and all(v == "chat" for v in surface))


# a project automation starts an agent with its own permission; a precheck is any shell command
_AUTOMATION_ASKS = (
    "--precheck",
    "--project",
    "--workspace",
    "--workspace-mode",
    "--base-branch",
    "--agent",
    "--mode",
)


# The agents a bot's chat may start as a worker without a card: the ones whose chat pepo can
# hold to "ask", so a worker of theirs asks for what Claude's would (v2.14, docs/10 section 1).
# - Claude: its default permission mode;
# - Codex: its thread is opened with approval on-request, a read-only sandbox and the person as
#   reviewer (pepo.chat.codex_client.permission_policy), so every write and outside command asks;
# - an ACP agent that has a session mode for "ask" (pepo.agents.acp_specs modes): pepo sets it.
# An ACP agent with no modes decides by its own rule what to ask for; pepo cannot tell what that
# lets through, so a worker of one still shows a card. orca has no such list: its bots' workers
# are chats that take the bot's permission whatever the agent (docs/07 section 4).
def _held_to_ask() -> tuple[str, ...]:
    from pepo.agents.acp_specs import ACP_SPECS

    acp = tuple(a for a, spec in ACP_SPECS.items() if "ask" in spec.modes)
    return ("claude", "fake", "codex", "fake-codex", *acp)


CHAT_AGENTS = _held_to_ask()

_OPTION_RULES: dict[tuple[str, ...], Callable[[list[str], Callable[[], bool]], bool]] = {
    ("orchestration", "worker-start"): _worker_start,
    ("worktree", "create"): lambda args, _: _setup_ok(args, "--base"),
    ("automations", "create"): lambda args, _: not _has(args, *_AUTOMATION_ASKS),
    ("automations", "edit"): lambda args, _: not _has(args, *_AUTOMATION_ASKS),
    ("bot", "group", "members"): lambda args, _: not _has(args, "--add", "--remove"),
    ("doctor",): lambda args, _: all(a == "--json" for a in args),  # --undo-old-layout edits files
}


def _may_become_option(command: str) -> bool:
    """True when bash could turn a word into an option this module cannot read: something it
    expands outside quotes, a word that starts with "$" inside double quotes, or one broken over two
    lines by a backslash."""
    quote: str | None = None
    word_empty = True  # nothing literal in this word yet
    i = 0
    while i < len(command):
        ch = command[i]
        if quote == "'":
            quote = None if ch == "'" else quote
            word_empty = word_empty and ch == "'"
        elif ch == "\\":
            if command[i + 1 : i + 2] in ("\n", "\r"):
                return True  # bash joins the lines, shlex does not
            word_empty = False
            i += 1
        elif quote == '"':
            if ch == '"':
                quote = None
            elif ch == "$" and word_empty:
                return True
            else:
                word_empty = False
        elif ch in "'\"":
            quote = ch
        elif ch.isspace():
            word_empty = True
        elif ch in "$*?[{" or (ch == "~" and word_empty):
            return True
        else:
            word_empty = False
        i += 1
    return False


def runs_quietly(command: Any, starts_chats: Callable[[], bool] = lambda: False) -> bool:
    """Whether this Bash command is one plain pepo command from QUIET. starts_chats: whether a
    worker this chat starts is always a chat, which inherits the chat's own permission."""
    if not is_plain_pepo_command(command):
        return False
    words = shlex.split(command)[1:]
    path: tuple[str, ...] = ()
    while words and (*path, words[0]) in _KNOWN:
        path, words = (*path, words[0]), words[1:]
    if words and words[0] in _HELP:
        return True  # argparse prints the help of what it has read so far and stops there
    if path not in QUIET or (path in _GROUPS and words):
        # unknown, or something before the action (`pepo bot look-around --bot x set ...`)
        return False
    rule = _OPTION_RULES.get(path)
    if rule is None:
        return True
    # after "--" argparse reads no more options
    return "--" not in words and not _may_become_option(command) and rule(words, starts_chats)


def auto_allowed(
    owner: str | None,
    tool_name: str,
    inp: dict[str, Any],
    *,
    starts_chats: Callable[[], bool] | None = None,
) -> bool:
    """Only bot chats and chat workers (chat_sessions.owner), only Bash, only a quiet pepo command.
    False means "ask as before", never "deny". starts_chats: see runs_quietly; a bot chat's workers
    always are."""
    if owner not in ("bot", "worker") or tool_name != "Bash":
        return False
    return runs_quietly(inp.get("command"), starts_chats or (lambda: owner == "bot"))
