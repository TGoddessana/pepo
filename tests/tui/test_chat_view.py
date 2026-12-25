"""Lane E ChatView (agent-session / bot-chat views): model folding, cards, input, live events,
and snapshots of a conversation with a folded tool call, an open permission card and an open
question card. Hosted in ViewApp (the tmux center pane host) with FakeClient.

Update snapshots after an intended change:
  uv run pytest tests/tui/test_chat_view.py --snapshot-update
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest
from textual.widgets import Input, Static

from pepo.tui import ext
from pepo.tui.fake_client import DEMO_NOW, FakeClient
from pepo.tui.plugins import chat as chat_plugin
from pepo.tui.widgets.chat_cards import PermissionCard, QuestionCard
from pepo.tui.widgets.chat_model import ChatModel
from pepo.tui.widgets.chat_view import BlockView, ChatView
from tests.tui.view_host import ViewApp
from tests.waiting import patience

CID = "chat_demo1"
MIN = 60_000


def ev(seq: int, kind: str, data: dict[str, Any] | None = None, ago_min: float = 0) -> dict:
    return {
        "chat_id": CID,
        "seq": seq,
        "kind": kind,
        "data": data or {},
        "at": int(DEMO_NOW - ago_min * MIN),
    }


def chat_row(**kw: Any) -> dict[str, Any]:
    row = {
        "id": CID,
        "agent": "claude",
        "cwd": "/Users/me/pepo/workspaces/acme-web/fix-rounding",
        "title": None,
        "model": "sonnet",
        "permission_mode": "default",
        "provider_session_id": "sid",
        "status": "done",
        "owner": "user",
        "created_at": DEMO_NOW - 10 * MIN,
        "updated_at": DEMO_NOW,
    }
    row.update(kw)
    return row


def conversation() -> list[dict[str, Any]]:
    return [
        ev(1, "user_message", {"text": "Checkout totals are off by one cent on 0.005."}, 9),
        ev(2, "turn_started", {}, 9),
        ev(3, "thinking", {"text": "Rounding mode is probably banker's."}, 9),
        ev(4, "assistant_text", {"text": "I'll reproduce it first, then fix the rounding."}, 9),
        ev(5, "tool_use", {"tool_use_id": "t1", "name": "Read", "summary": "src/cart/total.ts"}, 9),
        ev(6, "tool_result", {"tool_use_id": "t1", "is_error": False, "text": "export ..."}, 9),
        ev(7, "tool_use", {"tool_use_id": "t2", "name": "Bash", "summary": "pnpm vitest cart"}, 8),
        ev(8, "tool_result", {"tool_use_id": "t2", "is_error": False, "text": "42 passed"}, 8),
        ev(9, "tool_use", {"tool_use_id": "t3", "name": "Grep", "summary": "toFixed"}, 8),
        ev(10, "tool_result", {"tool_use_id": "t3", "is_error": False, "text": "2 files"}, 8),
        ev(
            11,
            "assistant_text",
            {
                "text": "Found it: total.ts rounds with toFixed, which rounds half to even on "
                "binary floats. I switched it to a half-up helper and added a test for 0.005."
            },
            7,
        ),
        ev(12, "turn_finished", {"outcome": "success", "duration_ms": 72_000}, 7),
    ]


def permission_tail() -> list[dict[str, Any]]:
    return [
        ev(13, "user_message", {"text": "Now migrate the test database and rerun."}, 2),
        ev(14, "turn_started", {}, 2),
        ev(15, "tool_use", {"tool_use_id": "t4", "name": "Bash", "summary": "pnpm db:migrate"}, 1),
        ev(
            16,
            "permission_request",
            {
                "request_id": "t4",
                "tool_name": "Bash",
                "input": {"command": "pnpm db:migrate --env test"},
                "summary": "pnpm db:migrate --env test",
                "description": "Apply migrations to the test database",
                "suggestions": [{"type": "addRules", "destination": "localSettings"}],
            },
            1,
        ),
    ]


def question_tail() -> list[dict[str, Any]]:
    return [
        ev(13, "user_message", {"text": "Ship it as a hotfix."}, 2),
        ev(14, "turn_started", {}, 2),
        ev(15, "tool_use", {"tool_use_id": "t5", "name": "AskUserQuestion", "summary": "?"}, 1),
        ev(
            16,
            "question",
            {
                "request_id": "t5",
                "questions": [
                    {
                        "text": "Which branch should the hotfix target?",
                        "header": "Branch",
                        "options": [
                            {
                                "label": "release/2.3",
                                "description": "only the affected production line",
                                "recommended": True,
                            },
                            {"label": "main", "description": "needs the pricing code reverted"},
                            {"label": "both", "description": "two PRs, cherry-pick"},
                        ],
                        "multi": False,
                    }
                ],
            },
            1,
        ),
    ]


class Recorder:
    def __init__(self, events: list[dict[str, Any]], **chat_kw: Any) -> None:
        self.client = FakeClient(now_ms=DEMO_NOW)
        self.events = events
        self.chat = chat_row(**chat_kw)
        self.client.handlers["chat.history"] = lambda p: {"chat": self.chat, "events": self.events}
        for m in ("chat.send", "chat.interrupt", "chat.permission.respond", "chat.question.answer"):
            self.client.handlers[m] = lambda p: {"ok": True}

    def calls(self, method: str) -> list[dict[str, Any]]:
        return [p for m, p in self.client.calls if m == method]


@pytest.fixture(autouse=True)
def plugin():
    ext.reset_for_tests()
    ext.REGISTRY.loaded = True  # only lane E's plugin
    chat_plugin.register()
    yield
    ext.reset_for_tests()


@pytest.fixture(autouse=True)
def _utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def make_app(rec: Recorder, kind: str = "agent-session") -> ViewApp:
    return ViewApp(kind, CID, client=rec.client, layout_key="main", now=lambda: DEMO_NOW)


async def loaded(pilot) -> ChatView:
    for _ in patience():
        await pilot.pause()
        views = pilot.app.query(ChatView)
        if views and views.first().loaded:
            await pilot.pause()
            return views.first()
    raise AssertionError("chat view did not load")


def plain(view: ChatView) -> list[str]:
    return [str(w.render()) for w in view.query(BlockView)]


# ---------------------------------------------------------------------- model


def test_model_folds_tools_and_tracks_requests():
    m = ChatModel("scout")
    for e in conversation() + permission_tail():
        m.apply(e)
    kinds = [b.kind for b in m.blocks]
    assert kinds == [
        "speaker", "text", "speaker", "thinking", "text", "tools", "text", "note",
        "speaker", "text", "speaker", "tools", "request",
    ]  # fmt: skip
    tools = m.blocks[5]
    assert [c.name for c in tools.calls] == ["Read", "Bash", "Grep"]
    assert m.oldest_open().request_id == "t4"
    # history and pushes overlap: an old seq is ignored
    assert m.apply(ev(3, "thinking", {"text": "dup"})) == ([], [])
    added, changed = m.apply(
        ev(17, "permission_resolved", {"request_id": "t4", "decision": "deny", "message": "no"})
    )
    assert added == [] and changed[0].text == "Bash pnpm db:migrate --env test · denied: no"
    assert m.oldest_open() is None


def test_model_strings_go_through_i18n(monkeypatch):
    from pepo.tui.widgets import chat_model

    monkeypatch.setattr(chat_model, "t", lambda key, **kw: f"<{key}>")
    m = ChatModel("scout")
    for e in conversation() + permission_tail():
        m.apply(e)
    m.apply(ev(17, "permission_resolved", {"request_id": "t4", "decision": "allow_once"}))
    m.apply(ev(18, "turn_finished", {"outcome": "cancellation"}))
    m.apply(ev(19, "turn_finished", {"outcome": "failure"}))
    texts = [b.text for b in m.blocks]
    assert texts[0] == "<chat.you>"
    assert "<chat.worked>" in texts and "<chat.turn_interrupted>" in texts
    assert "<chat.turn_failed>" in texts
    assert texts[12].endswith("· <chat.decision.allow_once>")


def test_model_shows_the_automation_results_a_message_carried():
    m = ChatModel("scout")
    m.apply(ev(1, "system", {"text": 'Result of "standup":\n\nall green', "via": "automation"}))
    m.apply(ev(2, "user_message", {"text": "morning", "author": "owner"}))
    added, _ = m.apply(ev(3, "turn_started", {"notes_through": 1, "automation_results": 1}))
    assert [(b.kind, b.text) for b in added] == [("note", "Sent with 1 automation result")]
    added, _ = m.apply(ev(4, "turn_started", {"notes_through": 3, "automation_results": 3}))
    assert added[0].text == "Sent with 3 automation results"
    assert m.apply(ev(5, "turn_started", {}))[0] == []


# ---------------------------------------------------------------------- view


async def test_history_renders_and_tool_calls_fold():
    rec = Recorder(conversation())
    app = make_app(rec)
    async with app.run_test(size=(100, 32)) as pilot:
        view = await loaded(pilot)
        lines = plain(view)
        assert "you" in lines[0] and "12:32" in lines[0]
        assert "▸ 3 tool calls · Read, Bash, Grep" in lines
        assert "› thinking" in lines
        assert lines[-1] == "worked 1m 12s"
        assert "fix-rounding" in str(view.query_one("#chat-title", Static).render())
        assert "done" in str(view.query_one("#chat-status", Static).render())
        assert "ask for approval" in str(view.query_one("#chat-input-meta", Static).render())
        tools = next(w for w in view.query(BlockView) if w.block.kind == "tools")
        await pilot.click(tools)
        await pilot.pause()
        assert "› 42 passed" in str(tools.render())
        await pilot.press("ctrl+o")  # expand all, thinking too
        await pilot.pause()
        thinking = next(w for w in view.query(BlockView) if w.block.kind == "thinking")
        assert "banker" in str(thinking.render())


async def test_long_tool_and_request_lines_wrap_under_their_text():
    """Hands-on check: `▸ Bash  pepo agent list; ... | head -80  running` wrapped with its rest
    at the block's left edge. The rest of a tool, call, result or card line starts under its
    text, after the `▸ ` / `! ` lead."""
    from textual.geometry import Region

    cmd = "pepo agent list; echo ---; pepo skills get pepo-orchestration | head -80"
    tail = [
        ev(13, "user_message", {"text": "go"}, 2),
        ev(14, "turn_started", {}, 2),
        ev(15, "tool_use", {"tool_use_id": "t9", "name": "Bash", "summary": cmd}, 1),
        ev(16, "permission_request",
           {"request_id": "t9", "tool_name": "Bash", "input": {"command": cmd}, "summary": cmd},
           1),
    ]  # fmt: skip
    rec = Recorder(conversation() + tail)
    app = make_app(rec)
    async with app.run_test(size=(60, 40)) as pilot:
        view = await loaded(pilot)
        blocks = [w for w in view.query(BlockView) if w.block.kind in ("tools", "request")]
        tool, req = blocks[-2], blocks[-1]
        await pilot.click(blocks[0])  # one expanded block too: its call lines hang as well
        await pilot.pause()
        for w, lead in ((tool, "▸ Bash"), (req, "! Bash"), (blocks[0], "› 3 tool calls")):
            rows = [s.text.rstrip() for s in w.render_lines(Region(0, 0, *w.size))]
            assert len(rows) > 1 and rows[0].startswith(f"  {lead}"), rows
            for r in rows[1:]:
                if w is blocks[0]:  # `  ● Read(...)`, `    └ ...` and their own rests
                    assert r.startswith("    "), rows
                else:
                    assert r.startswith("    ") and r[4] != " ", rows
        wrapped = " ".join(s.text.strip() for s in tool.render_lines(Region(0, 0, *tool.size)))
        assert " ".join(wrapped.split()) == f"▸ Bash {cmd} running"  # nothing lost


async def test_send_interrupt_and_live_events():
    rec = Recorder(conversation())
    app = make_app(rec)
    async with app.run_test(size=(100, 32)) as pilot:
        view = await loaded(pilot)
        view.query_one("#chat-input", Input).focus()
        await pilot.press(*"hello", "enter")
        await pilot.pause()
        assert rec.calls("chat.send") == [{"chat_id": CID, "text": "hello"}]
        await app._on_event(
            "chat.event",
            1,
            {"event": ev(13, "user_message", {"text": "hello"}), "chat_status": "done"},
        )
        await app._on_event(
            "chat.event",
            2,
            {"event": ev(14, "status", {"status": "working"}), "chat_status": "working"},
        )
        await app._on_event("chat.event", 3, {"event": ev(15, "assistant_text", {"text": "on it"})})
        # another chat's events are ignored
        other = {**ev(16, "assistant_text", {"text": "x"}), "chat_id": "chat_other"}
        await app._on_event("chat.event", 4, {"event": other})
        await pilot.pause()
        assert plain(view)[-1] == "on it"
        assert "working" in str(view.query_one("#chat-status", Static).render())
        await pilot.press("escape")
        await pilot.pause()
        assert rec.calls("chat.interrupt") == [{"chat_id": CID}]


async def test_permission_card_keys():
    rec = Recorder(conversation() + permission_tail(), status="waiting")
    app = make_app(rec)
    async with app.run_test(size=(100, 32)) as pilot:
        view = await loaded(pilot)
        card = view.query_one(PermissionCard)
        assert app.focused is card
        await pilot.press("s")
        await pilot.pause()
        assert rec.calls("chat.permission.respond") == [
            {"chat_id": CID, "request_id": "t4", "decision": {"decision": "allow_session"}}
        ]
        # deny and say why: letters typed into the reason box are not actions
        card.focus()
        await pilot.press("d")
        await pilot.pause()
        await pilot.press(*"use a tmp db", "enter")
        await pilot.pause()
        assert rec.calls("chat.permission.respond")[-1]["decision"] == {
            "decision": "deny",
            "message": "use a tmp db",
        }
        assert len(rec.calls("chat.permission.respond")) == 2
        await app._on_event(
            "chat.event",
            1,
            {"event": ev(17, "permission_resolved", {"request_id": "t4", "decision": "deny"})},
        )
        await pilot.pause()
        assert not view.query(PermissionCard)
        req = next(w for w in view.query(BlockView) if w.block.kind == "request")
        assert str(req.render()) == "✗ Bash pnpm db:migrate --env test · denied"


async def test_escape_in_the_reason_box_only_closes_it():
    rec = Recorder(conversation() + permission_tail(), status="waiting")
    app = make_app(rec)
    async with app.run_test(size=(100, 32)) as pilot:
        view = await loaded(pilot)
        card = view.query_one(PermissionCard)
        await pilot.press("t", *"nope")
        await pilot.pause()
        box = card.query_one("#card-reason", Input)
        assert box.display and app.focused is box
        await pilot.press("escape")
        await pilot.pause()
        assert rec.calls("chat.interrupt") == []  # the turn keeps waiting on the card
        assert not box.display and box.value == "" and app.focused is card
        await pilot.press("escape")  # Esc on the card itself still interrupts
        await pilot.pause()
        assert rec.calls("chat.interrupt") == [{"chat_id": CID}]


async def test_reconnect_reloads_history():
    rec = Recorder(conversation())
    app = make_app(rec)
    async with app.run_test(size=(100, 32)) as pilot:
        view = await loaded(pilot)
        before = plain(view)
        # while the daemon was away the chat went on: a reconnect fetches what was missed
        missed = [
            ev(13, "user_message", {"text": "and the tests?"}),
            ev(14, "turn_started", {}),
            ev(15, "assistant_text", {"text": "missed while away"}),
        ]
        rec.events = conversation() + missed
        rec.client.handlers["chat.history"] = lambda p: {
            "chat": rec.chat,
            "events": [e for e in rec.events if e["seq"] > p["after_seq"]],
        }
        await app._on_event("tui.reconnected", 0, {})
        for _ in patience():
            await pilot.pause()
            if plain(view) and plain(view)[-1] == "missed while away":
                break
        after = plain(view)
        assert after[: len(before)] == before  # nothing shown twice
        assert after[-1] == "missed while away"
        assert rec.calls("chat.history")[-1]["after_seq"] == 12


async def test_question_card_single_multi_and_free_text():
    rec = Recorder(conversation() + question_tail(), status="waiting")
    app = make_app(rec, kind="bot-chat")
    rec.chat["title"] = "scout"
    async with app.run_test(size=(100, 32)) as pilot:
        view = await loaded(pilot)
        assert "scout" in str(view.query_one("#chat-title", Static).render())
        assert view.query_one(QuestionCard)
        await pilot.press("2")
        await pilot.pause()
        assert rec.calls("chat.question.answer") == [
            {
                "chat_id": CID,
                "request_id": "t5",
                "answers": {"Which branch should the hotfix target?": "main"},
            }
        ]
        # multi-select and a free text answer, on a second card
        await app._on_event(
            "chat.event",
            1,
            {"event": ev(17, "question_answered", {"request_id": "t5", "answers": {}})},
        )
        await app._on_event(
            "chat.event",
            2,
            {
                "event": ev(
                    18,
                    "question",
                    {
                        "request_id": "t6",
                        "questions": [
                            {"text": "Which checks?", "options": [{"label": "lint"},
                             {"label": "unit"}], "multi": True},
                            {"text": "Anything else?", "options": [{"label": "no"}]},
                        ],
                    },
                )
            },
        )  # fmt: skip
        await pilot.pause()
        card = view.query_one(QuestionCard)
        assert card.request_id == "t6"
        card.focus()
        await pilot.press("1", "2", "1", "enter")  # toggle lint, unit, lint off
        await pilot.pause()
        await pilot.press("2")  # "write my own answer" on question 2
        await pilot.pause()
        await pilot.press(*"ship friday", "enter")
        await pilot.pause()
        assert rec.calls("chat.question.answer")[-1]["answers"] == {
            "Which checks?": ["unit"],
            "Anything else?": "ship friday",
        }


async def test_events_before_history_are_buffered_and_addons_render():
    gate = asyncio.Event()
    rec = Recorder(conversation())

    async def slow_history(p):
        await gate.wait()
        return {"chat": rec.chat, "events": rec.events}

    rec.client.handlers["chat.history"] = slow_history
    ext.register_chat_addon(lambda ctx, chat_id: Static(f"dock for {chat_id}", id="dock"))
    app = make_app(rec)
    async with app.run_test(size=(100, 32)) as pilot:
        for _ in patience():
            await pilot.pause()
            if app.query(ChatView):
                break
        await app._on_event("chat.event", 1, {"event": ev(12, "turn_finished", {})})  # dup
        await app._on_event("chat.event", 2, {"event": ev(13, "system", {"text": "mail in"})})
        gate.set()
        view = await loaded(pilot)
        lines = plain(view)
        assert lines.count("worked 1m 12s") == 1 and lines[-1] == "mail in"
        assert str(view.query_one("#dock", Static).render()) == f"dock for {CID}"


async def test_events_during_history_apply_are_not_lost(monkeypatch):
    """A push that lands while the history blocks are being mounted is applied, not dropped."""
    rec = Recorder(conversation())
    app = make_app(rec)
    orig = ChatView._apply
    pushed: list[int] = []

    async def apply_with_push(self, evs):
        if not self.loaded and not pushed:
            pushed.append(1)
            late = ev(13, "permission_request", permission_tail()[3]["data"])
            await self.app._on_event("chat.event", 9, {"event": late})
        await orig(self, evs)

    monkeypatch.setattr(ChatView, "_apply", apply_with_push)
    async with app.run_test(size=(100, 32)) as pilot:
        view = await loaded(pilot)
        assert pushed
        assert view.model.oldest_open() is not None
        assert view.query(PermissionCard)


async def test_long_history_is_paged_to_the_end(monkeypatch):
    from pepo.tui.widgets import chat_view as cv

    monkeypatch.setattr(cv, "HISTORY_LIMIT", 5)
    rec = Recorder(conversation())

    def paged(p):
        evs = [e for e in rec.events if e["seq"] > p.get("after_seq", 0)]
        return {"chat": rec.chat, "events": evs[: p["limit"]]}

    rec.client.handlers["chat.history"] = paged
    app = make_app(rec)
    async with app.run_test(size=(100, 32)) as pilot:
        view = await loaded(pilot)
        assert view.model.last_seq == 12
        assert plain(view)[-1] == "worked 1m 12s"


# ---------------------------------------------------------------------- snapshots


def snap_app(events, **kw) -> ViewApp:
    rec = Recorder(events, **kw)
    return make_app(rec)


async def _ready(pilot) -> None:
    await loaded(pilot)
    await pilot.pause(0.1)


def test_snapshot_conversation_folded_tools(snap_compare):
    """A finished turn: speaker labels, folded thinking, three tool calls on one line."""
    assert snap_compare(snap_app(conversation()), terminal_size=(100, 30), run_before=_ready)


def test_snapshot_permission_card(snap_compare):
    """An open permission card (Bash) above the input; header says waiting for you."""
    app = snap_app(conversation() + permission_tail(), status="waiting")
    assert snap_compare(app, terminal_size=(100, 34), run_before=_ready)


def test_snapshot_question_card(snap_compare):
    """An open question card with three options, the first recommended."""
    app = snap_app(conversation() + question_tail(), status="waiting")
    assert snap_compare(app, terminal_size=(100, 36), run_before=_ready)


async def test_inline_host_opens_agent_session_tab():
    """The same view inside PepoApp: open an agent-session tab and get live events there too."""
    from pepo.tui.app import PepoApp
    from pepo.tui.fake_client import FakeAttachFactory, demo_data

    client = FakeClient(demo_data(), now_ms=DEMO_NOW)
    client.handlers["chat.history"] = lambda p: {"chat": chat_row(), "events": conversation()}
    app = PepoApp(client=client, now=lambda: DEMO_NOW, attach=FakeAttachFactory())
    async with app.run_test(size=(160, 45)) as pilot:
        await asyncio.wait_for(app.loaded.wait(), 5)
        await app.open_view(ext.OpenView("agent-session", CID, title="fix"))
        view = await loaded(pilot)
        assert view.chat_id == CID and "worked 1m 12s" in plain(view)
        await client.emit("chat.event", {"event": ev(13, "system", {"text": "worker started"})})
        await pilot.pause()
        assert plain(view)[-1] == "worker started"
