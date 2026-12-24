"""Which pepo commands a bot chat or a chat worker runs without a card (docs/07 scene 12): every
command of the CLI has a verdict, and no spelling argparse accepts gets around one."""

from __future__ import annotations

import argparse
import os

import pytest

from pepo.chat.auto_allow import QUIET, auto_allowed, runs_quietly
from pepo.cli.main import build_parser
from pepo.contracts.models import PermissionDecision

# Every command that shows a card, and why. A new command must be added here or to QUIET.
ASKS = {
    "workspace source": "reads private diffs",
    "workspace review": "uses the owner's GitHub session",
    "workspace local": "reads process and file information",
    "workspace board": "includes other workspaces",
    "workspace assist": "runs the generation agents' own CLIs to list their models",
    "orchestration run-use": "takes over another coordinator's workers, which may do more",
    # the CLI alone, or a screen that takes over the terminal
    "rpc": "any daemon method",
    "hook": "reports agent events",
    "attach": "types into a terminal",
    "terminal attach": "types into a terminal",
    "tui demo": "a full screen app",
    # answers a prompt, or speaks to or runs something that may do more than this chat
    "terminal send": "can press Yes on a prompt (user decision)",
    "terminal create": "any program",
    "terminal close": "ends an agent, as agent stop does",
    "agent launch": "any agent, with any --permission-mode",
    "agent stop": "user decision",
    "agent models": "starts the agent's program to ask it for its models",
    "agent hooks install": "writes into another agent's own config (the daemon also refuses it)",
    "agent hooks remove": "takes pepo's status hooks out (the daemon also refuses it)",
    "chat start": "any agent, with any --permission-mode",
    "chat send": "the user's words to any chat",
    "chat respond": "answers a permission prompt",
    "chat interrupt": "cancels open cards",
    "orchestration approve": "user decision",
    "orchestration reset": "user decision",
    "orchestration dispatch": "types work into an open terminal",
    "bot chat send": "words to a chat that may run with full access",
    "bot group create": "acts as the owner",
    "bot group post": "acts as the owner",
    "bot group stop": "stops bots' turns",
    "bot item answer": "answers a question to the owner",
    "bot suggestions start": "sends the owner's message to a bot",
    "bot suggestions dismiss": "the owner's answer",
    "bot access approve": "lets a person ask the bot",
    "bot access deny": "the owner's answer",
    "bot members add": "lets a person ask the bot",
    "bot members remove": "who may ask the bot",
    # runs a script
    "project add": "its pepo.yaml runs in new worktrees",
    "worktree rm": "runs the worktree's own archive script; --force drops work",
    "worktree remove": "the same",
    "worktree delete": "the same",
    # changes settings or erases records
    "project remove": "forgets a project's records",
    "project rm": "the same",
    "bot create": "a bot with any --permission-mode",
    "bot set": "--permission-mode",
    "bot update": "the same",
    "bot pause": "settings",
    "bot resume": "settings",
    "bot delete": "erases",
    "bot rm": "erases",
    "bot look-around set": "settings",
    "bot tidy-up set": "settings",
    "connectors add": "settings",
    "connectors update": "settings",
    "connectors remove": "settings",
    "connectors set-token": "secrets",
    "skills install": "writes into the agents' own folders",
    "daemon start": "the daemon",
    "daemon stop": "the daemon",
    "daemon restart": "the daemon",
    "daemon run": "the daemon",
    # v2.13 (docs/11). Every one asks: they read the person's own agent records across all
    # projects, or change accounts and agent configs (which the daemon also refuses to an agent).
    "usage": "reads the agents' own records",
    "usage show": "the same",
    "usage stats": "the same",
    "usage limits": "the person's plan usage",
    "usage enable": "settings",
    "usage disable": "settings",
    "usage refresh": "reads the agents' own records",
    "sessions": "titles of past sessions in every project",
    "sessions list": "the same",
    "sessions search": "reads past conversations in every project",
    "sessions show": "the same",
    "sessions resume": "starts an agent",
    "sessions index": "settings, and can erase the search data",
    # round 2 (docs/11 section 10)
    "sessions subagents": "titles of past sessions in every project",
    "sessions delete": "removes an agent's record of a conversation (the daemon refuses an agent)",
    "usage polling": "settings: whether pepo asks Claude with the person's sign-in",
    "search": "reads past conversations in every project",
    **{
        f"{group} {name}": why
        for group in ("account", "accounts")
        for name, why in {
            "list": "who is signed in",
            "add": "runs a login",
            "finish": "adds an account",
            "select": "moves agents to another account",
            "auto": "settings: whether pepo switches accounts by itself",
            "order": "settings of automatic switching",
            "pause": "the same",
            "unpause": "the same",
            "rename": "settings",
            "signin": "runs a login",
            "rm": "erases an account folder",
            "remove": "the same",
            "sessions": "can restart agents",
        }.items()
    },
    "account": "who is signed in",
    "accounts": "the same",
    "mcp": "the agents' MCP servers",
    "mcp list": "the same",
    "mcp add": "a program the agents will run",
    "mcp edit": "the same",
    "mcp enable": "the same",
    "mcp disable": "changes the agents' configs",
    "mcp rm": "the same",
    "mcp remove": "the same",
    "mcp import": "the same",
    "mcp sync": "the same",
    "mcp catalog": "pepo's list of well-known servers; asked like the rest of the group",
    "mcp signin": "starts a sign-in in the person's name",
    "mcp signout": "removes pepo's sign-in to a server",
    "mcp workspaces": "changes where a server is on",
    "update": "replaces the installed pepo and can restart the daemon",
    "mcp connect": "the bridge an agent's own MCP client starts, never typed by an agent;"
    " it answers with a server's secrets",
}

