"""The bot chat (v2.6 Chat board): header, source chip, folded steps, permission card, posted
line, the This chat column. Built on fake_bots (the canvas's GitHub thread chat).

Snapshots: uv run pytest tests/tui/test_chat_bot.py --snapshot-update
"""

from __future__ import annotations

import time
from typing import Any

import pytest
from textual.containers import VerticalScroll
from textual.widgets import Input, Static

from pepo.contracts.rpc import dump
from pepo.tui import ext, fake_bots, glyphs
from pepo.tui.fake_client import DEMO_NOW, FakeClient
from pepo.tui.plugins import chat as chat_plugin
from pepo.tui.widgets import chat_view
from pepo.tui.widgets.chat_cards import PermissionCard, permission_explain
from pepo.tui.widgets.chat_model import ChatModel
from pepo.tui.widgets.chat_side import ChatSide, side_info
from pepo.tui.widgets.chat_steps import fold_steps, short_duration
from pepo.tui.widgets.chat_view import BlockView, ChatView
from tests.tui.view_host import ViewApp
from tests.waiting import patience

SESSION = fake_bots.THREAD_SESSION
MIN = 60_000


@pytest.fixture(autouse=True)
def plugin(monkeypatch):
    ext.reset_for_tests()
    ext.REGISTRY.loaded = True
    chat_plugin.register()
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    ext.reset_for_tests()


def make_client(items: list[dict[str, Any]] | None = None) -> FakeClient:
    client = FakeClient(now_ms=DEMO_NOW)
    fake_bots.install(client, now_ms=DEMO_NOW)
    client.handlers["chat.send"] = lambda p: {"ok": True}
    client.handlers["chat.interrupt"] = lambda p: {"ok": True}
    if items is not None:
        client.handlers["bot.item.list"] = lambda p: {"items": items}
    return client


def make_app(client: FakeClient) -> ViewApp:
    return ViewApp("bot-chat", SESSION, client=client, layout_key="main", now=lambda: DEMO_NOW)


async def loaded(pilot) -> ChatView:
    for _ in patience():
        await pilot.pause()
        views = pilot.app.query(ChatView)
        if views and views.first().loaded:
            await pilot.pause(0.1)
            return views.first()
    raise AssertionError("chat view did not load")


def screen_text(app) -> str:
    """Everything drawn on the screen, row by row."""
    return "\n".join(strip.text for strip in app.screen._compositor.render_strips())


def block_texts(view: ChatView) -> list[str]:
    return [str(w.render()) for w in view.query(BlockView)]


def item(**kw: Any) -> dict[str, Any]:
    now = DEMO_NOW
    row = {
        "uid": "it-1",
        "number": 1,
        "owner_bot_id": fake_bots.SCOUT,
        "title": "Answer the README question",
        "status": "done",
        "chat_id": fake_bots.THREAD_CHAT,
        "last_activity_at": now,
        "created_at": now,
        "updated_at": now,
    }
    row.update(kw)
    return row


# ---------------------------------------------------------------------- pure folding


def e(kind: str, data: dict[str, Any] | None = None, at: int = 0, seq: int = 0) -> dict[str, Any]:
    return {"kind": kind, "data": data or {}, "at": at, "seq": seq}


def tool(i: str, cmd: str, desc: str | None = None, at: int = 1000) -> dict[str, Any]:
    inp: dict[str, Any] = {"command": cmd}
    if desc:
        inp["description"] = desc
    return e("tool_use", {"tool_use_id": i, "name": "Bash", "input": inp}, at)


