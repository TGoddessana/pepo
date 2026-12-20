"""Bot chats run a single plain `pepo ...` Bash command without a card; everything else asks as
before (fake SDK, `!bash <command>`). The real ~/.claude/settings.json is never touched."""

from __future__ import annotations

import os

import pytest

from pepo.chat.auto_allow import auto_allowed, is_plain_pepo_command

ALLOWED = [
    "pepo bot reply --body 'done; next (later) | ok'",
    'pepo bot item update 12 --note "a & b > c"',
    "pepo orchestration check",
    'pepo orchestration send --subject "x" --body "it\'s fine"',
    "  pepo   bot list  ",
    "pepo",
    "pepo x $HOME ~/f *.py",  # expansions only make arguments for pepo
]

# Hands-on check 2026-12-11: the bot's comments carry Markdown; inside single quotes backticks,
# `$(` and newlines are text to bash.
ALLOWED_QUOTED = [
    "pepo bot item set 1 --status needs-you --comment 'The bug: line 2 is `return a - b`.'",
    "pepo x '$(id)'",
    "pepo bot reply --text 'line one\nline two'",
    'pepo bot reply --text "two\nlines"',
    "pepo x 'a `b` c' --flag \\`literal",
]

REJECTED = [
    'pepo x "`id`"',
    "pepo x 'ok' `id`",
    "pepo x 'ok'\nrm -rf /",
    "pepo x; rm -rf /",
    "pepo x;rm -rf /",
    "pepo x && echo hi",
    "pepo x || echo hi",
    "pepo x | sh",
    "pepo x|sh",
    "pepo x &",
    "pepo x & echo hi",
    "pepo x > out.txt",
    "pepo x >> out.txt",
    "pepo x 2>/dev/null",
    "pepo x < in.txt",
    "pepo x <<EOF",
    "pepo x >|f",
    "pepo x <(echo hi)",
    "pepo x `id`",
    "pepo x $(id)",
    'pepo x "$(id)"',
    "pepo x ${X:-$(id)}",
    "pepo x\nrm -rf /",
    "pepo x\rrm",
    "pepo x \\\nrm",
    "FOO=1 pepo x",
    "PATH=/tmp pepo x",
    "env pepo x",
    "/usr/local/bin/pepo x",
    "./pepo x",
    "(pepo x)",
    "{ pepo x; }",
    "sh -c 'pepo x'",
    "pepo x #; rm",
    "pepo x#;rm",
    'pepo x ";"',  # a quoted operator alone: refused, shlex cannot tell
    "pepo 'unbalanced",
    "pepox",
    "echo pepo",
    "",
    None,
    ["pepo", "x"],
]


@pytest.mark.parametrize("command", ALLOWED)
def test_plain_pepo_commands(command):
    assert is_plain_pepo_command(command)


@pytest.mark.parametrize("command", REJECTED)
def test_anything_else_asks(command):
    assert not is_plain_pepo_command(command)


def test_only_bot_chats_chat_workers_and_bash():
    cmd = {"command": "pepo bot list"}
    assert auto_allowed("bot", "Bash", cmd)
    assert auto_allowed("worker", "Bash", cmd)  # docs/07 section 1
    for owner in ("user", "group", None):
        assert not auto_allowed(owner, "Bash", cmd)
    assert not auto_allowed("bot", "Write", {"command": "pepo bot list"})


@pytest.fixture
def stub_pepo(tmp_path):
    """A `pepo` on PATH that only echoes, so the test runs no real CLI."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "pepo"
    stub.write_text('#!/bin/sh\necho "stub pepo $*"\n')
    stub.chmod(0o755)
    return {"PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}


async def test_bot_chat_runs_plain_pepo_without_a_card(env, stub_pepo):
    bot = await env.chat.start(
        cwd=env.cwd, agent="fake", owner="bot", env=stub_pepo,
        prompt="!bash pepo bot reply --body 'a; b'\n!say ok",
    )  # fmt: skip
    await env.wait_event(bot.id, "turn_finished")
    assert not env.events(bot.id, "permission_request")
    assert env.events(bot.id, "tool_result")[0]["data"]["text"] == "stub pepo bot reply --body a; b"
    assert env.att.entries() == []


@pytest.mark.parametrize(
    "command", ["pepo bot list; touch hacked", "pepo bot list > hacked", "FOO=1 pepo bot list"]
)
async def test_bot_chat_still_asks_for_anything_else(env, stub_pepo, command):
    bot = await env.chat.start(
        cwd=env.cwd, agent="fake", owner="bot", env=stub_pepo, prompt=f"!bash {command}"
    )
    req = await env.wait_event(bot.id, "permission_request")
    assert req["data"]["tool_name"] == "Bash"
    assert not os.path.exists(os.path.join(env.cwd, "hacked"))
    await env.chat.interrupt(bot.id)


async def test_user_chat_still_asks_for_pepo(env, stub_pepo):
    chat = await env.chat.start(
        cwd=env.cwd, agent="fake", env=stub_pepo, prompt="!bash pepo bot list"
    )
    req = await env.wait_event(chat.id, "permission_request")
    assert req["data"]["summary"] == "pepo bot list"
    await env.chat.interrupt(chat.id)


@pytest.mark.parametrize("command", ALLOWED_QUOTED)
def test_quoted_text_with_backticks_and_newlines_is_plain(command):
    assert is_plain_pepo_command(command), command
