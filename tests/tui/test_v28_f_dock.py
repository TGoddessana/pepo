"""Lane F: the worker dock and the workers' permission prompts in a coordinator's chat."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from pepo.contracts.rpc import ErrorCode, RpcError, dump
from pepo.contracts.status import DispatchStatus, WorkerState
from pepo.tui import ext, fake_bots
from pepo.tui.app import PepoApp
from pepo.tui.fake_client import DEMO_NOW, FakeAttachFactory, FakeClient, demo_data
from pepo.tui.fake_workers import Crew, install
from pepo.tui.widgets import worker_approvals, worker_dock
from pepo.tui.widgets.chat_view import ChatView, WorkerReceipt
from pepo.tui.widgets.worker_approvals import ApprovalStack
from pepo.tui.widgets.worker_dock import DockRows, WorkerDock
from tests.waiting import patience

CHAT = "chat-1"
M = 60_000


@pytest.fixture(autouse=True)
def _no_guard(monkeypatch):
    monkeypatch.setattr(worker_approvals, "GUARD_S", 0.0)
    monkeypatch.setattr(worker_dock, "SETTLE_S", 0.0)


def make(crew: Crew | None = None) -> tuple[PepoApp, FakeClient, Crew]:
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    fake_bots.install(client, now_ms=DEMO_NOW, bots_on=False)
    crew = install(client, now_ms=DEMO_NOW, chat_id=CHAT, crew=crew)
    app = PepoApp(client=client, now=lambda: DEMO_NOW, attach=FakeAttachFactory())
    return app, client, crew


async def settle(pilot: Any, check: Any) -> None:
    for _ in patience():
        await pilot.pause(0.03)
        if check():
            return
    raise AssertionError("not reached")


async def opened(app: PepoApp, pilot: Any) -> WorkerDock:
    await asyncio.wait_for(app.loaded.wait(), 5)
    await app.open_view(ext.OpenView("agent-session", CHAT, title="chat"))
    await settle(pilot, lambda: app.query(ChatView) and app.query_one(ChatView).loaded)
    await settle(
        pilot,
        lambda: app.query_one(WorkerDock).dispatches or not app.query_one(WorkerDock)._loading,
    )
    await pilot.pause(0.1)
    return app.query_one(WorkerDock)


def shown(dock: WorkerDock) -> list[str]:
    lines = dock.query_one(DockRows).lines
    return [" ".join((a.plain + " " + b.plain).split()) for a, b in lines]


def head(dock: WorkerDock) -> str:
    return dock.query_one("#dock-label").render().plain  # type: ignore[union-attr]


async def test_rows_counts_and_states():
    app, _, _ = make()
    async with app.run_test(size=(130, 40)) as pilot:
        dock = await opened(app, pilot)
        assert head(dock) == "WORKERS  2 running · 1 needs you · 1 failed"
        assert shown(dock) == [
            "? wk-payment Waiting on you: Stripe or Toss? 1m open",
            "✗ wk-search Failed: no access to the repo 9m clear",
            "● wk-login claude · adding the form 4m stop",
            "○ wk-docs codex · Status unavailable 6m stop",
        ]


async def test_clear_hides_the_failure_for_good_and_changes_nothing_else():
    app, client, _ = make()
    async with app.run_test(size=(130, 40)) as pilot:
        dock = await opened(app, pilot)
        rows = dock.query_one(DockRows)
        rows.focus()
        await pilot.press("down", "c")
        await settle(pilot, lambda: len(shown(dock)) == 3)
        await settle(pilot, lambda: dock.layout_key in client.layouts)
        assert "orchestration.worker-stop" not in client.methods_called()
        assert "orchestration.worker-release" not in client.methods_called()
        assert client.layouts[dock.layout_key].value.visible["cleared:dsp_search:failed"] is False
    # another window (or the same one after a restart) keeps it cleared
    app2 = PepoApp(client=client, now=lambda: DEMO_NOW, attach=FakeAttachFactory())
    async with app2.run_test(size=(130, 40)) as pilot:
        dock = await opened(app2, pilot)
        assert "wk-search" not in " ".join(shown(dock)) and "failed" not in head(dock)


async def test_a_clear_the_daemon_refuses_comes_back():
    app, client, _ = make()
    async with app.run_test(size=(130, 40)) as pilot:
        dock = await opened(app, pilot)
        real = client.handlers["layout.set"]

        def refuse(p: dict[str, Any]) -> Any:
            if p["key"].startswith("worker-dock:"):
                raise RpcError(ErrorCode.BAD_STATE, "disk full")
            return real(p)

        client.handlers["layout.set"] = refuse
        await dock.clear(["dsp_search"])
        await pilot.pause()
        assert len(shown(dock)) == 4


async def test_stop_one_by_key_and_by_click():
    app, client, _ = make()
    async with app.run_test(size=(130, 40)) as pilot:
        dock = await opened(app, pilot)
        rows = dock.query_one(DockRows)
        rows.focus()
        await pilot.press("down", "down", "s")
        stop = ("orchestration.worker-stop", {"dispatch_id": "dsp_login"})
        await settle(pilot, lambda: stop in client.calls and len(shown(dock)) == 3)
        # the action word of wk-docs (now the last row), then its name
        y = [r.id for r in rows.rows].index("dsp_docs")
        await pilot.click(DockRows, offset=(rows.size.width - 2, y))
        stop = ("orchestration.worker-stop", {"dispatch_id": "dsp_docs"})
        await settle(pilot, lambda: stop in client.calls)
        assert [c for c in client.calls if c[0].endswith("worker-stop")][2:] == []


async def test_stop_all_stops_every_worker_that_works_and_no_other():
    app, client, _ = make()
    async with app.run_test(size=(130, 40)) as pilot:
        dock = await opened(app, pilot)
        await pilot.click("#dock-stop-all")
        await settle(pilot, lambda: len(shown(dock)) == 1)
        stopped = {p["dispatch_id"] for m, p in client.calls if m.endswith("worker-stop")}
        assert stopped == {"dsp_login", "dsp_docs", "dsp_payment"}
        assert head(dock) == "WORKERS  1 failed"
        assert not dock.query_one("#dock-stop-all").has_class("-shown")


async def test_open_shows_the_worker_or_says_it_is_gone(monkeypatch):
    crew = Crew(DEMO_NOW, CHAT)
    crew.add("round", agent_session_id="a-round", terminal_id="t-round")
    crew.add("chatty", minutes=9, terminal_id=None, chat_session_id="chat-w", worktree_id=None)
    app, client, crew = make(crew)
    async with app.run_test(size=(130, 40)) as pilot:
        dock = await opened(app, pilot)
        dock.query_one(DockRows).focus()
        await pilot.press("enter")
        await settle(pilot, lambda: app.state.layout_value.active_group == "wt-round")
        await dock.open_worker("dsp_chatty")
        assert app.state.layout_value.active_group == "agent-session:chat-w"
        client.terminals.clear()
        said: list[str] = []
        monkeypatch.setattr(app, "notify", lambda m, **kw: said.append(m))
        await dock.open_worker("dsp_round")
        assert said == ["wk-round: This terminal has exited."]


async def test_keyboard_reaches_the_rows_and_esc_goes_back_without_interrupting():
    app, client, _ = make()
    async with app.run_test(size=(130, 40)) as pilot:
        dock = await opened(app, pilot)
        app.query_one("#chat-input").focus()
        await pilot.press("shift+tab")
        assert app.focused is dock.query_one(DockRows)
        assert ("s", "stop") in app._hints()
        await pilot.press("escape")
        assert app.focused is app.query_one("#chat-input")
        assert "chat.interrupt" not in client.methods_called()


async def test_pushes_move_rows_and_a_push_during_a_load_wins():
    app, client, crew = make()
    async with app.run_test(size=(130, 40)) as pilot:
        dock = await opened(app, pilot)
        before = len(client.calls)
        for i in range(20):  # another chat's workers: no reload for each of them
            d = crew.views["dsp_login"].dispatch.model_copy(
                update={"id": f"x{i}", "creator_handle": "terminal:other"}
            )
            await client.emit("orchestration.dispatch", {"dispatch": dump(d)})
        await pilot.pause(0.1)
        assert [m for m, _ in client.calls[before:] if m.endswith("worker-list")] == []
        # a bot chat's handle cannot be told apart: asked once, not per push
        for i in range(5):
            d = d.model_copy(update={"id": f"y{i}", "creator_handle": "bot-chat:bc-9"})
            await client.emit("orchestration.dispatch", {"dispatch": dump(d)})
            await pilot.pause(0.05)
        assert len([m for m, _ in client.calls[before:] if m.endswith("worker-list")]) == 1

        gate = asyncio.Event()
        real = client.handlers["orchestration.worker-list"]

        async def slow(p: dict[str, Any]) -> Any:
            old = real(p)  # made before the push below
            await gate.wait()
            return old

        client.handlers["orchestration.worker-list"] = slow
        dock.reload()
        await pilot.pause(0.05)
        done = crew.views["dsp_login"].dispatch.model_copy(
            update={"status": DispatchStatus.COMPLETED, "worker_state": WorkerState.SUCCEEDED}
        )
        await client.emit("orchestration.dispatch", {"dispatch": dump(done)})
        gate.set()
        await settle(pilot, lambda: not dock._loading)
        assert "wk-login" not in " ".join(shown(dock))


async def test_the_order_is_held_under_the_cursor():
    app, client, crew = make()
    async with app.run_test(size=(130, 40)) as pilot:
        dock = await opened(app, pilot)
        rows = dock.query_one(DockRows)
        rows.focus()
        await pilot.pause()
        was = [r.id for r in rows.rows]
        await crew.ask(client, "dsp_login", "Bash", "ls")
        await pilot.pause()
        assert [r.id for r in rows.rows] == was
        app.query_one("#chat-input").focus()
        await pilot.pause()
        assert [r.id for r in rows.rows][0] == "dsp_login"


async def test_reset_drops_the_row_and_its_prompt():
    app, client, crew = make()
    async with app.run_test(size=(130, 40)) as pilot:
        dock = await opened(app, pilot)
        await crew.ask(client, "dsp_login", "Bash", "ls")
        await pilot.pause()
        assert dock.has_class("-has-prompts")
        for did in list(crew.views):
            d = crew.views.pop(did).dispatch.model_copy(update={"termination_reason": "reset"})
            await client.emit("orchestration.dispatch", {"dispatch": dump(d)})
        await pilot.pause()
        assert shown(dock) == [] and not dock.has_class("-has-prompts")
        assert not dock.has_class("-has-workers")


# ---------------------------------------------------------------------------------- prompts


def text_of(stack: ApprovalStack, wid: str) -> str:
    return stack.query_one(wid).render().plain  # type: ignore[union-attr]


async def test_a_prompt_takes_no_focus_and_allow_leaves_a_receipt():
    app, client, crew = make()
    async with app.run_test(size=(130, 40)) as pilot:
        dock = await opened(app, pilot)
        inp = app.query_one("#chat-input")
        inp.focus()
        await pilot.press("h", "i")
        a = await crew.ask(client, "dsp_login", "Bash", "[red]rm[/red]\n\x1b[2J ls\nthird")
        await pilot.press("a", "d")  # still typing: letters, not answers
        assert inp.value == "hiad" and app.focused is inp  # type: ignore[attr-defined]
        stack = dock.query_one(ApprovalStack)
        assert text_of(stack, "#ap-who") == "? wk-login · Waiting on you"
        assert text_of(stack, "#ap-detail") == "[red]rm[/red]\n[2J ls (+1 more)"
        assert shown(dock)[0] == "? wk-login Waiting on you: Allow Bash? 1m open"
        stack.focus()
        await pilot.press("a")
        call = ("orchestration.approval-decide", {"approval_id": a.id, "decision": "allow"})
        await settle(pilot, lambda: call in client.calls and not dock.has_class("-has-prompts"))
        await settle(pilot, lambda: len(app.query(WorkerReceipt)) == 1)
        assert app.query_one(WorkerReceipt).text.plain == "✓ You allowed Bash for wk-login"
        assert app.focused is inp


async def test_a_late_answer_shows_the_daemons_error_and_how_it_closed(monkeypatch):
    app, client, crew = make()
    async with app.run_test(size=(130, 40)) as pilot:
        dock = await opened(app, pilot)
        a = await crew.ask(client, "dsp_login", "Bash", "ls")
        await pilot.pause()
        crew.close(a.id, "coordinator", "deny", outcome_reason="no", reason_delivered=True)
        said: list[str] = []
        monkeypatch.setattr(app, "notify", lambda m, **kw: said.append(m))
        await pilot.click("#ap-deny")
        await settle(pilot, lambda: len(app.query(WorkerReceipt)) == 1)
        assert said == ["wk-login: this prompt is already closed"]
        params = [p for m, p in client.calls if m.endswith("approval-decide")]
        assert params == [
            {"approval_id": a.id, "decision": "deny", "reason": "Denied by the owner."}
        ]
        assert "Coordinator denied Bash" in app.query_one(WorkerReceipt).text.plain
        assert not dock.has_class("-has-prompts")


async def test_the_card_you_read_stays_and_no_key_answers_the_one_that_replaced_it(monkeypatch):
    app, client, crew = make()
    async with app.run_test(size=(130, 40)) as pilot:
        dock = await opened(app, pilot)
        one = await crew.ask(client, "dsp_login", "Bash", "ls", at=DEMO_NOW - 2 * M)
        await crew.ask(client, "dsp_docs", "Write", "x", at=DEMO_NOW - M)  # newer: only counted
        await pilot.pause()
        stack = dock.query_one(ApprovalStack)
        assert stack.current == one.id and text_of(stack, "#ap-more") == "1 more waiting on you"
        monkeypatch.setattr(worker_approvals, "GUARD_S", 60.0)
        stack._changed_at = -100.0
        stack.focus()
        await pilot.press("a")
        await settle(pilot, lambda: stack.current != one.id)
        await pilot.press("a")
        await pilot.pause(0.1)
        assert [p["approval_id"] for m, p in client.calls if m.endswith("approval-decide")] == [
            one.id
        ]


async def test_a_prompt_only_the_terminal_can_answer_offers_to_open_it():
    app, client, crew = make()
    async with app.run_test(size=(130, 40)) as pilot:
        dock = await opened(app, pilot)
        a = await crew.ask(client, "dsp_login", "Bash", "ls")
        closed = crew.close(a.id, "terminal-only", None)
        await client.emit("orchestration.approval", {"approval": dump(closed)})
        await pilot.pause()
        stack = dock.query_one(ApprovalStack)
        assert "waits in its terminal" in text_of(stack, "#ap-terminal")
        assert not stack.has_class("-card") and not app.query(WorkerReceipt)


async def test_a_command_cut_short_always_says_so():
    app, client, crew = make()
    async with app.run_test(size=(80, 40)) as pilot:
        dock = await opened(app, pilot)
        long = "echo " + " ".join(["averyveryverylongargument"] * 12) + " && rm -rf ~"
        await crew.ask(client, "dsp_login", "Bash", long)
        await pilot.pause(0.1)
        shown_ = dock.query_one("#ap-detail")
        lines = text_of(dock.query_one(ApprovalStack), "#ap-detail").split("\n")
        assert len(lines) == 2 == shown_.size.height and lines[1].endswith("...")
        assert max(len(x) for x in lines) <= shown_.content_size.width
        assert "".join(lines).startswith(long[:60])


async def test_what_only_the_terminal_may_allow_offers_deny_and_open():
    app, client, crew = make()
    async with app.run_test(size=(130, 40)) as pilot:
        dock = await opened(app, pilot)
        await crew.ask(client, "dsp_login", "Bash", "rm -rf /", person_only=True)
        await pilot.pause()
        stack = dock.query_one(ApprovalStack)
        assert [w.action for w in stack.query("KeyAct.-shown")] == ["deny", "open_worker"]  # type: ignore[attr-defined]
        stack.focus()
        await pilot.press("a")
        await pilot.pause(0.05)
        assert "orchestration.approval-decide" not in client.methods_called()


async def test_a_worker_another_coordinator_took_over_leaves():
    app, client, crew = make()
    async with app.run_test(size=(130, 40)) as pilot:
        dock = await opened(app, pilot)
        d = crew.views.pop("dsp_login").dispatch.model_copy(update={"creator_handle": "chat:x"})
        await client.emit("orchestration.dispatch", {"dispatch": dump(d)})
        await settle(pilot, lambda: not dock._loading)
        assert "wk-login" not in " ".join(shown(dock))


async def test_low_window_keeps_the_input_on_screen_and_unfolds_on_focus():
    app, client, crew = make()
    async with app.run_test(size=(80, 24)) as pilot:
        dock = await opened(app, pilot)
        await crew.ask(client, "dsp_login", "Bash", "ls")
        await pilot.pause(0.1)
        stack = dock.query_one(ApprovalStack)
        assert stack.has_class("-folded") and stack.size.height == 1
        assert app.query_one("#chat-input-meta").region.bottom <= 24
        stack.focus()
        await pilot.pause(0.1)
        assert not stack.has_class("-folded") and stack.size.height == 4
        assert app.query_one("#chat-input-meta").region.bottom <= 24