def test_fold_counts_labels_and_records():
    evs = [
        tool("a", "gh api x", "Fetched the README", 1000),
        e("permission_request", {"request_id": "a", "tool_name": "Bash"}, 1100),
        e("permission_resolved", {"request_id": "a", "decision": "allow_once"}, 5000),
        e("tool_result", {"tool_use_id": "a", "is_error": False, "text": ""}, 6000),
        tool("b", "ls -la", None, 7000),
        e("tool_result", {"tool_use_id": "b", "is_error": False, "text": "x"}, 8000),
        tool("c", "gh api y", "One more check", 9000),
        e("permission_request", {"request_id": "c", "tool_name": "Bash"}, 9100),
        e("permission_resolved", {"request_id": "c", "decision": "deny", "message": "empty"}, 9500),
        e("tool_result", {"tool_use_id": "c", "is_error": True, "text": "denied"}, 9600),
    ]
    f = fold_steps(evs, now_ms=0, duration_ms=480_000)
    assert [s.label for s in f.steps] == ["Fetched the README", "Ran ls -la", "One more check"]
    assert [s.state for s in f.steps] == ["done", "done", "failed"]
    assert [s.record for s in f.steps] == ["allow_once", None, "deny"]
    assert f.steps[2].message == "empty"
    assert f.steps[0].command == "gh api x"  # the raw command is kept for the detail only
    assert f.duration_ms == 480_000 and not f.running


def test_fold_running_turn_uses_time_so_far_and_pending_request():
    evs = [
        tool("a", "gh pr list", "List the pull requests", 10_000),
        e("permission_request", {"request_id": "r9", "tool_name": "Bash"}, 10_100),
    ]
    f = fold_steps(evs, now_ms=70_000, started_at=10_000)
    assert f.running and f.duration_ms == 60_000
    assert f.steps[0].state == "running" and f.steps[0].record == "waiting"  # matched by tool


def test_fold_session_allow_canceled_and_thinking_only():
    evs = [
        e("thinking", {"text": "hm"}, 1),
        tool("a", "git status", None, 2),
        e("permission_request", {"request_id": "a", "tool_name": "Bash"}, 3),
        e("permission_resolved", {"request_id": "a", "decision": "canceled"}, 4),
    ]
    f = fold_steps(evs, now_ms=0, duration_ms=1000)
    assert f.thought and f.steps[0].record == "canceled" and f.steps[0].state == "failed"
    assert fold_steps([e("thinking")], 0, duration_ms=0).steps == []


def test_short_duration():
    assert [short_duration(x) for x in (12_000, 480_000, 3_900_000)] == ["12s", "8m", "1h 5m"]


def test_model_folds_the_thread_chat():
    m = ChatModel("scout", bot_mode=True, now=lambda: DEMO_NOW)
    for ev in fake_bots.thread_events(DEMO_NOW):
        m.apply(dump(ev))
    kinds = [b.kind for b in m.blocks]
    assert kinds == [
        "source", "text", "steps", "speaker", "text", "posted", "speaker", "text", "steps",
    ]  # fmt: skip
    assert "[pepo:" not in " ".join(b.text for b in m.blocks)
    assert m.blocks[1].text.startswith("What is the first line")
    assert m.source and m.source["kind"] == "github"
    assert len(m.fold(m.blocks[2]).steps) == 3
    assert m.blocks[5].extra == "Posted to GitHub poor-code#2 · 8m · $0.01"
    assert m.current_step() == "List the open pull requests"


def test_model_old_user_message_without_display_text_shows_text():
    m = ChatModel("scout", bot_mode=True)
    m.apply({"seq": 1, "kind": "user_message", "data": {"text": "hello"}, "at": 1})
    assert [b.kind for b in m.blocks] == ["speaker", "text"] and m.blocks[1].text == "hello"


def test_model_posted_failure_and_no_post():
    m = ChatModel("scout", bot_mode=True)
    for i, (k, d) in enumerate(
        [
            ("user_message", {"text": "hi"}),
            ("turn_started", {}),
            ("assistant_text", {"text": "ok"}),
            ("turn_finished", {"outcome": "success", "duration_ms": 8000, "cost_usd": 0.01}),
            ("posted", {"kind": "slack", "place_label": "#general", "ok": False, "error": "no"}),
        ],
        1,
    ):
        m.apply({"seq": i, "kind": k, "data": d, "at": i})
    notes = [(b.kind, b.style, b.text) for b in m.blocks if b.kind == "note"]
    assert notes == [
        ("note", "muted", "worked 8s · $0.01"),
        ("note", "failed", "Could not post to Slack #general: no"),
    ]