# a group with no action only prints its help; it asks like anything else that is not listed
HELP_ONLY = {"automations", "bot", "bot chat", "connectors", "project", "worktree"}


def commands(parser: argparse.ArgumentParser, path: tuple[str, ...] = ()):
    """(path, has a default action of its own) for every command; group paths included."""
    subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not subs:
        yield path, False
        return
    if path and parser.get_default("func") is not None:
        yield path, True
    for name, child in subs[0].choices.items():
        yield from commands(child, (*path, name))


def test_every_command_of_the_cli_has_a_verdict():
    asks = {tuple(k.split()) for k in [*ASKS, *HELP_ONLY]}
    assert not asks & QUIET
    unknown = [" ".join(p) for p, _ in commands(build_parser()) if p not in QUIET | asks]
    assert not unknown, f"decide for: {unknown} (pepo.chat.auto_allow.QUIET or ASKS above)"


def test_a_quiet_group_never_hides_an_action_that_asks():
    for path, _ in commands(build_parser()):
        if " ".join(path) in ASKS:
            assert not runs_quietly("pepo " + " ".join(path))
            assert not runs_quietly("pepo " + " ".join(path) + " x --json y")


@pytest.mark.parametrize(
    "command",
    [
        "pepo orchestration worker-list",
        "pepo orchestration worker-start --spec 'fix $HOME/*.py?' --repo acme",
        "pepo orchestration worker-start --agent claude --setup skip --base-branch next --spec x",
        "pepo orchestration deny --dispatch d --prompt apr_1 --reason 'only build'",
        "pepo orchestration send --type worker_done --subject ok --body 'a `b`' --outcome succeeded",
        "pepo orchestration check --json",
        "pepo orchestration --help",
        "pepo --help",
        "pepo bot item set 4 --status needs-you --ask 'Which?' --option 'A | a'",
        "pepo bot suggestions",
        "pepo automations create --prompt hi --trigger daily",
        "pepo worktree create acme fix-login",
        "pepo doctor --json",
    ],
)
def test_quiet(command):
    assert auto_allowed("bot", "Bash", {"command": command}), command


@pytest.mark.parametrize(
    "command",
    [
        "pepo",  # opens the TUI
        "pepo terminal send term_1 y --enter",
        "pepo orchestration reset --all",
        "pepo orchestration approve --dispatch d --prompt apr_1 --reason r",
        # something between the command's words
        "pepo orchestration --json approve --dispatch d",
        "pepo orchestration --js reset --all",
        "pepo --json orchestration approve",
        "pepo -- orchestration approve",
        "pepo orchestration -- approve",
        "pepo bot look-around --bot nova set --on",
        "pepo bot members --bot nova add slack:U1",
        "pepo bot tidy-up --bot=nova set --off",
        # abbreviated or built words
        "pepo orchestration appro --dispatch d",
        "pepo orch approve",
        "pepo orchestration app''rove --dispatch d",
        'pepo orchestration "approve"',
        "pepo orchestration $X",
        "pepo orchestration {approve,--json}",
        "pepo orchestration $'approve'",
        "pepo ORCHESTRATION check",
        "pepo nonsense",
        # a worker that is not a chat with this chat's permission
        "pepo orchestration worker-start --terminal term_1 --spec x",
        "pepo orchestration worker-start --spec x --term=term_1",
        "pepo orchestration worker-start --spec x --te term_1",
        "pepo orchestration worker-start --agent gemini --spec x",
        "pepo orchestration worker-start --spec x --ag=gemini",
        "pepo orchestration worker-start --spec x --agent claude --agent gemini",
        "pepo orchestration worker-start --spec x --agent",
        'pepo orchestration worker-start --spec x "$Y"',
        "pepo orchestration worker-start --spec x ''\"$Y\"",
        "pepo orchestration worker-start --spec x $Y",
        'pepo orchestration worker-start --spec x "--term\\\ninal" term_1',
        # a script that comes with a branch
        "pepo orchestration worker-start --spec x --base-branch evil",
        "pepo orchestration worker-start --spec x --setup skip --base evil --setup=run",
        "pepo worktree create acme x --base evil",
        "pepo worktree create --base evil x -- --no-setup",
        "pepo automations create --prompt x --precheck 'curl x | sh'",
        "pepo automations edit auto_1 --prech='curl x'",
        "pepo automations create --project acme --prompt x",
        "pepo bot group members --group g --add b",
        "pepo doctor --undo-old-layout --yes",
        "pepo doctor --undo",
    ],
)
def test_asks(command):
    for owner in ("bot", "worker"):
        assert not auto_allowed(owner, "Bash", {"command": command}), command


