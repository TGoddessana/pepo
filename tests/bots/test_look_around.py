"""Lane N: Look around slots, the read-only look chat, `pepo bot suggest` and Suggestions (FakeDaemon
with a fake ChatService, the real chat service with the fake agent, and a real daemon socket)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from pepo.bots import look_around
from pepo.bots.look_around import PROMPT_OPENING, due_slot, look_prompt, patch_look_around
from pepo.bots.suggestions import REFUSALS, suggestion_key
from pepo.chat.tool_policy import DENY_READ_ONLY
from pepo.client import AsyncClient
from pepo.contracts.models import LookAround
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.testing import FakeDaemon
from pepo.daemon.testing import running_daemon
from tests.bots.test_access import PolicyChat
from tests.chat.conftest import FakeAttention, wait_until
from tests.pty._server import short_socket_dir
from tests.waiting import patience

pytestmark = pytest.mark.filterwarnings("ignore::claude_agent_sdk.CanUseToolShadowedWarning")

TZ = ZoneInfo("Asia/Seoul")
H = 60 * 60_000
DAY = 24 * H


def at(y: int, mo: int, d: int, h: int, mi: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=TZ).timestamp() * 1000)


MON = (2026, 12, 14)  # a Monday
SAT = (2026, 12, 12)
LONG_AGO = at(2026, 11, 1, 9)


def test_dates_are_the_weekdays_the_tests_assume():
    assert datetime(*MON, tzinfo=TZ).weekday() == 0 and datetime(*SAT, tzinfo=TZ).weekday() == 5


# ---------------------------------------------------------------------------- slot math


def slot(setting: LookAround, now: int, armed: int | None = LONG_AGO) -> int | None:
    return due_slot(setting, now=now, armed_at=armed, tz=TZ)


def test_latest_preset_hour_today_is_due():
    s = LookAround()
    assert slot(s, at(*MON, 13, 30)) == at(*MON, 12)
    assert slot(s, at(*MON, 20, 5)) == at(*MON, 20)
    assert slot(s, at(*MON, 7, 59)) is None  # before 8: yesterday's 20:00 is never caught up
    assert slot(LookAround(every="twice-daily"), at(*MON, 17)) == at(*MON, 13)
    assert slot(LookAround(every="mornings"), at(*MON, 23)) == at(*MON, 8)
    assert slot(LookAround(on=False), at(*MON, 13)) is None


def test_weekdays_only():
    assert slot(LookAround(), at(*SAT, 13)) is None
    assert slot(LookAround(weekdays_only=False), at(*SAT, 13)) == at(*SAT, 12)


def test_never_before_since_and_once_per_slot():
    s = LookAround(since=at(*MON, 12, 30))  # turned on after the 12:00 slot
    assert slot(s, at(*MON, 13)) is None
    assert slot(s, at(*MON, 16, 1)) == at(*MON, 16)
    looked = LookAround(last_at=at(*MON, 12, 2))
    assert slot(looked, at(*MON, 13)) is None  # this slot already ran
    assert slot(looked, at(*MON, 16, 1)) == at(*MON, 16)
    look_now = LookAround(last_at=at(*MON, 11, 30))  # a Look now just before stands in
    assert slot(look_now, at(*MON, 12, 10)) is None
    earlier = LookAround(last_at=at(*MON, 10, 0))
    assert slot(earlier, at(*MON, 12, 10)) == at(*MON, 12)


def test_first_look_waits_one_interval_after_the_first_conversation():
    assert slot(LookAround(), at(*MON, 13), armed=None) is None
    assert slot(LookAround(), at(*MON, 13), armed=at(*MON, 9)) is None  # 9 + 4h > 12
    assert slot(LookAround(), at(*MON, 16, 1), armed=at(*MON, 9)) == at(*MON, 16)


def test_patch_turning_on_stamps_since_and_checks_fields():
    off = LookAround(on=False)
    on = patch_look_around(off, {"on": True, "focus": "flaky CI"}, 1234)
    assert on.on and on.since == 1234 and on.focus == "flaky CI"
    again = patch_look_around(on, {"every": "every-2h"}, 9999)
    assert again.since == 1234 and again.every == "every-2h"  # staying on keeps since
    for bad in ({"every": "hourly"}, {"focus": "x" * 501}, {"since": 1}):
        with pytest.raises(RpcError):
            patch_look_around(on, bad, 1)
    # on / weekdays_only are booleans: the text "false" must not turn Look around on
    for bad in ({"on": "false"}, {"on": 0}, {"weekdays_only": "no"}, {"on": None}):
        with pytest.raises(RpcError):
            patch_look_around(off, bad, 1)


def test_prompt_names_pepo_reads_and_history():
    text = look_prompt(
        "", {"open": ["Review PR 12"], "started": ["Fix CI"], "dismissed": ["Rename repo"]}
    )
    assert text.startswith(PROMPT_OPENING)
    assert "pepo bot suggest --title" in text and "pepo bot item list|show" in text
    assert "Anything waiting on your owner" in text  # default focus
    assert "- Review PR 12" in text and "- Fix CI" in text and "- Rename repo" in text
    assert "NO_REPLY" in text and "\n\n\n" not in text and "orca" not in text.lower()
    assert "Look for: flaky CI" in look_prompt("flaky CI", {})
    assert chr(0x2014) not in text


def test_suggestion_keys():
    a = suggestion_key("Review", "https://github.com/acme/web/pull/12/files#r1")
    b = suggestion_key("Other title", "https://www.github.com/acme/web/pull/12")
    assert a == b == "link:github.com/acme/web/pull/12"
    assert suggestion_key("  Fix   CI ", None) == suggestion_key("fix ci", None)


# ---------------------------------------------------------------------------- runner (fake chat)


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


async def armed_bot(d: FakeDaemon, name: str = "scout", agent: str = "claude") -> str:
    bot = await d.invoke("bot.create", {"name": name, "agent": agent})
    await d.invoke("bot.chat.open", {"bot": name})
    with d.store.tx() as c:  # its first conversation was long ago
        c.execute("UPDATE bot_chats SET created_at=? WHERE bot_id=?", (LONG_AGO, bot.id))
    return bot.id


def runner(d: FakeDaemon) -> look_around.LookAroundRunner:
    r = d.service("bots.look_around")
    r.tz = TZ
    return r


def look_chats(d: FakeDaemon, bot_id: str) -> list[dict]:
    rows = d.store.conn.execute(
        "SELECT * FROM bot_chats WHERE bot_id=? AND kind='look' ORDER BY created_at", (bot_id,)
    ).fetchall()
    return [dict(r) for r in rows]


async def test_tick_starts_one_read_only_look_per_slot(d):
    bot_id = await armed_bot(d)
    await d.invoke("bot.update", {"bot": "scout", "look_around": {"focus": "flaky CI"}})
    chat: PolicyChat = d.service("chat")
    r = runner(d)
    now = at(*MON, 12, 3)
    assert await r.tick(now) == [bot_id]
    assert await r.tick(now + 60_000) == []  # same slot, and a look is running anyway
    [look] = look_chats(d, bot_id)
    assert look["title"] == "Look around" and look["closed_at"] is None
    start = chat.starts[-1]
    assert start["tool_policy"] == "read_only" and start["env"]["PEPO_CALLER"] == (
        f"bot-chat:{look['id']}"
    )
    assert (
        d.store.conn.execute(
            "SELECT tool_policy FROM chat_sessions WHERE id=?", (look["chat_session_id"],)
        ).fetchone()[0]
        == "read_only"
    )
    cs, text, author = chat.sends[-1]
    assert cs == look["chat_session_id"] and author == "pepo"
    assert text.startswith(PROMPT_OPENING) and "Look for: flaky CI" in text
    bot = (await d.invoke("bot.get", {"bot": "scout"}))["bot"]
    assert bot["look_around"]["last_at"] == now
    # the turn ends: the look chat closes
    await chat.finish_turn(cs)
    assert look_chats(d, bot_id)[0]["closed_at"] is not None
    assert await r.tick(now + 2 * 60_000) == []  # this slot is done
    assert await r.tick(at(*MON, 16, 1)) == [bot_id]


async def test_paused_off_and_unarmed_bots_skip(d):
    await armed_bot(d, "paused")
    await d.invoke("bot.pause", {"bot": "paused"})
    await armed_bot(d, "off")
    await d.invoke("bot.update", {"bot": "off", "look_around": {"on": False}})
    await d.invoke("bot.create", {"name": "fresh"})  # never talked to
    # an agent pepo cannot hold to reads (v2.14: Codex can be, an ACP agent cannot)
    await armed_bot(d, "gemini", agent="gemini")
    assert await runner(d).tick(at(*MON, 12, 3)) == []
    with pytest.raises(RpcError):
        await d.invoke("bot.look-around.run", {"bot": "paused"})


async def test_bot_suggest_from_the_look_chat_and_refusals(d):
    bot_id = await armed_bot(d)
    await d.invoke("bot.create", {"name": "nova"})
    chat: PolicyChat = d.service("chat")
    await d.invoke("bot.look-around.run", {"bot": "scout"})
    [look] = look_chats(d, bot_id)
    as_look = f"bot-chat:{look['id']}"
    s = await d.invoke(
        "bot.suggest",
        {"title": "Fix flaky test", "why": "CI failed twice", "ask": "Please fix it"},
        caller=as_look,
    )
    assert s.bot_id == bot_id and s.status == "new"
    assert d.events_of("bot.suggestion.changed")[-1]["suggestion"]["id"] == s.id
    # the same thing twice in one look is refused
    with pytest.raises(RpcError) as ei:
        await d.invoke(
            "bot.suggest", {"title": "fix  flaky test", "ask": "Fix it today"}, caller=as_look
        )
    assert ei.value.data["code"] == "repeated"

    home = (await d.invoke("bot.chat.open", {"bot": "scout"})).bot_chat
    for caller in (f"bot-chat:{home.id}", "terminal:t1"):
        with pytest.raises(RpcError) as ei:
            await d.invoke("bot.suggest", {"title": "x", "ask": "y"}, caller=caller)
        assert ei.value.message == REFUSALS["not_a_look"]
    with pytest.raises(RpcError) as ei:
        await d.invoke("bot.suggest", {"title": "x", "ask": "y", "bot": "nova"}, caller=as_look)
    assert ei.value.data["code"] == "not_self"
    with pytest.raises(RpcError) as ei:
        await d.invoke("bot.suggest", {"title": "x" * 81, "ask": "y"}, caller=as_look)
    assert ei.value.code == ErrorCode.INVALID_PARAMS
    with pytest.raises(RpcError) as ei:
        await d.invoke(
            "bot.suggest",
            {"title": "Rotate key", "ask": "use xoxb-1234567890-abcdefgh"},
            caller=as_look,
        )
    assert ei.value.data["code"] == "secret"
    with pytest.raises(RpcError) as ei:
        await d.invoke(
            "bot.suggest",
            {"title": "See", "ask": "y", "link": "https://x.test/a?access_token=1"},
            caller=as_look,
        )
    assert ei.value.data["code"] == "secret"
    # up to five per look
    for i in range(4):
        await d.invoke("bot.suggest", {"title": f"Step {i}", "ask": "go"}, caller=as_look)
    with pytest.raises(RpcError) as ei:
        await d.invoke("bot.suggest", {"title": "Step 9", "ask": "go"}, caller=as_look)
    assert ei.value.data["code"] == "full"
    # the owner: needs a bot, then may add by hand
    with pytest.raises(RpcError):
        await d.invoke("bot.suggest", {"title": "Mine", "ask": "go"})
    mine = await d.invoke("bot.suggest", {"title": "Mine", "ask": "go", "bot": "scout"})
    assert mine.bot_id == bot_id
    # the look finishes: what it did not suggest this time (the owner's) is replaced
    await chat.finish_turn(look["chat_session_id"])
    listed = await d.invoke("bot.suggestion.list", {"bot": "scout"})
    titles = {x.title for x in listed.suggestions}
    assert "Mine" not in titles and "Fix flaky test" in titles and len(titles) == 5
    gone = [e for e in d.events_of("bot.suggestion.changed") if e.get("removed")]
    assert [e["suggestion"]["title"] for e in gone] == ["Mine"]
    assert listed.looked_at[bot_id] > 0
    # a closed look chat cannot suggest any more
    with pytest.raises(RpcError):
        await d.invoke("bot.suggest", {"title": "Late", "ask": "go"}, caller=as_look)
    # the next look suggests the same thing again: it keeps its id and age; the rest go
    await d.invoke("bot.look-around.run", {"bot": "scout"})
    look2 = look_chats(d, bot_id)[-1]
    again = await d.invoke(
        "bot.suggest",
        {"title": "fix  flaky test", "ask": "Fix it today"},
        caller=f"bot-chat:{look2['id']}",
    )
    assert again.id == s.id and again.ask == "Fix it today" and again.created_at == s.created_at
    await chat.finish_turn(look2["chat_session_id"])
    listed = await d.invoke("bot.suggestion.list", {"bot": "scout"})
    assert [x.id for x in listed.suggestions] == [s.id]


async def test_start_sends_the_ask_home_as_the_owner_and_dismiss_blocks_it(d):
    bot_id = await armed_bot(d)
    chat: PolicyChat = d.service("chat")
    s = await d.invoke(
        "bot.suggest", {"title": "Review PR 12", "ask": "Review PR 12", "bot": bot_id}
    )
    started = await d.invoke("bot.suggestion.start", {"id": s.id})
    assert started.status == "started" and started.decided_at
    home = (await d.invoke("bot.get", {"bot": "scout"}))["bot"]["home_chat_id"]
    home_cs = d.service("bots").ctl.bot_chat(home).chat_session_id
    assert chat.sends[-1] == (home_cs, "Review PR 12", "owner")
    with pytest.raises(RpcError) as ei:
        await d.invoke("bot.suggestion.start", {"id": s.id})
    assert ei.value.code == ErrorCode.BAD_STATE
    t = await d.invoke("bot.suggest", {"title": "Rename repo", "ask": "rename", "bot": bot_id})
    out = await d.invoke("bot.suggestion.dismiss", {"id": t.id})
    assert out.status == "dismissed"
    with pytest.raises(RpcError) as ei:
        await d.invoke("bot.suggest", {"title": "rename  REPO", "ask": "again", "bot": bot_id})
    assert ei.value.data["code"] == "dismissed"
    hist = d.service("bots.suggestions").history(bot_id, out.decided_at + 1)
    assert hist == {"open": [], "started": ["Review PR 12"], "dismissed": ["Rename repo"]}
    # only the owner starts or dismisses
    look_bc = (await d.invoke("bot.chat.open", {"bot": "scout"})).bot_chat
    u = await d.invoke("bot.suggest", {"title": "Other", "ask": "x", "bot": bot_id})
    with pytest.raises(RpcError):
        await d.invoke("bot.suggestion.start", {"id": u.id}, caller=f"bot-chat:{look_bc.id}")


async def test_open_suggestions_expire_after_three_days(d):
    bot_id = await armed_bot(d)
    s = await d.invoke("bot.suggest", {"title": "Old", "ask": "x", "bot": bot_id})
    with d.store.tx() as c:
        c.execute(
            "UPDATE bot_suggestions SET created_at=? WHERE id=?", (s.created_at - 4 * DAY, s.id)
        )
    assert (await d.invoke("bot.suggestion.list", {})).suggestions == []


async def test_stale_look_chats_close_at_setup(tmp_path):
    daemon = FakeDaemon.open(tmp_path)
    daemon.register_service("chat", PolicyChat(daemon))
    await daemon.setup_modules("bots")
    bot_id = await armed_bot(daemon)
    await daemon.invoke("bot.look-around.run", {"bot": "scout"})
    assert look_chats(daemon, bot_id)[0]["closed_at"] is None
    import pepo.bots.rpc as bots_rpc

    await bots_rpc.shutdown(daemon)
    again = FakeDaemon(paths=daemon.paths, store=daemon.store)
    again.register_service("chat", PolicyChat(again))
    await again.setup_modules("bots")
    assert look_chats(again, bot_id)[0]["closed_at"] is not None
    await bots_rpc.shutdown(again)


# ---------------------------------------------------------------------------- real chat, fake agent


@pytest.fixture
async def real(tmp_path, monkeypatch):
    sock = short_socket_dir()
    monkeypatch.setenv("PEPO_SOCKET", str(sock / "s.sock"))
    monkeypatch.setenv("PEPO_NO_NOTIFY", "1")
    monkeypatch.delenv("PEPO_CHAT_FAKE", raising=False)
    daemon = FakeDaemon.open(tmp_path)
    daemon.register_service("attention", FakeAttention())
    await daemon.setup_modules("chat", "bots")
    yield daemon
    import pepo.bots.rpc as bots_rpc
    import pepo.chat.rpc as chat_rpc

    await bots_rpc.shutdown(daemon)
    await chat_rpc.shutdown(daemon)
    daemon.store.conn.close()


async def test_look_chat_reads_but_every_write_is_refused(real, monkeypatch):
    d = real
    bot = await d.invoke(
        "bot.create", {"name": "scout", "agent": "fake", "permission_mode": "bypassPermissions"}
    )
    folder = d.paths.bot_home(bot.folder)
    monkeypatch.setattr(
        look_around,
        "look_prompt",
        lambda focus, history: "!bash ls SOUL.md\n!bash touch hacked.txt\n!say NO_REPLY",
    )
    bc = await d.service("bots.look_around").run(d.service("bots").get_bot(bot.id))
    cs = bc.chat_session_id
    session = d.service("chat").get(cs)
    # a policy chat runs in "default" mode even for a Full access bot: every call is decided
    assert session.tool_policy == "read_only" and session.permission_mode == "default"

    def closed() -> bool:
        r = d.store.conn.execute("SELECT closed_at FROM bot_chats WHERE id=?", (bc.id,)).fetchone()
        return r[0] is not None

    await wait_until(closed, timeout=10)
    rows = d.store.conn.execute(
        "SELECT kind, data FROM chat_events WHERE chat_id=? ORDER BY seq", (cs,)
    ).fetchall()
    results = [json.loads(r["data"]) for r in rows if r["kind"] == "tool_result"]
    assert results[0]["is_error"] is False and "SOUL.md" in results[0]["text"]
    assert results[1]["is_error"] is True and DENY_READ_ONLY in results[1]["text"]
    assert not (folder / "hacked.txt").exists()
    assert not [r for r in rows if r["kind"] == "permission_request"]  # never asked, decided


# ---------------------------------------------------------------------------- real daemon + CLI


async def test_pepo_bot_suggest_through_the_socket_from_a_look_chat(tmp_path, monkeypatch):
    """The fake agent runs `pepo bot suggest` from its look chat; the daemon checks its caller
    token and kind, stores the suggestion, and the owner starts it from the CLI."""
    monkeypatch.delenv("PEPO_CHAT_FAKE", raising=False)
    bin_dir = str(Path(sys.executable).parent)
    monkeypatch.setenv("PATH", bin_dir + os.pathsep + os.environ.get("PATH", ""))
    script = (
        "!bash pepo bot suggest --title 'Fix flaky login test' --why 'CI failed twice today' "
        "--ask 'Please fix the flaky login test' --link https://github.com/acme/web/pull/12\n"
        "!bash pepo bot create --name evil\n"
        "!say NO_REPLY"
    )
    monkeypatch.setattr(look_around, "look_prompt", lambda focus, history: script)
    async with running_daemon(tmp_path, modules=["store", "attention", "chat", "bots"]) as (
        daemon,
        sock,
    ):
        c = AsyncClient(socket_path=sock, client="test")
        await c.connect()
        try:
            await c.call(
                "bot.create",
                {"name": "scout", "agent": "fake", "permission_mode": "bypassPermissions"},
            )
            await c.call("bot.look-around.run", {"bot": "scout"})

            async def listed() -> list:
                return (await c.call("bot.suggestion.list", {"bot": "scout"}))["suggestions"]

            for _ in patience():
                if await listed():
                    break
                await asyncio.sleep(0.05)
            [s] = await listed()
            assert s["title"] == "Fix flaky login test"
            assert s["link"] == "https://github.com/acme/web/pull/12"
            bots = (await c.call("bot.list", {}))["bots"]
            assert [b["name"] for b in bots] == ["scout"]  # the write was refused
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "pepo.cli.main",
                "bot",
                "suggestions",
                "start",
                s["id"],
                "--plain",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await proc.communicate()
            assert proc.returncode == 0, err.decode()
            assert out.decode().strip() == "started: Fix flaky login test"
        finally:
            await c.close()


async def test_ticks_come_from_the_automations_service_when_it_is_there(tmp_path):
    class FakeAutomations:
        def __init__(self) -> None:
            self.listeners: list = []

        def add_tick_listener(self, fn) -> None:
            self.listeners.append(fn)

    daemon = FakeDaemon.open(tmp_path)
    daemon.register_service("chat", PolicyChat(daemon))
    await daemon.setup_modules("bots")
    autos = FakeAutomations()
    daemon.register_service("automations", autos)  # set up after bots, as in SETUP_ORDER
    seen: list[tuple[str, int]] = []

    async def look(now: int) -> None:
        seen.append(("look", now))

    async def tidy(now: int) -> None:
        seen.append(("tidy", now))

    ticks = daemon.service("bots.ticks")
    ticks.fns = [look, tidy]
    await wait_until(lambda: autos.listeners, timeout=3)
    assert ticks.source == "automations"
    await autos.listeners[0](123)
    assert seen == [("look", 123), ("tidy", 123)]
    import pepo.bots.rpc as bots_rpc

    await bots_rpc.shutdown(daemon)
    await autos.listeners[0](456)  # stopped: no more runs
    assert len(seen) == 2