def test_permission_explanations():
    ex = permission_explain
    assert ex("Bash", {"command": "gh pr list --repo a/b"}) == (
        "It only reads. Nothing is written to GitHub."
    )
    assert ex("Bash", {"command": "ls -la"}) == "It only reads. Nothing is changed."
    assert ex("Bash", {"command": "rm -rf x"}) == "It can change things on this computer."
    assert ex("Edit", {"file_path": "/a/b/readme.md"}) == "It changes readme.md."
    assert ex("WebFetch", {}) == "It can change things on this computer."


def test_side_info_per_connector():
    src = {"kind": "github", "place_label": "poor-code#2", "is_owner": True, "url": "https://x"}
    info = side_info(src, [{"status": "done", "title": "Answer"}])
    assert info.from_text == "GitHub issue poor-code#2"
    assert info.asked_by == "you (owner)"
    assert info.answers_to == "a comment on the same issue, as you"
    assert info.open_label == "[o] open on GitHub"
    assert info.items == [(glyphs.CHECK, "Answer")]
    slack = side_info({"kind": "slack", "place_label": "#general", "asker_name": "Dana"})
    assert slack.answers_to == "a reply in the same thread" and slack.asked_by == "Dana"
    assert slack.open_label is None
    assert side_info({"kind": "telegram"}).answers_to == "a reply in the same chat"
    assert side_info({"kind": "linear"}).answers_to == "a comment on the same issue"
    home = side_info(None)
    assert home.answers_to == "this chat (pepo only)" and home.asked_by is None


# ---------------------------------------------------------------------- the screen


async def test_thread_chat_screen():
    client = make_client([item()])
    app = make_app(client)
    async with app.run_test(size=(160, 44)) as pilot:
        view = await loaded(pilot)
        screen = screen_text(app)
        assert "[pepo:" not in screen and "[pepo" not in screen
        assert "What is the first line of this repo's README? One sentence, please." in screen
        assert "GitHub · poor-code#2" in screen  # the chip
        assert "scout worked · 3 steps · 8m" in screen
        assert "Posted to GitHub poor-code#2 · 8m · $0.01" in screen
        assert "GitHub thread · example-dev/poor-code#2" in screen
        assert "Reviews pull requests" in screen
        assert "Needs you" in screen  # the open permission request
        # the card
        assert "scout wants to run a command" in screen
        assert "gh pr list --repo example-dev/poor-code" in screen
        assert "It only reads. Nothing is written to GitHub." in screen
        assert "Allow once" in screen and "Allow in this chat" in screen
        assert "Deny and say why" in screen
        # the column
        assert "THIS CHAT" in screen and "GitHub issue poor-code#2" in screen
        assert "[o] open on GitHub" in screen
        assert "you (owner)" in screen
        side = str(view.query_one(ChatSide).render())  # the column wraps its words
        assert "a comment on the same issue, as you" in side
        assert "Answer the README question" in side
        assert "The notes pepo adds for the bot go to the bot only." in side
        assert "Stays in pepo; it is not posted to the GitHub thread" in screen
        assert view.query_one("#chat-input", Input).placeholder == "Message scout"


async def test_steps_expand_with_records_and_commands():
    client = make_client()
    app = make_app(client)
    async with app.run_test(size=(160, 44)) as pilot:
        view = await loaded(pilot)
        assert "Fetched the README from GitHub" not in screen_text(app)  # folded
        assert "gh api repos" not in screen_text(app)  # never the raw command when folded
        view.query_one("#chat-input", Input).focus()
        await pilot.press("tab")
        await pilot.pause()
        # the newest steps line is the running turn; open the first one by clicking it
        blocks = view.model.steps_blocks()
        first = next(w for w in view.query(BlockView) if w.block is blocks[0])
        await pilot.click(first)
        await pilot.pause()
        text = screen_text(app)
        assert "Fetched the README from GitHub · you allowed once" in text
        assert "Checked the file size" in text
        assert 'One more check · you denied: "It\'s empty, answer now"' in text
        assert glyphs.CROSS in text and glyphs.CHECK in text
        assert "gh api repos" not in text  # not until the second level
        await pilot.click(first)
        await pilot.pause()
        assert "gh api repos/example-dev/poor-code/readme" in screen_text(app)
        await pilot.click(first)
        await pilot.pause()
        assert "Checked the file size" not in screen_text(app)


