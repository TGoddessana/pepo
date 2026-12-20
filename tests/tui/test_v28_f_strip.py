"""Lane F: the closing strip at the top of a worker's terminal or chat, and Keep open."""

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
from pepo.tui.widgets.tabs import TabArea
from pepo.tui.widgets.terminal import TerminalView, TerminalWidget
from pepo.tui.widgets.worker_strip import WorkerStrip

DONE: dict[str, Any] = {"status": DispatchStatus.COMPLETED, "worker_state": WorkerState.SUCCEEDED}


class Clock:
    at = DEMO_NOW

    def __call__(self) -> int:
        return self.at


def make(**kw: Any) -> tuple[PepoApp, FakeClient, Crew, Clock]:
    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    fake_bots.install(client, now_ms=DEMO_NOW, bots_on=False)
    crew = Crew(DEMO_NOW, "chat-1")
    crew.add("round", terminal_id="t-round", agent_session_id="a-round", **kw)
    install(client, now_ms=DEMO_NOW, chat_id="chat-1", crew=crew)
    clock = Clock()
    app = PepoApp(client=client, now=clock, attach=FakeAttachFactory())
    return app, client, crew, clock


async def ready(app: PepoApp, pilot: Any) -> tuple[TerminalView, WorkerStrip]:
    await asyncio.wait_for(app.loaded.wait(), 5)
    await app.open_terminal("t-round")
    await pilot.pause(0.2)
    view = app.query_one(TabArea).active_view()
    assert isinstance(view, TerminalView)
    return view, view.query_one(WorkerStrip)


def text(strip: WorkerStrip) -> str:
    if not strip.has_class("-shown"):
        return ""
    return strip.query_one("#strip-text").render().plain  # type: ignore[union-attr]


async def test_it_counts_down_takes_one_row_and_leaves_the_keys_to_the_terminal():
    app, client, crew, clock = make()
    async with app.run_test(size=(120, 36)) as pilot:
        view, strip = await ready(app, pilot)
        assert text(strip) == "Closes 2 min after finishing"
        rows = view.term.size_cells[1]
        assert rows == view.size.height - 1 == view.term.size.height
        assert isinstance(app.focused, TerminalWidget)
        d = crew.set("dsp_round", auto_close_at=DEMO_NOW + 102_000, **DONE)
        await client.emit("orchestration.dispatch", {"dispatch": dump(d)})
        await pilot.pause()
        assert text(strip) == "Finished · closes in 1:42"
        assert view.term.size_cells[1] == rows  # no resize when it finishes
        clock.at += 40_000
        strip._tick()
        assert text(strip) == "Finished · closes in 1:02"
        # it works again: the time is gone until it rests
        d = crew.set("dsp_round", auto_close_at=None)
        await client.emit("orchestration.dispatch", {"dispatch": dump(d)})
        await pilot.pause()
        assert text(strip) == "Closes 2 min after finishing" and strip._timer is None


async def test_keep_open_by_click_and_the_terminal_gets_its_row_back():
    app, client, _, _ = make(auto_close_at=DEMO_NOW + 60_000, **DONE)
    async with app.run_test(size=(120, 36)) as pilot:
        view, strip = await ready(app, pilot)
        assert text(strip) == "Finished · closes in 1:00"
        await pilot.click("KeepOpen")
        await pilot.pause(0.1)
        assert ("orchestration.worker-keep-open", {"dispatch_id": "dsp_round"}) in client.calls
        assert text(strip) == "" and view.term.size_cells[1] == view.size.height
        assert isinstance(app.focused, TerminalWidget)
        sizes = app.attach.opened["t-round"].sizes  # type: ignore[union-attr]
        assert sizes[-1][1] == view.size.height


async def test_keep_open_by_the_prefix_key_and_a_refusal(monkeypatch):
    app, client, _, _ = make(auto_close_at=DEMO_NOW + 60_000, **DONE)

    def refuse(p: dict[str, Any]) -> Any:
        raise RpcError(ErrorCode.BAD_STATE, "it is closing now")

    client.handlers["orchestration.worker-keep-open"] = refuse
    async with app.run_test(size=(120, 36)) as pilot:
        _, strip = await ready(app, pilot)
        said: list[str] = []
        monkeypatch.setattr(app, "notify", lambda m, **kw: said.append(m))
        await pilot.press("ctrl+right_square_bracket", "o")
        await pilot.pause(0.1)
        assert said == ["The worker was not kept open: it is closing now"]
        assert text(strip) == "Finished · closes in 1:00"


@pytest.mark.parametrize(
    "kw",
    [
        {"keep_open": True},
        {"owns_terminal": False},
        {"supervised": False},
        {"agent": "aider"},  # a terminal agent with no status hooks (v2.12: Codex has them)
        {"closed_at": DEMO_NOW},
        dict(DONE),  # settled, and no time set: pepo does not close it
    ],
)
async def test_no_strip_for_a_worker_pepo_does_not_close(kw):
    app, _, _, _ = make(**kw)
    async with app.run_test(size=(120, 36)) as pilot:
        _, strip = await ready(app, pilot)
        assert text(strip) == ""


async def test_the_setting_and_reset_take_it_away():
    app, client, crew, _ = make()
    async with app.run_test(size=(120, 36)) as pilot:
        _, strip = await ready(app, pilot)
        await client.call("settings.update", {"worker_auto_close": False})
        await pilot.pause()
        assert text(strip) == ""
        await client.call("settings.update", {"worker_auto_close": True})
        await pilot.pause()
        assert text(strip) != ""
        d = crew.set("dsp_round", termination_reason="reset")
        await client.emit("orchestration.dispatch", {"dispatch": dump(d)})
        await pilot.pause()
        assert text(strip) == ""


async def test_a_chat_worker_has_it_under_its_header():
    app, _, crew, _ = make()
    crew.add(
        "chat",
        terminal_id=None,
        assignee_handle="chat:chat-w",
        chat_session_id="chat-w",
        auto_close_at=DEMO_NOW + 5_000,
        **DONE,
    )
    async with app.run_test(size=(120, 36)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        await app.open_view(ext.OpenView("agent-session", "chat-w"))
        await pilot.pause(0.3)
        strip = app.query_one(TabArea).active_view().query_one(WorkerStrip)  # type: ignore[union-attr]
        assert text(strip) == "Finished · closes in 0:05"
