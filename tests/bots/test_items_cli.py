"""`pepo bot item ...`: orca's flags map onto bot.item.* params, and a round trip through a real
daemon (running_daemon) as a bot chat and as the owner."""

from __future__ import annotations

import asyncio
import json

import pytest

import pepo.bots.items_rpc  # noqa: F401  (see the note in test_cli_round_trip...)
import pepo.cli.bot_item as cli
from pepo.cli.main import main
from pepo.daemon.testing import running_daemon

from .test_items_support import FakeBots, add_bot


@pytest.fixture
def calls(monkeypatch):
    log: list[tuple[str, dict]] = []
    item = {
        "uid": "item_1", "number": 7, "owner_bot_id": "bot-scout", "title": "Ship it",
        "status": "needs_you", "chat_id": "bc", "chat_kind": "home", "version": 3,
        "updated_at": 0, "links": [],
    }  # fmt: skip

    def fake(method, params=None):
        log.append((method, params or {}))
        if method == "bot.item.list":
            return {"items": [item]}
        if method == "bot.item.show":
            ask = {"event_id": 5, "questions": [
                {"text": "Which branch?", "options": [{"label": "main"}]},
                {"text": "Which tags?", "multi": True, "options": []},
            ]}  # fmt: skip
            return {"item": {**item, "ask": ask}, "events": []}
        return item

    monkeypatch.setattr(cli, "_call", fake)
    return log


def test_set_needs_you_with_ask_flags_in_order(calls, capsys):
    """orca: bot-item-ask-flags.ts: an --option/--recommended/--multi belongs to the --ask
    before it; --comment becomes the ask's context."""
    main(["bot", "item", "set", "7", "--status", "needs-you",
          "--comment", "The reviewer is out until Monday.",
          "--ask", "Merge without the review?", "--option", "Merge now",
          "--option", "Wait for Monday | safer", "--recommended", "2",
          "--ask", "Which tags?", "--multi", "--option", "a", "--option", "b",
          "--expected-version", "3"])  # fmt: skip
    method, p = calls[-1]
    assert method == "bot.item.set"
    assert p == {
        "number": 7,
        "expected_version": 3,
        "status": "needs_you",
        "ask": {
            "context": "The reviewer is out until Monday.",
            "questions": [
                {
                    "text": "Merge without the review?",
                    "options": [
                        {"label": "Merge now", "recommended": False},
                        {"label": "Wait for Monday", "description": "safer", "recommended": True},
                    ],
                },
                {"text": "Which tags?", "multi": True,
                 "options": [{"label": "a"}, {"label": "b"}]},
            ],
        },
    }  # fmt: skip
    assert capsys.readouterr().out.strip() == "item 7 · Needs you · Ship it · Home Chat"


def test_flag_refusals(calls, capsys):
    with pytest.raises(SystemExit, match="goes after the --ask"):
        main(["bot", "item", "set", "7", "--option", "x"])
    with pytest.raises(SystemExit, match="counting from 1"):
        main(["bot", "item", "set", "7", "--ask", "Q?", "--option", "a", "--recommended", "2"])
    with pytest.raises(SystemExit, match="--status takes"):
        main(["bot", "item", "set", "7", "--status", "busy"])
    # orca flags pepo does not carry yet are refused, never dropped silently
    with pytest.raises(SystemExit, match="--file is not supported"):
        main(["bot", "item", "comment", "7", "--text", "log", "--file", "ci.log"])
    with pytest.raises(SystemExit, match="--file is not supported"):
        main(["bot", "item", "set", "7", "--status", "done", "--comment", "x", "--file", "a.png"])
    with pytest.raises(SystemExit, match="--chat is not supported"):
        main(["bot", "item", "add", "--title", "x", "--chat", "bc-2"])
    assert calls == []


