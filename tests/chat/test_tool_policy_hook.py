"""Policy chats deny through a PreToolUse hook too: Claude Code skips can_use_tool for a call the
user's own allow rules already allow (hands-on check 2026-12-12: `Bash(touch:*)` in the settings
ran `touch` in a read-only chat)."""

from __future__ import annotations

import asyncio

import pytest

from pepo.chat import adapter, tool_policy


def _run(hook, name, inp):
    return asyncio.run(hook({"tool_name": name, "tool_input": inp}, "toolu_1", None))


def test_default_policy_has_no_hook():
    assert tool_policy.pre_tool_use_hook("default") is None


def test_read_only_hook_denies_writes_and_stays_silent_on_reads():
    hook = tool_policy.pre_tool_use_hook("read_only")
    assert hook is not None
    out = _run(hook, "Bash", {"command": "gh pr merge 12 --squash"})
    spec = out["hookSpecificOutput"]
    assert spec["hookEventName"] == "PreToolUse"
    assert spec["permissionDecision"] == "deny"
    assert spec["permissionDecisionReason"] == tool_policy.DENY_READ_ONLY
    assert (
        _run(hook, "Bash", {"command": "touch x"})["hookSpecificOutput"]["permissionDecision"]
        == "deny"
    )
    assert (
        _run(hook, "Write", {"file_path": "x"})["hookSpecificOutput"]["permissionDecision"]
        == "deny"
    )
    assert (
        _run(hook, "mcp__github__merge", {})["hookSpecificOutput"]["permissionDecision"] == "deny"
    )
    # an allowed read gets no opinion, so the user's deny rules and can_use_tool still apply
    assert _run(hook, "Bash", {"command": "git status"}) == {}
    assert _run(hook, "Read", {"file_path": "/x"}) == {}


def test_none_hook_denies_everything_even_odd_input():
    hook = tool_policy.pre_tool_use_hook("none")
    assert hook is not None
    for name in ("Read", "Bash", "mcp__x__y"):
        assert _run(hook, name, {})["hookSpecificOutput"]["permissionDecision"] == "deny"
    out = asyncio.run(hook({"tool_name": None, "tool_input": "junk"}, None, None))
    assert out["hookSpecificOutput"]["permissionDecisionReason"] == tool_policy.DENY_NONE


def test_options_carry_the_hook_and_fail_closed():
    hook = tool_policy.pre_tool_use_hook("read_only")
    opts = adapter.build_options(
        cwd="/tmp",
        permission_mode="default",
        model=None,
        system_prompt=None,
        resume=None,
        env={},
        can_use_tool=lambda *a: None,
        tools=["Read"],
        pre_tool_use=hook,
    )
    (matcher,) = opts.hooks["PreToolUse"]
    assert matcher.matcher is None and matcher.hooks == [hook] and matcher.on_failure == "block"
    plain = adapter.build_options(
        cwd="/tmp",
        permission_mode="default",
        model=None,
        system_prompt=None,
        resume=None,
        env={},
        can_use_tool=lambda *a: None,
    )
    assert not plain.hooks


@pytest.mark.filterwarnings("ignore::claude_agent_sdk.CanUseToolShadowedWarning")
def test_the_hook_denies_before_rules_that_would_allow(tmp_path):
    """Through the fake CLI in bypassPermissions (allows every call without asking): the hook still
    refuses `touch` in a read-only chat, and can_use_tool is never reached."""
    from claude_agent_sdk import ResultMessage, UserMessage

    asked: list[str] = []

    async def can_use_tool(name, inp, ctx):
        asked.append(name)
        raise AssertionError("not reached")

    async def main() -> list[str]:
        client = adapter.make_client(
            agent="fake",
            cwd=str(tmp_path),
            permission_mode="bypassPermissions",
            model=None,
            system_prompt=None,
            resume=None,
            env={},
            can_use_tool=can_use_tool,
            tools=tool_policy.sdk_tools("read_only"),
            pre_tool_use=tool_policy.pre_tool_use_hook("read_only"),
        )
        results: list[str] = []
        await client.connect()
        try:
            await client.query("!bash touch made.txt")
            async for msg in client.receive_response():
                if isinstance(msg, UserMessage) and isinstance(msg.content, list):
                    results += [str(getattr(b, "content", "")) for b in msg.content]
                if isinstance(msg, ResultMessage):
                    break
        finally:
            await client.disconnect()
        return results

    results = asyncio.run(main())
    assert not (tmp_path / "made.txt").exists()
    assert asked == []
    assert any(tool_policy.DENY_READ_ONLY in r for r in results)
