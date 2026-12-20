"""The orchestration screens of docs/07 section 6 on a real daemon, in the real app in a throwaway
tmux server: a terminal worker's permission card in its coordinator's chat, the person's answer, the
closing strip and Keep open. Set PEPO_E2E_SHOTS=<dir> to keep the screens."""

from __future__ import annotations

import os
import shlex
import time
from pathlib import Path

import pytest

from .harness import wait_for
from .screens import TmuxRig, tmux_bin

pytestmark = pytest.mark.skipif(tmux_bin() is None, reason="tmux is not installed")
SHOTS = Path(os.environ["PEPO_E2E_SHOTS"]) if os.environ.get("PEPO_E2E_SHOTS") else None


def test_a_workers_prompt_from_card_to_receipt_and_keep_open(make_world):
    w = make_world(FAKE_AGENT_SCENARIO="run", PEPO_WORKER_AUTO_CLOSE_S="60")
    w.write_settings(worker_permission="ask")
    prj = w.cli_json("project", "add", str(w.make_repo("acme")), "--name", "acme")
    wt = w.cli_json("worktree", "create", "--project", prj["id"], "--name", "lead", "--json")
    spec = w.root / "spec.md"
    spec.write_text(
        "!perm touch allowed-by-hand\n"
        "!bash pepo orchestration send --type worker_done --subject 'made it'"
        " --body 'Made the file. Nothing else. Done.' --outcome succeeded"
    )
    start = (
        "pepo orchestration worker-start --agent fake --surface terminal --worktree current"
        f" --task-title login --spec-file {shlex.quote(str(spec))}"
    )
    coord = w.call(
        "agent.launch",
        {
            "worktree_id": wt["id"],
            "agent": "fake",
            "mode": "chat",
            "permission_mode": "bypassPermissions",
            "prompt": f"!bash {start}\n!say Started one worker.",
        },
    )
    rig = TmuxRig(w, cols=140, rows=100)  # tall: later mail must not scroll the receipt away
    try:
        rig.start()
        rig.run_pepo()
        approvals = lambda: w.rows("SELECT * FROM worker_approvals")  # noqa: E731
        wait_for(approvals, what="the worker's prompt")
        rig.wait_text("↳")
        x, y = rig.find("fake · done")  # the coordinator's chat in the sidebar
        rig.click(x + 1, y)
        rig.wait_text("Allow Bash?")
        rig.wait_text("touch allowed-by-hand")
        rig.wait_text("Waiting on you: Allow Bash?")  # the dock's row ("1 needs you" is also
        screen = rig.save("worker-prompt", SHOTS)  # in the sidebar, which may be drawn first)
        assert "WORKERS  1 needs you" in screen

        time.sleep(0.6)  # a card ignores answers right after it appears (worker_approvals.GUARD_S)
        x, y = rig.find("a  Allow")
        rig.click(x + 4, y)
        wait_for(lambda: approvals()[0]["state"] == "answered", what="the answer")
        row = approvals()[0]
        assert (row["closed_by"], row["decision"]) == ("person", "allow")
        rig.wait_text("You allowed")
        rig.save("worker-receipt", SHOTS)
        wait_for(lambda: (Path(wt["path"]) / "allowed-by-hand").exists(), what="the worker's file")

        # the finished worker's own terminal says when it closes
        d = lambda: w.rows("SELECT * FROM worker_dispatches")[0]  # noqa: E731
        wait_for(lambda: d()["auto_close_at"], what="the close clock")
        x, y = rig.find("↳")
        rig.click(x + 4, y)
        rig.wait_text("closes in")
        rig.save("worker-closing", SHOTS)
        x, y = rig.find("Keep open")
        rig.click(x + 2, y)
        wait_for(lambda: d()["keep_open"] and not d()["auto_close_at"], what="kept open")
        wait_for(lambda: "closes in" not in rig.text(), what="the strip to go")
        rig.save("worker-kept", SHOTS)
        assert coord["id"]
    finally:
        rig.close()
