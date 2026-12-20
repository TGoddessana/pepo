"""Lane N: Tidy up. MEMORY.md as numbered lines, the ops reply, the checks (skipped ops, owner lines,
the loss cap), applying with a backup, and the nightly run in a tool-less chat (fake ChatService)."""

from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from pepo.bots import tidy_up
from pepo.bots.tidy_up import (
    KEEP_SKIP,
    PROMPT_OPENING,
    apply_plan,
    check_ops,
    due_slot,
    is_protected,
    parse_facts,
    parse_ops,
    patch_tidy_up,
    snapshot,
    tidy_prompt,
)
from pepo.contracts.models import TidyUp
from pepo.contracts.rpc import RpcError
from pepo.contracts.testing import FakeDaemon
from tests.bots.test_access import PolicyChat
from tests.chat.conftest import FakeAttention

TZ = ZoneInfo("Asia/Seoul")


def at(y: int, mo: int, d: int, h: int, mi: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=TZ).timestamp() * 1000)


MEMORY = """# Memory

One line per fact, newest first. Longer notes go in memory/<topic>.md.

- 2026-12-01 Rule: never force-push to main
- 2026-12-02 The deploy script lives in ops/deploy.sh
- 2026-12-03 Deploy script is ops/deploy.sh
- 2026-12-04 PR 881 is waiting on review round 2
- 2026-12-05 Release steps: tag, build, upload, announce
- 2026-12-06 Release notes go to #releases
- Maya owns the billing service
- 2026-12-07 Always ask before merging
- 2026-12-08 CI token is ghp_abcdefghijklmnopqrstuvwxyz0123
```
- 2026-12-09 not a fact: inside a fence
```
"""


def refs(memory: str = MEMORY) -> dict[str, str]:
    """fact text -> ref"""
    return {s.fact.text: s.ref for s in snapshot(memory)}


def test_facts_skip_headings_intro_and_fences():
    facts = parse_facts(MEMORY)
    texts = [f.text for f in facts]
    assert texts[0] == "Rule: never force-push to main" and len(facts) == 9
    assert not any("inside a fence" in x for x in texts)
    assert facts[6].date is None and facts[6].text == "Maya owns the billing service"
    snap = snapshot(MEMORY)
    assert snap[0].ref.startswith("L1#") and len(snap[0].ref) == 7
    assert snap[1].ref != snapshot(MEMORY.replace("ops/deploy.sh\n", "ops/x.sh\n", 1))[1].ref


def test_owner_lines_are_protected():
    assert is_protected("Rule: never force-push to main")
    assert is_protected("Always ask before merging")
    assert is_protected("Prefers: short replies")
    assert is_protected("From now on use pnpm")
    assert not is_protected("The deploy script lives in ops/deploy.sh")
    assert not is_protected("Lesson: the cache needs a warmup")


def test_parse_ops_reads_one_array_from_a_fence_or_the_text():
    assert parse_ops('```json\n[{"op":"retire","line":"L1#ab","reason":"done"}]\n```') == [
        {"op": "retire", "line": "L1#ab", "reason": "done"}
    ]
    assert parse_ops('Here: [{"op":"x","t":"a]b"}] done') == [{"op": "x", "t": "a]b"}]
    assert parse_ops("[]") == []
    assert parse_ops("no array here") is None
    assert parse_ops("[1] and [2]") is None  # two arrays: nothing from the model applies


