"""Contracts v2.14: round 2 of the agent runtime and the P4 leftovers (docs/10-p5.html section 9,
docs/09-p4.html). No migration: 012 was reserved and not needed."""

from __future__ import annotations

from pepo.contracts import launchenv, rpc
from pepo.contracts.rpc import BoardRequest, ReviewRequest, Settings, SettingsUpdateParams


def version() -> tuple[int, ...]:
    return tuple(int(x) for x in rpc.CONTRACT_VERSION.split("."))


def test_the_version_and_the_new_methods():
    assert version() >= (2, 14, 0)
    for method in ("agent.teams.tmux", "agent.teams.list", "agent.models"):
        assert method in rpc.METHODS, method
    params, result = rpc.METHODS["agent.models"]
    assert set(params.model_fields) >= {"agent", "refresh"}
    assert set(result.model_fields) >= {"agent", "models", "current", "detail", "cached"}
    tmux, answer = rpc.METHODS["agent.teams.tmux"]
    assert "argv" in tmux.model_fields
    assert set(answer.model_fields) >= {"ok", "exit_code", "stdout", "stderr"}


def test_the_new_actions_and_the_new_setting():
    assert BoardRequest(action="column_icon", lane="todo", filters={"icon": "flag"}).action
    assert ReviewRequest(worktree_id="w", action="mentions").action == "mentions"
    assert Settings().acp_shared_servers == []
    assert "acp_shared_servers" in SettingsUpdateParams.model_fields


def test_the_launch_environment_can_name_variables_to_leave_out():
    """What the accounts lane uses to strip sign-in variables at a start: the reserved entry
    PEPO_ENV_REMOVE, honoured by the PTY and the chat launchers."""
    env = launchenv.with_removed({"A": "1"}, ["ANTHROPIC_API_KEY", "TERM_PROGRAM"])
    assert launchenv.removed_names(env) == ("ANTHROPIC_API_KEY", "TERM_PROGRAM")
    merged = launchenv.merge_env(env, {"B": "2", launchenv.ENV_REMOVE: "OPENAI_API_KEY"})
    assert set(launchenv.removed_names(merged)) == {
        "ANTHROPIC_API_KEY",
        "TERM_PROGRAM",
        "OPENAI_API_KEY",
    }
    applied = launchenv.apply_removed({**merged, "ANTHROPIC_API_KEY": "secret", "KEEP": "x"})
    assert "ANTHROPIC_API_KEY" not in applied and launchenv.ENV_REMOVE not in applied
    assert applied["KEEP"] == "x" and applied["A"] == "1" and applied["B"] == "2"
    # a later value for a name wins over an earlier removal of it
    again = launchenv.merge_env(env, {"TERM_PROGRAM": "pepo"})
    assert "TERM_PROGRAM" not in launchenv.removed_names(again)
