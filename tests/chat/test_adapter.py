"""pepo.chat.adapter: options, message mapping and reply rules (no SDK session)."""

from __future__ import annotations

from claude_agent_sdk import (
    AssistantMessage,
    PermissionResultAllow,
    PermissionResultDeny,
    PermissionUpdate,
    ResultMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from claude_agent_sdk.types import PermissionRuleValue

from pepo.chat import adapter
from pepo.chat.fake import FakeClaudeTransport, parse_script, wants_fake
from pepo.contracts.models import PermissionDecision
from pepo.contracts.status import TurnOutcome


def _cb(*a):
    return None


def test_options_always_explicit(monkeypatch):
    monkeypatch.setattr(adapter.shutil, "which", lambda name: "/usr/local/bin/claude")
    o = adapter.build_options(
        cwd="/w",
        permission_mode="default",
        model=None,
        system_prompt="be brief",
        resume="sid-1",
        env={"A": "1"},
        can_use_tool=_cb,
    )
    assert o.permission_mode == "default"
    assert o.system_prompt == {"type": "preset", "preset": "claude_code", "append": "be brief"}
    assert (o.cwd, o.resume, o.env, o.cli_path) == (
        "/w",
        "sid-1",
        {"A": "1"},
        "/usr/local/bin/claude",
    )
    monkeypatch.setattr(adapter.shutil, "which", lambda name: None)
    o = adapter.build_options(
        cwd="/w", permission_mode="plan", model="sonnet", system_prompt=None, resume=None,
        env={}, can_use_tool=_cb,
    )  # fmt: skip
    assert o.cli_path is None  # the SDK's bundled CLI
    assert o.system_prompt == {"type": "preset", "preset": "claude_code"}


def test_fake_selection(monkeypatch):
    monkeypatch.delenv("PEPO_CHAT_FAKE", raising=False)
    assert wants_fake("fake") and not wants_fake("claude")
    assert wants_fake("claude", {"PEPO_CHAT_FAKE": "1"})
    # agent "claude" builds a real client (never connected here: no CLI, no tokens)
    real = adapter.make_client(
        agent="claude", cwd="/w", permission_mode="default", model=None, system_prompt=None,
        resume=None, env={}, can_use_tool=_cb,
    )  # fmt: skip
    assert real._custom_transport is None and real.options.permission_mode == "default"
    monkeypatch.setenv("PEPO_CHAT_FAKE", "1")
    assert wants_fake("claude")
    c = adapter.make_client(
        agent="claude", cwd="/w", permission_mode="default", model=None, system_prompt=None,
        resume="sid-9", env={}, can_use_tool=_cb,
    )  # fmt: skip
    assert isinstance(c._custom_transport, FakeClaudeTransport)
    assert c._custom_transport.session_id == "sid-9"


def test_parse_script():
    assert parse_script("hi there") == [("echo", "hi there")]
    assert parse_script("intro\n!say a\n  !bash ls -l\n!nope x") == [
        ("say", "a"),
        ("bash", "ls -l"),
    ]


def test_message_events():
    msg = AssistantMessage(
        content=[
            ThinkingBlock(thinking="", signature="s"),
            ThinkingBlock(thinking="hmm", signature="s"),
            TextBlock(text="hello"),
            ToolUseBlock(id="t1", name="Edit", input={"file_path": "/a/b.py", "old_string": "x"}),
        ],
        model="m",
    )
    assert adapter.message_events(msg) == [
        ("thinking", {"text": "hmm"}),
        ("assistant_text", {"text": "hello"}),
        (
            "tool_use",
            {
                "tool_use_id": "t1",
                "name": "Edit",
                "input": {"file_path": "/a/b.py", "old_string": "x"},
                "summary": "/a/b.py",
            },
        ),
    ]
    um = UserMessage(
        content=[
            ToolResultBlock(
                tool_use_id="t1", content=[{"type": "text", "text": "ok"}], is_error=None
            )
        ]
    )
    assert adapter.message_events(um) == [
        ("tool_result", {"tool_use_id": "t1", "is_error": False, "text": "ok"})
    ]


def _result(**kw):
    base = dict(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                session_id="s")  # fmt: skip
    base.update(kw)
    return ResultMessage(**base)


def test_result_outcome():
    # orca: user stops are error results with an aborted terminal reason
    assert adapter.result_outcome(_result()) == TurnOutcome.SUCCESS
    r = _result(subtype="error_during_execution", is_error=True, terminal_reason="aborted_tools")
    assert adapter.result_outcome(r) == TurnOutcome.CANCELLATION
    r = _result(subtype="error_max_turns", is_error=True, result="")
    assert adapter.result_outcome(r) == TurnOutcome.FAILURE
    assert adapter.result_error(r) == "error_max_turns"


def test_permission_reply_rules():
    sugg = [
        PermissionUpdate(
            type="addRules",
            rules=[PermissionRuleValue(tool_name="Bash", rule_content="ls")],
            behavior="allow",
            destination="localSettings",
        )
    ]
    r = adapter.permission_reply(PermissionDecision(decision="allow_session"), sugg)
    assert isinstance(r, PermissionResultAllow)
    assert r.updated_permissions[0].destination == "session"
    assert sugg[0].destination == "localSettings"  # not mutated
    r = adapter.permission_reply(PermissionDecision(decision="allow_once"), sugg)
    assert r.updated_permissions is None and r.updated_input is None
    r = adapter.permission_reply(PermissionDecision(decision="deny"), sugg)
    assert isinstance(r, PermissionResultDeny) and r.message == "User denied this action."


def test_exit_plan_mode_is_answered_as_a_plan():
    """orca: allowForSession never persists rules for a plan; deny asks to keep planning."""
    sugg = [PermissionUpdate(type="setMode", mode="acceptEdits", destination="localSettings")]
    assert adapter.is_plan("ExitPlanMode", {"plan": "1. do it"})
    assert not adapter.is_plan("ExitPlanMode", {"plan": "  "})
    assert not adapter.is_plan("Bash", {"plan": "x"})
    r = adapter.permission_reply(PermissionDecision(decision="allow_session"), sugg, plan=True)
    assert isinstance(r, PermissionResultAllow) and r.updated_permissions is None
    r = adapter.permission_reply(PermissionDecision(decision="deny"), sugg, plan=True)
    assert r.message.startswith("The user asked you to keep planning.")
    r = adapter.permission_reply(
        PermissionDecision(decision="deny", message="smaller steps"), sugg, plan=True
    )
    assert r.message == "The user asked you to keep planning and said:\nsmaller steps"


def test_question_reply_keys():
    inp = {
        "questions": [
            {"question": "Q1?", "header": "One", "options": [{"label": "a"}], "multiSelect": False},
            {"question": "Q2?", "header": "Two", "options": [{"label": "b"}], "multiSelect": True},
            {"question": "Q3?", "options": [], "multiSelect": False},
        ]
    }
    r, sent = adapter.question_reply(inp, {"One": "a", "Q2?": "b", "q3": ["x", "y"]})
    assert sent == {"Q1?": "a", "Q2?": ["b"], "Q3?": "x, y"}
    assert r.updated_input == {**inp, "answers": sent}
