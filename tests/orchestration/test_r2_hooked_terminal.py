"""Mail into, and answers for, a terminal agent that is not Claude (contracts v2.14, docs/10-p5.html
section 1): a real daemon, a PTY, and tools/fake-hooked-agent, which is shaped like Codex in a
terminal. Its hooks ride on its command line exactly as pepo passes them to Codex."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

import pytest

from pepo.client import AsyncClient
from pepo.contracts.rpc import RpcError
from pepo.daemon.testing import running_daemon
from pepo.orchestration.backends.hooked import shows_dialog_footer
from pepo.pty.service import typed_facts
from pepo.settings import update_settings

from .test_e2e import fast_fake, rows, screen, setup_project, wait_for  # noqa: F401
from .test_v28_d_e2e import As

STANDIN = Path(__file__).resolve().parents[2] / "tools" / "fake-hooked-agent"
REPORT = (
    "!bash pepo orchestration send --type worker_done --subject 'done'"
    " --body 'Done.' --outcome succeeded"
)


class Rig:
    def __init__(self, daemon: Any, sock: Any, client: AsyncClient, wt: dict[str, Any]):
        self.daemon, self.sock, self.client, self.wt = daemon, sock, client, wt
        self.orch = daemon.service("orchestration")

    def agent(self, sid: str) -> dict[str, Any]:
        return rows(self.daemon, "SELECT * FROM agent_sessions WHERE id=?", sid)[0]

    async def launch(self, agent: str = "codex", prompt: str | None = None) -> dict[str, Any]:
        params = {"worktree_id": self.wt["id"], "agent": agent, "mode": "terminal"}
        if prompt:
            params["prompt"] = prompt
        a = await self.client.call("agent.launch", params)
        if not prompt:
            await wait_for(lambda: self.agent(a["id"])["state"] == "done", what="its first prompt")
        return a

    def caller(self, a: dict[str, Any]) -> As:
        token = self.agent(a["id"])["caller_token"]
        return As(self.sock, f"terminal:{a['terminal_id']}", token)

    def ref(self, a: dict[str, Any]):
        return self.orch.ref_for_handle(f"terminal:{a['terminal_id']}")

    def backend(self, a: dict[str, Any]):
        return self.orch.backends.of(self.ref(a))

    def unread(self, to: str) -> list[dict[str, Any]]:
        return rows(self.daemon, "SELECT * FROM messages WHERE to_handle=? AND read=0", to)


@pytest.fixture
async def rig(tmp_path, fast_fake, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_AGENT_STEP_MS", "30")
    async with running_daemon(tmp_path) as (daemon, sock):
        update_settings(
            daemon.paths,
            {
                "worker_permission": "ask",
                "agent_cmd_overrides": {
                    "codex": f"{sys.executable} {STANDIN}",
                    "gemini": f"{sys.executable} {STANDIN}",
                },
            },
        )
        client = await AsyncClient(socket_path=sock, client="tui").connect()
        try:
            wt = await setup_project(client, tmp_path)
            yield Rig(daemon, sock, client, wt)
        finally:
            await client.close()


def test_what_counts_as_a_person_typing():
    at, pending = typed_facts(None, b"fix th")
    assert pending and at <= time.monotonic()
    assert typed_facts((0.0, True), b"\r")[1] is False
    assert typed_facts((0.0, True), b"\x03")[1] is False
    assert (
        typed_facts((0.0, False), b"\x1b[A\x1b[I\x1b[<0;10;10M")[1] is False
    )  # arrows, focus, mouse
    assert typed_facts((0.0, False), b"\x1b[200~pasted text\x1b[201~")[1] is True
    assert shows_dialog_footer(
        ["Allow command?", "  rm x", "Press enter to confirm or esc to cancel"]
    )
    assert shows_dialog_footer(["Overwrite? (y/n)"]) and not shows_dialog_footer(["> ", "working"])


async def test_mail_is_typed_into_a_resting_codex_terminal(rig):
    a = await rig.launch()
    handle = f"terminal:{a['terminal_id']}"
    assert rig.backend(a).name == "hooked-terminal" and rig.backend(a).hold(rig.ref(a)) is None
    res = await rig.client.call(
        "orchestration.send", {"to": handle, "subject": "Plan changed", "body": "Use the new API."}
    )
    assert not res.get("warnings")
    await wait_for(lambda: "Use the new API." in screen(rig.daemon, a["terminal_id"]), what="mail")
    text = screen(rig.daemon, a["terminal_id"])
    assert "mail: You have 1 orchestration message" in text
    await wait_for(lambda: not rig.unread(handle), what="the mail read")
    await wait_for(lambda: rig.agent(a["id"])["state"] == "done", what="rest")


async def test_the_persons_unsent_text_holds_the_mail(rig):
    a = await rig.launch()
    handle = f"terminal:{a['terminal_id']}"
    pty = rig.daemon.service("pty")
    # a person attached to the terminal typed and did not press Enter
    pty._typed[a["terminal_id"]] = typed_facts(None, b"my own half sentence")
    assert rig.backend(a).hold(rig.ref(a)).kind == "draft"
    res = await rig.client.call("orchestration.send", {"to": handle, "subject": "s", "body": "b1"})
    assert any("typed" in w or "draft" in w or "unsent" in w for w in res.get("warnings") or [])
    assert "mail:" not in screen(rig.daemon, a["terminal_id"]) and rig.unread(handle)
    # they send it: the turn runs, and the mail follows
    await rig.client.call("terminal.send", {"terminal_id": a["terminal_id"], "text": "hello\r"})
    pty._typed[a["terminal_id"]] = typed_facts(pty._typed[a["terminal_id"]], b"\r")
    pty._typed[a["terminal_id"]] = (time.monotonic() - 5, False)
    await wait_for(lambda: not rig.unread(handle), what="the held mail", timeout=20)
    assert "mail: You have 1 orchestration message" in screen(rig.daemon, a["terminal_id"])


async def test_mail_reaches_a_working_agent_and_esc_stops_its_turn(rig):
    a = await rig.launch(prompt="!work 30")
    handle = f"terminal:{a['terminal_id']}"
    await wait_for(lambda: rig.agent(a["id"])["state"] == "working", what="work")
    await rig.client.call("orchestration.send", {"to": handle, "subject": "s", "body": "mid turn"})
    # typed while it works; the stand-in queues it like Codex and runs it after the turn
    await wait_for(
        lambda: "You have 1 orchestration message" in screen(rig.daemon, a["terminal_id"]),
        what="the line typed mid-turn",
    )
    assert rig.backend(a).hold(rig.ref(a)).kind == "unread"  # no second line over the first
    # Esc is not pressed over a line queued in the turn: it would hand the line back
    assert await rig.backend(a).interrupt(rig.ref(a)) == "unavailable"


async def test_interrupt_presses_esc_once(rig):
    a = await rig.launch(prompt="!work 30")
    handle = f"terminal:{a['terminal_id']}"
    await wait_for(lambda: rig.agent(a["id"])["state"] == "working", what="work")
    backend, ref = rig.backend(a), rig.ref(a)
    assert await backend.interrupt(ref) == "requested"
    assert await backend.interrupt(ref) == "unavailable"  # once per turn
    await wait_for(lambda: "interrupted" in screen(rig.daemon, a["terminal_id"]), what="the stop")
    await wait_for(lambda: rig.agent(a["id"])["state"] == "done", what="rest")
    await rig.client.call("orchestration.send", {"to": handle, "subject": "s", "body": "read me"})
    await wait_for(lambda: "read me" in screen(rig.daemon, a["terminal_id"]), what="the mail")


async def test_an_agent_that_does_not_report_its_prompts_gets_mail_only_at_rest(rig, monkeypatch):
    spec_dir = rig.daemon.paths.agent_home / ".gemini"
    spec_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "settings.json").write_text("{}")
    # Gemini's hooks are in its settings file; this stand-in takes them on its command line, so
    # the row is moved by hand here: what is under test is the rule, not the transport
    a = await rig.client.call(
        "agent.launch", {"worktree_id": rig.wt["id"], "agent": "gemini", "mode": "terminal"}
    )
    ref = rig.orch.ref_for_handle(f"terminal:{a['terminal_id']}")
    assert rig.orch.backends.of(ref).name == "unobserved"  # hooks not installed: not read
    await rig.client.call("agent.hooks.install", {"agent": "gemini"})
    backend = rig.orch.backends.of(ref)
    assert backend.name == "hooked-terminal"
    conn = rig.daemon.store.conn
    conn.execute("UPDATE agent_sessions SET state='working' WHERE id=?", (a["id"],))
    assert backend.hold(ref).kind == "unverified"
    assert await backend.interrupt(ref) == "unavailable"
    conn.execute("UPDATE agent_sessions SET state='done' WHERE id=?", (a["id"],))
    assert backend.hold(ref) is None


async def test_a_supervised_codex_workers_prompt_is_answered_through_its_hook(rig):
    coord = await rig.launch()
    as_coord = rig.caller(coord)
    res = await as_coord.call(
        "orchestration.worker-start",
        {
            "spec": f"!perm touch made.txt\n{REPORT}",
            "agent": "codex",
            "mode": "terminal",
            "worktree_name": "lobster",
        },
    )
    did = res["dispatch"]["id"]
    w = rig.agent(res["agent_session_id"])
    sql = "SELECT * FROM worker_approvals WHERE dispatch_id=? ORDER BY created_at, rowid"
    a = (await wait_for(lambda: rows(rig.daemon, sql, did), what="the prompt"))[0]
    assert a["tool"] == "Bash" and a["detail"] == "touch made.txt"
    await wait_for(lambda: rig.agent(w["id"])["state"] == "waiting", what="waiting")
    # Codex asks its hooks first: nothing is on its screen to answer
    assert "Press enter to confirm" not in screen(rig.daemon, w["terminal_id"])
    params = {"dispatch_id": did, "approval_id": a["id"], "reason": "Only build."}
    with pytest.raises(RpcError, match="Only a person can allow"):
        await as_coord.call("orchestration.approve", params)
    denied = await as_coord.call("orchestration.deny", params)
    assert denied["approval"]["closed_by"] == "coordinator"
    await wait_for(
        lambda: "denied: Only build." in screen(rig.daemon, w["terminal_id"]), what="the reason"
    )
    await wait_for(lambda: rig.orch.get_dispatch(did).status == "completed", what="worker_done")
    wt = rig.daemon.service("workspace").get_worktree(w["worktree_id"])
    assert not (Path(wt.path) / "made.txt").exists()


async def test_a_person_allows_a_codex_workers_prompt(rig):
    coord = await rig.launch()
    res = await rig.caller(coord).call(
        "orchestration.worker-start",
        {
            "spec": f"!perm touch made.txt\n{REPORT}",
            "agent": "codex",
            "mode": "terminal",
            "worktree_name": "lobster",
        },
    )
    did = res["dispatch"]["id"]
    sql = "SELECT * FROM worker_approvals WHERE dispatch_id=? ORDER BY created_at, rowid"
    a = (await wait_for(lambda: rows(rig.daemon, sql, did), what="the prompt"))[0]
    got = await rig.client.call(
        "orchestration.approval-decide", {"approval_id": a["id"], "decision": "allow"}
    )
    assert got["approval"]["closed_by"] == "person"
    await wait_for(lambda: rig.orch.get_dispatch(did).status == "completed", what="worker_done")
    wt = rig.daemon.service("workspace").get_worktree(res["dispatch"]["worktree_id"])
    assert (Path(wt.path) / "made.txt").exists()


async def test_a_codex_terminal_that_nobody_supervises_shows_its_own_prompt(rig):
    a = await rig.launch(prompt="!perm touch mine.txt")
    await wait_for(
        lambda: "Press enter to confirm" in screen(rig.daemon, a["terminal_id"]), what="its dialog"
    )
    assert rig.agent(a["id"])["state"] == "waiting"
    ref = rig.ref(a)
    assert rig.backend(a).hold(ref).kind == "prompt"  # no line is typed into a dialog