def test_check_ops_applies_what_fits_and_says_why_the_rest_was_skipped():
    r = refs()
    ops = [
        {
            "op": "merge",
            "lines": [
                r["The deploy script lives in ops/deploy.sh"],
                r["Deploy script is ops/deploy.sh"],
            ],
            "keep": r["The deploy script lives in ops/deploy.sh"],
        },
        {"op": "retire", "line": r["PR 881 is waiting on review round 2"], "reason": "done"},
        {
            "op": "demote",
            "lines": [
                r["Release steps: tag, build, upload, announce"],
                r["Release notes go to #releases"],
            ],
            "topic": "release",
        },
        {"op": "retire", "line": r["Rule: never force-push to main"], "reason": "stale"},
        {"op": "retire", "line": r["Maya owns the billing service"], "reason": "wrong"},
        {"op": "retire", "line": "L99#beef", "reason": "done"},
        {"op": "retire", "line": r["PR 881 is waiting on review round 2"], "reason": "done"},
        {"op": "demote", "lines": [r["Always ask before merging"]], "topic": "rules"},
        {
            "op": "demote",
            "lines": [r["CI token is ghp_abcdefghijklmnopqrstuvwxyz0123"]],
            "topic": "ci",
        },
        {"op": "demote", "lines": [r["Release notes go to #releases"]], "topic": "Bad Topic"},
        {"op": "rewrite", "line": "L1"},
    ]
    plan = check_ops(MEMORY, ops)
    assert {s.fact.text for s in plan.removed} == {
        "Deploy script is ops/deploy.sh",
        "PR 881 is waiting on review round 2",
        "Release steps: tag, build, upload, announce",
        "Release notes go to #releases",
    }
    assert plan.topics == {
        "release": [
            "- 2026-12-05 Release steps: tag, build, upload, announce",
            "- 2026-12-06 Release notes go to #releases",
        ]
    }
    assert plan.skipped == [
        "retire 4: names your owner's rule or an undated line, which only your owner changes",
        "retire 5: names your owner's rule or an undated line, which only your owner changes",
        "retire 6: names a line MEMORY.md no longer has",
        "retire 7: names a line an earlier op took",
        "demote 8: names your owner's rule or an undated line, which only your owner changes",
        "demote 9: names a line that looks like a secret; only your owner moves it",
        "demote 10: names a topic pepo can't write",
        "op 11: is not an op pepo knows",
    ]


def test_merge_and_retire_take_at_most_a_quarter():
    lines = "\n".join(f"- 2026-12-{i:02d} Fact number {i}" for i in range(1, 9))  # 8 lines: cap 2
    r = [s.ref for s in snapshot(lines)]
    plan = check_ops(
        lines,
        [{"op": "retire", "line": ref, "reason": "stale"} for ref in r[:3]]
        + [{"op": "demote", "range": [r[3], r[7]], "topic": "old-facts"}],
    )
    assert len([s for s in plan.removed if s.ref in r[:3]]) == 2
    assert plan.skipped == ["retire 3: takes out more lines than one tidy-up may"]
    assert len(plan.topics["old-facts"]) == 5  # demote has no cap


def test_apply_writes_memory_dir_first_with_a_backup(tmp_path):
    (tmp_path / "MEMORY.md").write_text(MEMORY)
    (tmp_path / "memory").mkdir()
    (tmp_path / "memory" / "release.md").write_text(
        "# Releases\n- 2026-12-06 Release notes go to #releases\n"
    )
    r = refs()
    plan = check_ops(
        MEMORY,
        [
            {"op": "retire", "line": r["PR 881 is waiting on review round 2"], "reason": "done"},
            {
                "op": "demote",
                "lines": [
                    r["Release steps: tag, build, upload, announce"],
                    r["Release notes go to #releases"],
                ],
                "topic": "release",
            },
            {"op": "retire", "line": r["Rule: never force-push to main"], "reason": "stale"},
        ],
    )
    res = apply_plan(tmp_path, MEMORY, plan, "2026-12-11")
    assert res.error is None and res.retired == 1 and res.demoted == {"release": 2}
    assert len(res.skipped) == 1
    new = (tmp_path / "MEMORY.md").read_text()
    assert "PR 881" not in new and "Release steps" not in new and "Release notes" not in new
    assert "Rule: never force-push to main" in new and "```" in new
    assert new.count("\n") == MEMORY.count("\n") - 3
    backup = tmp_path / "memory" / "MEMORY.md.bak-2026-12-11"
    assert backup.read_text() == MEMORY
    assert (tmp_path / "memory" / "archive.md").read_text() == (
        "# Archive\n- 2026-12-04 PR 881 is waiting on review round 2 · retired (done) 2026-12-11\n"
    )
    # the topic file keeps what it had and gains only the new line
    assert (tmp_path / "memory" / "release.md").read_text() == (
        "# Releases\n- 2026-12-06 Release notes go to #releases\n"
        "- 2026-12-05 Release steps: tag, build, upload, announce\n"
    )
    assert "Tidy-up: retired 1, moved 2 to memory/release.md. Skipped 1" in res.summary()