def test_status_words_and_other_commands(calls, capsys, tmp_path):
    note = tmp_path / "note.txt"
    note.write_text("CI on #47193")
    main(["bot", "item", "set", "#7", "--status", "waiting", "--note-file", str(note)])
    assert calls[-1][1] == {"number": 7, "status": "waiting", "note": "CI on #47193"}
    main(["bot", "item", "add", "--title", "Fix", "--status", "planned",
          "--link", "https://github.com/acme/web/pull/881", "--bot", "scout"])  # fmt: skip
    # one write with its links (ItemAddParams.links), so the bot is woken once
    assert calls[-1] == (
        "bot.item.add",
        {"title": "Fix", "status": "planned", "bot": "scout",
         "links": ["https://github.com/acme/web/pull/881"]},
    )  # fmt: skip
    main(["bot", "item", "done", "7", "--force", "--reason", "review only"])
    assert calls[-1] == ("bot.item.done", {"number": 7, "reason": "review only", "force": True})
    main(["bot", "item", "cancel", "7", "--reason", "dup"])
    assert calls[-1] == ("bot.item.cancel", {"number": 7, "reason": "dup"})
    main(["bot", "item", "comment", "7", "--text", "PR is up"])
    assert calls[-1] == ("bot.item.comment", {"number": 7, "text": "PR is up"})
    main(["bot", "item", "link", "7", "dispatch:ctx_1", "notes/plan.md"])
    assert [c[1]["kind"] for c in calls[-2:]] == ["dispatch", "file"]
    main(["bot", "item", "list", "--status", "in-progress,needs-you", "--json"])
    assert calls[-1] == ("bot.item.list", {"status": ["working", "needs_you"]})
    out = capsys.readouterr().out
    assert json.loads(out[out.index("{") :])["items"][0]["status"] == "needs_you"
    main(["bot", "item", "answer", "7", "--answer", "main", "--answer", "a, b",
          "--comment", "thanks"])  # fmt: skip
    assert calls[-1] == (
        "bot.item.answer",
        {"number": 7, "answers": {"Which branch?": "main", "Which tags?": ["a", "b"]},
         "comment": "thanks"},
    )  # fmt: skip


def run_cli(*argv: str) -> str:
    """Run `pepo ...` in a thread (the daemon serves on this test's loop); return stdout."""
    import contextlib
    import io

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        main(list(argv))
    return buf.getvalue()


async def test_cli_round_trip_through_running_daemon(tmp_path, monkeypatch):
    # pepo.bots.rpc imports its parts only in setup(), after the daemon picked its handlers, so a
    # fresh daemon process would serve no bot.item.* method; importing items_rpc first (above)
    # stands in for the integrator fix (import the parts at module load) until it lands.
    async with running_daemon(tmp_path, modules=["store", "notify", "attention", "bots"]) as (
        d,
        sock,
    ):
        conn = d.store.conn
        scout = add_bot(conn, "scout", token="tok-scout")

        # as the bot's Home Chat (PEPO_CALLER + token, checked by the daemon)
        monkeypatch.setenv("PEPO_CALLER", "bot-chat:bc-scout-home")
        monkeypatch.setenv("PEPO_CALLER_TOKEN", "tok-scout")
        out = await asyncio.to_thread(
            run_cli, "bot", "item", "add", "--title", "Hotfix rounding", "--done-means", "PR merged"
        )
        assert out.strip() == "item 1 · In progress · Hotfix rounding · Home Chat"
        out = await asyncio.to_thread(
            run_cli, "bot", "item", "set", "1", "--status", "needs-you",
            "--comment", "release/2.3 shipped Tuesday.",
            "--ask", "Which branch?", "--option", "release/2.3", "--option", "main",
            "--recommended", "1",
        )  # fmt: skip
        assert out.strip() == "item 1 · Needs you · Hotfix rounding · Home Chat"
        with pytest.raises(SystemExit):
            await asyncio.to_thread(run_cli, "bot", "item", "set", "1", "--status", "waiting",
                                    "--note", "CI")  # fmt: skip
        needs = d.service("attention").entries
        assert [(e.kind, e.title) for e in needs] == [("item", "#1 Which branch?")]

        # as the owner: answer; the mail waits until a delivery path exists (lane F/I)
        monkeypatch.delenv("PEPO_CALLER")
        monkeypatch.delenv("PEPO_CALLER_TOKEN")
        bots = FakeBots()
        bots.add(scout)
        out = await asyncio.to_thread(run_cli, "bot", "item", "answer", "1", "--answer", "main")
        assert out.strip() == "item 1 · In progress · Hotfix rounding · Home Chat"
        owed = conn.execute("SELECT COUNT(*) FROM bot_item_events WHERE mail='owed'")
        assert owed.fetchone()[0] == 2
        d.replace_service("bots", bots)
        assert await d.service("items").deliver_owed() == 1
        assert "answered your question" in bots.woke[0]["text"]

        out = await asyncio.to_thread(run_cli, "bot", "item", "show", "1")
        lines = out.splitlines()
        assert lines[0] == "item 1 · In progress · Hotfix rounding · Home Chat · owner scout"
        assert "Done means: PR merged" in lines
        assert any(line.endswith("Owner: main") for line in lines)
        assert any("Owner: Needs you → In progress" in line for line in lines)
        out = await asyncio.to_thread(run_cli, "bot", "item", "list", "--bot", "scout", "--json")
        assert json.loads(out)["items"][0]["status"] == "in_progress"
        assert d.service("attention").entries == []
