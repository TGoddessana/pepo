"""An Antigravity terminal worker's permission prompt, answered from pepo (contracts v2.14,
docs/10-p5.html section 9): the dialog is read from the screen and answered with the digit of its
single-use option. A real daemon and PTY, and tests/agents/standins/agy_terminal.py, which draws
agy's dialog and reports through pepo's hook command as agy's hooks do."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from pepo.contracts.rpc import RpcError
from pepo.orchestration.backends import agy_prompt
from pepo.settings import read_settings, update_settings

from .test_e2e import fast_fake, rows, screen, wait_for  # noqa: F401
from .test_r2_hooked_terminal import REPORT, rig  # noqa: F401

AGY = Path(__file__).resolve().parents[1] / "agents" / "standins" / "agy_terminal.py"
RULE = "\u2500" * 40
SQL = "SELECT * FROM worker_approvals WHERE dispatch_id=? ORDER BY created_at, rowid"


def dialog(question="Run this command?", options=None, body=None, footer=True) -> list[str]:
    options = options or ["Yes, run command", "Yes, and always allow this command", "No, cancel"]
    lines = [
        "agy 1.5.9",
        "",
        "Shell",
        RULE,
        *(body or ["Requesting permission for:", "  rm -rf build"]),
    ]
    lines += ["Reason: clean the output folder", "", question]
    lines += [f"{'> ' if i == 1 else '  '}{i}. {label}" for i, label in enumerate(options, 1)]
    if footer:
        lines.append("\u2191/\u2193 to navigate \u00b7 enter confirm \u00b7 esc to cancel")
    return lines


def test_the_dialog_is_read_only_when_it_is_safe_to_answer():
    p = agy_prompt.parse(dialog())
    assert (p.title, p.tool, p.detail) == ("Run this command?", "Shell", "rm -rf build")
    assert p.reason == "clean the output folder"
    # only the single-use answers: never the standing rule
    assert (p.allow.key, p.allow.label) == ("1", "Yes, run command")
    assert (p.deny.key, p.deny.label) == ("3", "No, cancel")
    assert agy_prompt.has_dialog(dialog())
    # a different request is a different prompt
    other = agy_prompt.parse(dialog(body=["Requesting permission for:", "  rm -rf dist"]))
    assert other.fingerprint != p.fingerprint
    assert agy_prompt.parse(dialog()).fingerprint == p.fingerprint
    # scrollback that looks like a dialog: no footer, or the composer is back under it
    assert agy_prompt.parse(dialog(footer=False)) is None
    assert agy_prompt.parse([*dialog(), "? for shortcuts"]) is None
    # numbering with a gap, no cursor row, or two cursor rows
    assert agy_prompt.parse(dialog(options=["Yes, run command"])) is None
    broken = dialog()
    broken[-3] = "  4. Yes, and always allow this command"
    assert agy_prompt.parse(broken) is None
    two = [ln.replace("  3.", "> 3.") for ln in dialog()]
    assert agy_prompt.parse(two) is None
    # a question agy does not ask
    assert agy_prompt.parse(dialog(question="Delete everything?")) is None
    # only standing answers: nothing pepo may press
    always = dialog(options=["Yes, and always allow this command", "Switch to Auto mode"])
    assert agy_prompt.parse(always) is None and agy_prompt.has_dialog(always)
    # elevation is a person's to grant; refusing it is still offered
    elevation = agy_prompt.parse(
        dialog(question="Allow administrator elevation?", options=["Yes, proceed", "No, cancel"])
    )
    assert elevation.allow is None and elevation.deny.key == "2"
    # the request's opening is not on the screen: pepo cannot show it whole, so no allow
    clipped = agy_prompt.parse(dialog()[4:])
    assert clipped.allow is None and clipped.deny is not None
    long_body = [f"  line {i}" for i in range(30)]
    scrolled = agy_prompt.parse([*long_body, "", "Run this command?", *dialog()[-4:]])
    assert scrolled.allow is None and scrolled.detail.startswith("...\nline 18")
    # a command that prints a rule of its own cannot pass for the opening
    forged = dialog(
        body=[
            "Requesting permission for:",
            "  echo",
            "Shell",
            RULE,
            "Requesting permission for:",
            "  ls",
        ]
    )
    assert agy_prompt.parse(forged).allow is None
    # the same answer label twice: which one is meant is not clear
    twice = agy_prompt.parse(dialog(options=["Yes, run command", "Yes, run command", "No, cancel"]))
    assert twice.allow is None and twice.deny.key == "3"
    assert agy_prompt.shows_declined(["x", "User declined the tool call", "? for shortcuts"])
    assert not agy_prompt.shows_declined(["ran: ls"])


async def worker(rig, spec: str):  # noqa: F811
    overrides = dict(read_settings(rig.daemon.paths).agent_cmd_overrides)
    overrides["antigravity"] = f"{sys.executable} {AGY}"
    update_settings(rig.daemon.paths, {"agent_cmd_overrides": overrides})
    # agy reads its hooks from its own config: the person turned them on (docs/10 section 4)
    state = await rig.client.call("agent.hooks.install", {"agent": "antigravity"})
    assert state["state"] == "installed", state
    coord = await rig.launch()
    as_coord = rig.caller(coord)
    res = await as_coord.call(
        "orchestration.worker-start",
        {"spec": spec, "agent": "antigravity", "mode": "terminal", "worktree_name": "heron"},
    )
    did = res["dispatch"]["id"]
    w = rig.agent(res["agent_session_id"])
    a = (await wait_for(lambda: rows(rig.daemon, SQL, did), what="the prompt"))[0]
    wt = rig.daemon.service("workspace").get_worktree(w["worktree_id"])
    return as_coord, did, w, a, Path(wt.path)


async def test_a_coordinator_refuses_an_agy_workers_prompt_with_its_digit(rig):  # noqa: F811
    as_coord, did, w, a, folder = await worker(rig, f"!ask touch made.txt\n{REPORT}")
    assert (a["title"], a["tool"], a["detail"]) == ("Run this command?", "Shell", "touch made.txt")
    assert a["reason"] == "the task needs it" and a["terminal_id"] == w["terminal_id"]
    assert rig.agent(w["id"])["state"] == "waiting"
    # mail is not typed into the dialog: its "1" would pick the first option
    assert rig.backend(w).hold(rig.ref(w)) is not None
    params = {"dispatch_id": did, "approval_id": a["id"], "reason": "Only build."}
    denied = await as_coord.call("orchestration.deny", params)
    assert denied["approval"]["closed_by"] == "coordinator"
    await wait_for(
        lambda: "User declined the tool call" in screen(rig.daemon, w["terminal_id"]),
        what="agy's decline notice",
    )
    await wait_for(lambda: rig.orch.get_dispatch(did).status == "completed", what="worker_done")
    assert not (folder / "made.txt").exists()
    assert "standing rule saved" not in screen(rig.daemon, w["terminal_id"])


async def test_a_person_allows_an_agy_workers_prompt(rig):  # noqa: F811
    as_coord, did, w, a, folder = await worker(rig, f"!ask touch made.txt\n{REPORT}")
    done = await rig.client.call(
        "orchestration.approval-decide", {"approval_id": a["id"], "decision": "allow"}
    )
    assert done["approval"]["closed_by"] == "person"
    await wait_for(lambda: (folder / "made.txt").exists(), what="the command")
    assert "standing rule saved" not in screen(rig.daemon, w["terminal_id"])
    await wait_for(lambda: rig.orch.get_dispatch(did).status == "completed", what="worker_done")


async def test_a_prompt_answered_at_the_terminal_closes_the_approval(rig):  # noqa: F811
    as_coord, did, w, a, folder = await worker(rig, f"!ask touch made.txt\n!bash sleep 1\n{REPORT}")
    await rig.daemon.service("pty").send(w["terminal_id"], b"3")  # the person, at the terminal
    closed = await wait_for(
        lambda: [r for r in rows(rig.daemon, SQL, did) if r["state"] != "open"], what="closed"
    )
    assert closed[0]["closed_by"] == "worker-terminal"
    with pytest.raises(RpcError):
        await as_coord.call(
            "orchestration.deny", {"dispatch_id": did, "approval_id": a["id"], "reason": "No."}
        )


async def test_elevation_is_never_allowed_from_pepo(rig):  # noqa: F811
    as_coord, did, w, a, _ = await worker(rig, f"!elevate install tools\n{REPORT}")
    assert a["title"] == "Allow administrator elevation?" and a["person_only"] == 1
    with pytest.raises(RpcError, match="lets only a person approve"):
        await rig.client.call(
            "orchestration.approval-decide", {"approval_id": a["id"], "decision": "allow"}
        )
    assert "elevated" not in screen(rig.daemon, w["terminal_id"])
    await as_coord.call(
        "orchestration.deny", {"dispatch_id": did, "approval_id": a["id"], "reason": "No."}
    )
    await wait_for(
        lambda: "User declined the tool call" in screen(rig.daemon, w["terminal_id"]),
        what="agy's decline notice",
    )


async def test_a_key_the_terminal_did_not_take_opens_the_approval_again(rig, tmp_path, monkeypatch):  # noqa: F811
    """orca reopenOrClose: the digit was typed, the dialog did not move, so the approval is open
    again and the caller is told to try again. The second answer goes through."""
    monkeypatch.setenv("AGY_STANDIN_DEAF_ONCE", str(tmp_path))
    as_coord, did, w, a, folder = await worker(rig, f"!ask touch made.txt\n{REPORT}")
    params = {"dispatch_id": did, "approval_id": a["id"], "reason": "Only build."}
    with pytest.raises(RpcError) as refused:
        await as_coord.call("orchestration.deny", params)
    assert "did not take the answer" in str(refused.value) and "Try again" in str(refused.value)
    (row,) = rows(rig.daemon, SQL, did)
    assert row["state"] == "open" and row["closed_by"] is None and row["decision"] is None
    assert rig.backend(w).hold(rig.ref(w)) is not None  # still held: mail is not typed into it
    denied = await as_coord.call("orchestration.deny", params)
    assert denied["approval"]["closed_by"] == "coordinator"
    await wait_for(lambda: rig.orch.get_dispatch(did).status == "completed", what="worker_done")
    assert not (folder / "made.txt").exists()
