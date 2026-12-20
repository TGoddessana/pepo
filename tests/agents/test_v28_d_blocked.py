"""Startup dialogs told apart (docs/07 S2), the hook timeouts, and prompt_answered."""

from __future__ import annotations

import pytest

from pepo.agents.blocked import REASON_TEXT, blocked_reason, reason_of
from pepo.agents.hooks import claude_settings
from pepo.cli import hook
from pepo.contracts.rpc import HookIngestParams
from pepo.orchestration import approval_holds

WARNING = """
 WARNING: Claude Code running in Bypass Permissions mode

 In Bypass Permissions mode, Claude Code will not ask for your approval before running
 potentially dangerous commands.
 This mode should only be used in a sandboxed container/VM that has restricted internet access
 and can easily be restored if damaged.

 By proceeding, you accept all responsibility for actions taken while running in Bypass
 Permissions mode.

 https://code.claude.com/docs/en/security

 ❯ 1. No, exit
   2. Yes, I accept

 Enter to confirm · Esc to cancel
""".splitlines()


@pytest.mark.parametrize(
    ("lines", "reason"),
    [
        (WARNING, "agent-bypass-warning"),
        (["", *WARNING, "", "", ""], "agent-bypass-warning"),
        (["> hi", "⏵⏵ bypass permissions on (shift+tab to cycle)"], None),
        (["Yes, I accept", "⏵⏵ bypass permissions on (shift+tab to cycle)"], None),
        (["Do you trust the files in this folder?", "❯ 1. Yes"], "agent-trust-workspace"),
        (["Detected a custom API key in your environment"], "agent-startup-dialog"),
        (["* Welcome", "> "], None),
    ],
)
def test_blocked_reason(lines, reason):
    assert blocked_reason(lines) == reason


def test_a_wrapped_title_still_counts():
    lines = [ln.strip() for ln in WARNING]
    lines[1:2] = ["WARNING: Claude Code running in", "Bypass Permissions mode"]
    assert blocked_reason(lines) == "agent-bypass-warning"


def test_reason_of_reads_the_rows_text_back():
    for reason, text in REASON_TEXT.items():
        assert reason_of(text) == reason
        assert len(text) < 200  # the Needs you line is never cut
    assert reason_of("Bash: ls") is None


def test_only_the_permission_hook_waits_and_each_side_outlasts_the_next():
    hooks = claude_settings("x")["hooks"]
    t = {ev: g[0]["hooks"][0]["timeout"] for ev, g in hooks.items()}
    assert {v for k, v in t.items() if k != "PermissionRequest"} == {5}
    # orca: 122 s held, 126 s curl, 130 s hook entry
    assert approval_holds.HOLD_S < hook.HOLD_TIMEOUT_S < t["PermissionRequest"]
    assert (approval_holds.HOLD_S, hook.HOLD_TIMEOUT_S, t["PermissionRequest"]) == (122, 126, 130)


async def test_prompt_answered_moves_only_a_waiting_prompt(env):
    d, mgr, att, _ = env
    a = await mgr.launch(
        worktree_id="wt_main", agent="fake", prompt=None,
        extra_env={"FAKE_AGENT_SCENARIO": "quick"},
    )  # fmt: skip

    def event(name: str, **kw) -> None:
        mgr.ingest(
            HookIngestParams(
                source="claude", agent_session_id=a.id, event={"hook_event_name": name, **kw}
            )
        )

    event("UserPromptSubmit", prompt="x")
    assert not mgr.prompt_answered(a.id)
    event("PermissionRequest", tool_name="Bash", tool_input={"command": "x"})
    assert mgr.get(a.id).list_status == "permission"
    changes = att.changes
    assert mgr.prompt_answered(a.id)
    assert (mgr.get(a.id).state, mgr.get(a.id).list_status) == ("working", "working")
    assert att.changes > changes and att.entries() == []
    assert d.events_of("agent.status")[-1]["agent"]["state"] == "working"
    assert not mgr.prompt_answered(a.id)
    event("PermissionRequest", tool_name="AskUserQuestion", tool_input={})
    assert not mgr.prompt_answered(a.id)  # a question is never answered here