async def test_opening_all_steps_keeps_the_newest_answer_in_view():
    """Hands-on check 2026-12-12: Ctrl+O at the end of a long chat left the log scrolled up, so the
    newest answer dropped out of view."""
    client = make_client()
    app = make_app(client)
    async with app.run_test(size=(100, 24)) as pilot:
        view = await loaded(pilot)
        log_area = view.query_one("#chat-log", VerticalScroll)
        log_area.scroll_end(animate=False)
        await pilot.pause()
        view.action_toggle_fold()
        for _ in range(5):
            await pilot.pause(0.05)
        assert log_area.max_scroll_y > 0
        assert log_area.scroll_offset.y >= log_area.max_scroll_y - 1


async def test_a_thread_chat_from_before_2_6_still_names_its_service():
    """Hands-on check 2026-12-12: a Slack thread chat whose messages carry no source (stored
    before contracts 2.6) said 'From Home Chat / this chat (pepo only)' in the column and had no
    'Stays in pepo' hint. The BotChat title ('... · GitHub') names the service."""
    client = make_client()
    history = client.handlers["chat.history"]

    def old_history(p):
        out = history(p)
        for ev in out["events"]:
            ev["data"].pop("source", None)
            ev["data"].pop("display_text", None)
        out["events"] = [e for e in out["events"] if e["kind"] != "posted"]
        return out

    client.handlers["chat.history"] = old_history
    app = make_app(client)
    async with app.run_test(size=(160, 44)) as pilot:
        view = await loaded(pilot)
        side = str(view.query_one(ChatSide).render())
        assert "GitHub issue" in side and "Home Chat" not in side
        assert "a comment on the same issue, as you" in side
        assert "Stays in pepo; it is not posted to the GitHub thread" in screen_text(app)


async def test_permission_card_keys_and_deny_reason():
    client = make_client()
    app = make_app(client)
    async with app.run_test(size=(160, 44)) as pilot:
        view = await loaded(pilot)
        card = view.query_one(PermissionCard)
        assert app.focused is card
        await pilot.press("s")
        await pilot.pause()
        sent = [p for m, p in client.calls if m == "chat.permission.respond"]
        assert sent[0]["decision"] == {"decision": "allow_session"}
        card.focus()
        await pilot.press("d")
        await pilot.pause()
        await pilot.press(*"no", "enter")
        await pilot.pause()
        sent = [p for m, p in client.calls if m == "chat.permission.respond"]
        assert sent[1]["decision"] == {"decision": "deny", "message": "no"}


async def test_narrow_view_hides_the_column():
    client = make_client()
    app = make_app(client)
    async with app.run_test(size=(100, 30)) as pilot:
        view = await loaded(pilot)
        assert not view.query_one(ChatSide).display
        assert "THIS CHAT" not in screen_text(app)
        assert "scout worked · 3 steps" in screen_text(app)