def test_apply_writes_nothing_when_memory_changed_meanwhile(tmp_path):
    r = refs()
    plan = check_ops(
        MEMORY,
        [{"op": "retire", "line": r["PR 881 is waiting on review round 2"], "reason": "done"}],
    )
    changed = MEMORY.replace("PR 881 is waiting on review round 2", "PR 881 merged")
    (tmp_path / "MEMORY.md").write_text(changed)
    res = apply_plan(tmp_path, MEMORY, plan, "2026-12-11")
    assert res.error and "changed" in res.error
    assert (tmp_path / "MEMORY.md").read_text() == changed
    assert not (tmp_path / "memory").exists()


def test_slots_and_settings():
    s = TidyUp(at="03:00")
    assert due_slot(s, at(2026, 12, 14, 2, 59), TZ) == at(2026, 12, 13, 3)  # last night's
    assert due_slot(s, at(2026, 12, 14, 3, 1), TZ) == at(2026, 12, 14, 3)
    done = TidyUp(last_at=at(2026, 12, 14, 3, 5))
    assert due_slot(done, at(2026, 12, 14, 9), TZ) is None  # once a night
    assert due_slot(done, at(2026, 12, 15, 3, 0), TZ) == at(2026, 12, 15, 3)
    assert due_slot(TidyUp(on=False), at(2026, 12, 14, 4), TZ) is None
    assert patch_tidy_up(s, {"at": "22:30"}).at == "22:30"
    for bad in ({"at": "25:00"}, {"at": "3am"}, {"every": "week"}, {"on": "false"}, {"on": 1}):
        with pytest.raises(RpcError):
            patch_tidy_up(s, bad)


def test_prompt_shows_numbered_memory_and_chats():
    text = tidy_prompt(
        MEMORY,
        [("release", "# Release\n- steps"), ("archive", "- old")],
        [
            tidy_up.TidyChat(
                "Home Chat", [("Owner", "remember: tags are vX.Y\n> quoted"), ("You", "ok")]
            )
        ],
    )
    assert text.startswith(PROMPT_OPENING)
    assert snapshot(MEMORY)[0].ref + " - 2026-12-01 Rule" in text
    assert "## memory/release.md" in text and "- old" in text
    assert "Owner: remember: tags are vX.Y\nYou: ok" in text and "quoted" not in text
    assert "At most 25%" in text and chr(0x2014) not in text


# ---------------------------------------------------------------------------- the nightly run


@pytest.fixture
async def d(tmp_path, monkeypatch):
    monkeypatch.setenv("PEPO_NO_NOTIFY", "1")
    daemon = FakeDaemon.open(tmp_path)
    daemon.register_service("attention", FakeAttention())
    daemon.register_service("chat", PolicyChat(daemon))
    await daemon.setup_modules("bots")
    yield daemon
    import pepo.bots.rpc as bots_rpc

    await bots_rpc.shutdown(daemon)
    daemon.store.conn.close()


