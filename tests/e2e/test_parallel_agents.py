"""docs/06 section 7 e2e (criterion 2): temp git repo -> project -> 2 worktrees -> 2 fake terminal
agents -> both ask permission (Needs you shows 2) -> each answered with `pepo terminal send` ->
both done within 2 s of the answer -> Activity has done entries -> Needs you is empty.

All through the `pepo` CLI against a `pepo daemon start` subprocess; checks via pepo.client.
"""

from __future__ import annotations

import time

import pytest

from .harness import wait_for


@pytest.fixture
def basic_world(make_world):
    return make_world(FAKE_AGENT_SCENARIO="basic")


def test_two_agents_permission_answered_from_cli_reach_done(basic_world):
    w = basic_world
    repo = w.make_repo()
    prj = w.cli_json("project", "add", str(repo))
    wts = [
        w.cli_json("worktree", "create", "--project", prj["id"], "--name", n, "--json")
        for n in ("alpha", "beta")
    ]
    assert {wt["name"] for wt in wts} == {"alpha", "beta"}
    assert all((w.root / "workspaces" / "repo" / wt["name"]).is_dir() for wt in wts)

    agents = [
        w.cli_json(
            "agent", "launch", "--worktree", wt["id"], "--agent", "fake", "--json", "run the tests"
        )
        for wt in wts
    ]
    ids = {a["id"] for a in agents}

    # both reach the permission prompt: Needs you lists both
    def both_waiting() -> list | None:
        e = w.call("needs_you.list")["entries"]
        return e if {x["agent_session_id"] for x in e} == ids else None

    entries = wait_for(both_waiting, what="2 Needs you entries")
    assert len(entries) == 2
    assert all("needs permission for Bash" in e["title"] for e in entries)
    assert w.call("system.status")["needs_you"] == 2
    listed = {a["id"]: a for a in w.call("agent.list", {})["agents"]}
    assert {listed[i]["list_status"] for i in ids} == {"permission"}
    for a in agents:  # the hook (state) can land before the agent has drawn its prompt
        wait_for(
            lambda tid=a["terminal_id"]: "Allow Bash(echo fake test run)? [y/n]" in w.screen(tid),
            timeout=5,
            what="the permission prompt on screen",
        )

    # answer each from the CLI, as a user typing into the terminal
    for a in agents:
        answered = time.monotonic()
        w.cli("terminal", "send", a["terminal_id"], "y", "--enter")

        def done(aid: str = a["id"]) -> bool:
            ag = {x["id"]: x for x in w.call("agent.list", {})["agents"]}[aid]
            return ag["state"] == "done"

        wait_for(done, timeout=5, what=f"{a['id']} done")
        took = time.monotonic() - answered
        assert took < 2.0, f"{a['id']} took {took:.2f}s from answer to done"
        wait_for(
            lambda tid=a["terminal_id"]: "Turn finished." in w.screen(tid),
            timeout=5,
            what="Turn finished. on screen",
        )

    wait_for(lambda: not w.call("needs_you.list")["entries"], what="Needs you empty")
    assert w.call("system.status")["needs_you"] == 0
    # "done" goes to Activity after AGENT_DONE_QUIET_MS (1.5 s) of quiet, not at the Stop
    want = {f"agent:{i}" for i in ids}
    wait_for(
        lambda: (
            {e["subject"] for e in w.call("activity.list", {"kind": "done"})["entries"]} >= want
        ),
        timeout=5,
        what="2 done entries in Activity",
    )
    needs = w.call("activity.list", {"kind": "needs_you"})["entries"]
    assert {e["subject"] for e in needs} >= {f"agent:{i}" for i in ids}

    # the user's view of the same thing
    out = w.cli("status").stdout
    assert out.strip(), "pepo status printed nothing"