async def test_open_source_url_does_not_block(monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr(chat_view, "open_url", opened.append)
    client = make_client()
    app = make_app(client)
    async with app.run_test(size=(160, 44)) as pilot:
        view = await loaded(pilot)
        view.query_one(PermissionCard).focus()
        await pilot.press("o")
        await pilot.pause()
        assert opened == ["https://github.com/example-dev/poor-code/issues/2"]


async def test_everything_drawn_passes_the_glyph_check():
    client = make_client([item()])
    app = make_app(client)
    async with app.run_test(size=(160, 44)) as pilot:
        view = await loaded(pilot)
        first = view.model.steps_blocks()[0]
        w = next(w for w in view.query(BlockView) if w.block is first)
        await pilot.click(w)
        await pilot.click(w)
        await pilot.pause()
        text = screen_text(app)
        boxes = set("─│╭╮╰╯┌┐└┘├┤┬┴┼━┃▏▕▔▁")
        bad = glyphs.bad_chars("".join(ch for ch in text if ch not in boxes))
        assert bad == [], bad


def test_chat_strings_pass_the_glyph_check():
    import json
    from pathlib import Path

    import pepo.tui
    from pepo.tui.i18n import t

    data = json.loads((Path(pepo.tui.__file__).parent / "i18n/en.d/chat.json").read_text())
    for key in data:
        assert glyphs.bad_chars(t(key)) == [], key


async def test_home_chat_column_says_pepo_only():
    client = make_client()
    app = ViewApp("bot-chat", "chat-scout-home", client=client, now=lambda: DEMO_NOW)
    async with app.run_test(size=(160, 44)) as pilot:
        await loaded(pilot)
        text = screen_text(app)
        assert "this chat (pepo only)" in text and "Home Chat" in text


# ---------------------------------------------------------------------- snapshots


async def _ready(pilot) -> None:
    await loaded(pilot)
    await pilot.pause(0.1)


def snap_app() -> ViewApp:
    return make_app(make_client([item()]))


def test_snapshot_thread_chat_wide(snap_compare):
    assert snap_compare(snap_app(), terminal_size=(160, 44), run_before=_ready)


def test_snapshot_thread_chat_narrow(snap_compare):
    assert snap_compare(snap_app(), terminal_size=(100, 30), run_before=_ready)


# ---------------------------------------------------------------------- review fixes


def history_client(evs: list[dict[str, Any]], session: str = SESSION) -> FakeClient:
    """fake_bots plus a chat.history of our own events (seq from 1)."""
    client = make_client()
    rows = [{**ev, "chat_id": session, "seq": i} for i, ev in enumerate(evs, 1)]

    def history(p: dict[str, Any]) -> dict[str, Any]:
        after = int(p.get("after_seq", 0))
        chat = {"id": session, "cwd": "/tmp/scout", "status": "idle", "owner": "bot"}
        return {"chat": chat, "events": [r for r in rows if r["seq"] > after]}

    client.handlers["chat.history"] = history
    return client


async def test_live_posted_after_turn_finished_redraws_the_worked_line():
    """The daemon posts after the turn ends: the "worked" line already on screen becomes the
    posted line (it was changed in the model but never redrawn)."""
    client = history_client(
        [
            e("user_message", {"text": "hi"}, DEMO_NOW - 9 * MIN),
            e("turn_started", {}, DEMO_NOW - 9 * MIN),
            e("assistant_text", {"text": "hello"}, DEMO_NOW - MIN),
            e("turn_finished", {"outcome": "success", "duration_ms": 480_000, "cost_usd": 0.01}),
        ]
    )
    app = make_app(client)
    async with app.run_test(size=(160, 44)) as pilot:
        await loaded(pilot)
        assert "worked 8m 0s · $0.01" in screen_text(app)
        posted = {"connector_id": "conn-gh", "kind": "github", "place_label": "poor-code#2"}
        posted |= {"ok": True, "origin": "turn_end", "outbox_id": "out_9"}
        ev = {"chat_id": SESSION, "seq": 5, "kind": "posted", "data": posted, "at": DEMO_NOW}
        await app._on_event("chat.event", 1, {"event": ev})
        await pilot.pause()
        text = screen_text(app)
        assert "Posted to GitHub poor-code#2 · 8m · $0.01" in text
        assert "worked 8m 0s" not in text


def test_steps_keep_their_rows_when_a_message_lands_mid_tool():
    """A message typed while a tool waits (queued) must not split the step: the permission
    decision and the result belong to the row already shown, not to a new empty line."""
    m = ChatModel("scout", bot_mode=True, now=lambda: 100_000)
    evs = [
        e("user_message", {"text": "list PRs"}, 1_000, 1),
        e("turn_started", {}, 1_000, 2),
        dict(tool("tu4", "gh pr list", "List the open pull requests", 2_000), seq=3),
        e("permission_request", {"request_id": "tu4", "tool_name": "Bash"}, 2_100, 4),
        e("user_message", {"text": "and the issues too", "queued": True}, 3_000, 5),
        e("permission_resolved", {"request_id": "tu4", "decision": "allow_once"}, 4_000, 6),
        e("tool_result", {"tool_use_id": "tu4", "is_error": False, "text": "#3"}, 5_000, 7),
    ]
    for ev in evs:
        m.apply(ev)
    steps = m.steps_blocks()
    assert len(steps) == 1, [len(m.fold(b).steps) for b in steps]
    row = m.fold(steps[0]).steps[0]
    assert row.state == "done" and row.record == "allow_once"


async def test_pepo_own_turn_in_home_chat_is_not_a_thread():
    """An automation turn (source kind "automation", no asker) in the Home Chat: the chip names
    the automation with no "?" asker, the header still says Home Chat, and the input has no
    "not posted to the Automation thread" hint."""
    src = {"kind": "automation", "label": "Weekly summary"}
    client = history_client(
        [e("user_message", {"text": "[pepo: run]", "display_text": "Sum up", "source": src})],
        session="chat-scout-home",
    )
    app = ViewApp("bot-chat", "chat-scout-home", client=client, now=lambda: DEMO_NOW)
    async with app.run_test(size=(160, 44)) as pilot:
        view = await loaded(pilot)
        text = screen_text(app)
        assert "Automation · Weekly summary" in text
        assert " ? " not in text and "?" not in str(view.query(BlockView).first().render())
        assert "Automation thread" not in text
        assert "Home Chat" in str(view.query_one("#chat-sub", Static).render())
        assert "not posted" not in text


def test_card_never_says_read_only_for_git_or_rg_that_write_or_run():
    """tool_policy's look-around rule lets `git branch <anything>` and `rg --pre` through; the
    card must not tell the owner "Nothing is changed" for them (orca's stricter gitReads)."""
    other = "It can change things on this computer."
    for cmd in (
        "git branch -D main",
        "git branch new-name",
        "git diff --output=/tmp/x",
        "git -c core.pager=sh log",
        "git log -O/tmp/order",
        "rg --pre ./run.sh foo",
    ):
        assert permission_explain("Bash", {"command": cmd}) == other, cmd
    for cmd in ("git branch", "git branch -a", "git log --oneline", "rg foo"):
        assert permission_explain("Bash", {"command": cmd}).startswith("It only reads"), cmd


def test_open_url_opens_only_web_links(monkeypatch):
    """The url comes from outside (a connector's place): only http(s) reaches `open`, never a
    file:// path, an app scheme or a word `open` would read as an option."""
    ran: list[list[str]] = []
    monkeypatch.setattr(chat_view.subprocess, "Popen", lambda argv, **kw: ran.append(argv))
    for bad in ("-a Calculator", "file:///etc/passwd", "javascript:x", "ssh://h", ""):
        chat_view.open_url(bad)
    assert ran == []
    chat_view.open_url("https://github.com/a/b/issues/2")
    assert ran and ran[0][-1] == "https://github.com/a/b/issues/2"


async def test_queued_speaker_line_has_no_unicode_in_ascii_mode():
    client = history_client(
        [
            e("user_message", {"text": "go"}, DEMO_NOW - MIN),
            e("turn_started", {}, DEMO_NOW - MIN),
            e("user_message", {"text": "and more", "author": "Dana", "queued": True}, DEMO_NOW),
        ]
    )
    glyphs.set_mode("ascii")
    try:
        app = make_app(client)
        async with app.run_test(size=(160, 44)) as pilot:
            view = await loaded(pilot)
            texts = block_texts(view)
            assert any("queued" in x for x in texts)
            assert [ch for x in texts for ch in x if ord(ch) > 127] == []
    finally:
        glyphs.set_mode("unicode", "default")