async def test_nightly_run_in_a_tool_less_chat_applies_the_reply(d):
    bot = await d.invoke("bot.create", {"name": "scout"})
    folder = d.paths.bot_home(bot.folder)
    (folder / "MEMORY.md").write_text(MEMORY)
    chat: PolicyChat = d.service("chat")
    runner = d.service("bots.tidy_up")
    runner.tz = TZ
    night = at(2026, 12, 14, 3, 10)
    with d.store.tx() as c:  # the bot is older than the first lookback
        c.execute("UPDATE bots SET created_at=? WHERE id=?", (night - 10 * 86_400_000, bot.id))
    assert await runner.tick(night) == []  # no chats since: nothing to tidy
    home = (await d.invoke("bot.chat.open", {"bot": "scout"})).bot_chat
    chat.append_event(home.chat_session_id, "user_message", {"text": "remember: PR 881 merged"})
    chat.append_event(home.chat_session_id, "assistant_text", {"text": "Noted."})
    with d.store.tx() as c:
        c.execute(
            "UPDATE chat_events SET at=? WHERE chat_id=?", (night - 3_600_000, home.chat_session_id)
        )
    assert await runner.tick(night) == [bot.id]
    start = chat.starts[-1]
    assert start["tool_policy"] == "none" and start["title"] == "Tidy up"
    cs, prompt, _ = chat.sends[-1]
    assert prompt.startswith(PROMPT_OPENING) and "Owner: remember: PR 881 merged" in prompt
    r = refs()
    reply = json.dumps(
        [
            {"op": "retire", "line": r["PR 881 is waiting on review round 2"], "reason": "done"},
            {"op": "retire", "line": r["Maya owns the billing service"], "reason": "wrong"},
        ]
    )
    chat.append_event(cs, "assistant_text", {"text": f"```json\n{reply}\n```"})
    await chat.finish_turn(cs)
    assert "PR 881" not in (folder / "MEMORY.md").read_text()
    assert (folder / "memory" / "MEMORY.md.bak-2026-12-14").exists()
    notes = [e.data["text"] for e in chat.events_of(cs, "system")]
    assert notes and notes[-1].startswith("Tidy-up: retired 1.") and "Skipped 1" in notes[-1]
    got = (await d.invoke("bot.get", {"bot": "scout"}))["bot"]
    assert got["tidy_up"]["last_at"] == night
    tidy = d.store.conn.execute("SELECT closed_at FROM bot_chats WHERE kind='tidy'").fetchone()
    assert tidy[0] is not None
    assert await runner.tick(night + 60_000) == []  # once a night


async def test_a_reply_without_ops_keeps_the_chats_for_next_time(d):
    bot = await d.invoke("bot.create", {"name": "scout"})
    folder = d.paths.bot_home(bot.folder)
    (folder / "MEMORY.md").write_text(MEMORY)
    chat: PolicyChat = d.service("chat")
    home = (await d.invoke("bot.chat.open", {"bot": "scout"})).bot_chat
    chat.append_event(home.chat_session_id, "user_message", {"text": "hi"})
    await d.invoke("bot.tidy-up.run", {"bot": "scout"})
    cs = chat.sends[-1][0]
    chat.append_event(cs, "assistant_text", {"text": "I think it all looks fine."})
    await chat.finish_turn(cs)
    assert (folder / "MEMORY.md").read_text() == MEMORY
    note = chat.events_of(cs, "system")[-1].data["text"]
    assert note.startswith("Tidy-up did not apply: the reply had no JSON array")
    got = (await d.invoke("bot.get", {"bot": "scout"}))["bot"]
    assert got["tidy_up"].get("last_at") is None


def test_keep_skip_word_matches_orca():
    assert KEEP_SKIP.endswith("which stays")


async def test_a_bot_made_after_the_night_began_waits_for_the_next_night(d):
    bot = await d.invoke("bot.create", {"name": "scout"})
    chat: PolicyChat = d.service("chat")
    runner = d.service("bots.tidy_up")
    home = (await d.invoke("bot.chat.open", {"bot": "scout"})).bot_chat
    chat.append_event(home.chat_session_id, "user_message", {"text": "hi"})
    made = d.service("bots").get_bot(bot.id).created_at
    runner.tz = None
    assert runner.due(d.service("bots").get_bot(bot.id), made + 60_000) is None