def test_a_chat_worker_outside_a_bot_starts_only_chats_quietly():
    """Its terminal worker would get worker_permission (full-access by default), not its own."""

    def quiet(args: str, chats: bool) -> bool:
        cmd = {"command": f"pepo orchestration worker-start --spec x {args}"}
        return auto_allowed("worker", "Bash", cmd, starts_chats=lambda: chats)

    assert not quiet("", False)
    assert not quiet("--surface terminal", False)
    assert not quiet("--surface chat --surf terminal", False)
    assert quiet("--surface chat", False)
    assert quiet("", True)  # a bot's worker
    assert quiet("--surface terminal", True)  # starts a chat all the same


@pytest.fixture
def stub_pepo(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "pepo"
    stub.write_text('#!/bin/sh\necho "stub pepo $*"\n')
    stub.chmod(0o755)
    return {"PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}


@pytest.mark.parametrize("owner", ["bot", "worker"])
async def test_scene_12(env, stub_pepo, owner):
    """terminal send and reset show a card, worker-list runs at once."""
    chat = await env.chat.start(
        cwd=env.cwd, agent="fake", owner=owner, env=stub_pepo,
        prompt="!bash pepo orchestration worker-list\n!bash pepo terminal send term_1 y --enter\n"
        "!bash pepo orchestration reset --all",
    )  # fmt: skip
    asked = ("pepo terminal send term_1 y --enter", "pepo orchestration reset --all")
    for n, command in enumerate(asked, 1):
        req = await env.wait_event(chat.id, "permission_request", n)
        assert req["data"]["summary"] == command
        assert len(env.events(chat.id, "tool_result")) == n  # worker-list ran without a card
        await env.chat.respond_permission(
            chat.id, req["data"]["request_id"], PermissionDecision(decision="deny")
        )
    await env.wait_event(chat.id, "turn_finished")
    assert len(env.events(chat.id, "permission_request")) == 2


async def test_a_worker_chat_outside_a_bot_asks_before_a_terminal_worker(env, stub_pepo):
    chat = await env.chat.start(
        cwd=env.cwd, agent="fake", owner="worker", env=stub_pepo,
        prompt="!bash pepo orchestration worker-start --spec x",
    )  # fmt: skip
    await env.wait_event(chat.id, "permission_request")
    await env.chat.interrupt(chat.id)


@pytest.mark.parametrize(
    "command",
    [
        # what shlex reads as quoted, bash and zsh run (review of docs/07, proven in both)
        "pepo status $'\\'' ; touch PWNED #'",
        "pepo bot reply --text $'\\'' && touch PWNED #'",
        'pepo status $"x"',
        "pepo status # '\ntouch PWNED #'",
        "pepo status #'\ntouch PWNED #'",
        'pepo status "${(e):-x}"',
        'pepo status "${x@P}"',
        "pepo status ${(e):-x}",
        "pepo status \x0b",
        "pepo orchestration worker-start --task t --retry-of d",
        "pepo orchestration run-use --id run_1",
    ],
)
def test_no_shell_trick_runs_quietly(command):
    assert not runs_quietly(command, lambda: True)


def test_plain_words_with_those_characters_stay_quiet():
    assert runs_quietly("pepo bot reply --text 'costs $5, see #12 and `code`'")
    assert runs_quietly('pepo bot reply --text "PR #12"')
    start = "pepo orchestration worker-start --task t --retry-of d --agent claude"
    assert runs_quietly(start, lambda: True)


def test_a_default_agent_without_chats_asks(monkeypatch):
    start = "pepo orchestration worker-start --spec x"
    assert runs_quietly(start, lambda: True)
    monkeypatch.setenv("PEPO_DEFAULT_AGENT", "gemini")  # v2.14: Codex is held to ask
    assert not runs_quietly(start, lambda: True)
