"""Acceptance: a real daemon (pepo.daemon.testing.running_daemon) serving bot.group.* over the
socket, fake chat and bot services (no Claude). A post with @scout wakes scout; scout's reply
mentioning @reviewer wakes reviewer; the owner's Stop prevents further hand-offs. Also drives
`pepo bot group ...` through the CLI.
"""

from __future__ import annotations

import asyncio
import json

from pepo.bots.groups_testing import FakeBots, FakeChat
from pepo.cli.main import main as cli_main
from pepo.client import AsyncClient
from pepo.daemon.testing import running_daemon


async def wait_for(cond, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not cond():
        if loop.time() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


async def test_mention_wakes_reply_hands_off_and_stop_ends_the_chain(tmp_path, capsys):
    async with running_daemon(tmp_path, modules=["store", "bots"]) as (daemon, sock):
        chat = FakeChat(daemon)
        bots = FakeBots(daemon, chat)
        daemon.replace_service("chat", chat)
        daemon.replace_service("bots", bots)
        scout, reviewer, _digest = (bots.add(n) for n in ("scout", "reviewer", "digest"))
        chat.interrupt_ends_turn = False  # reviewer's turn ends by itself after the Stop

        events: list[dict] = []
        c = await AsyncClient(socket_path=sock, client="test").connect(
            lambda topic, seq, data: events.append(data) if topic == "bot.group.message" else None
        )
        await c.subscribe(["bot.group.message"])
        try:
            g = await c.call(
                "bot.group.create",
                {"name": "release", "bots": ["scout", "reviewer", "digest"]},
            )
            posted = await c.call(
                "bot.group.post",
                {"group_id": g["id"], "text": "@scout cut a hotfix, then get it reviewed"},
            )
            assert posted["woke"] == [scout.id]

            def member(bot_id: str) -> dict:
                rt = daemon.service("bot_groups")
                m = next(m for m in rt.db.get(g["id"]).members if m.bot_id == bot_id)
                return m.model_dump()

            await wait_for(lambda: member(scout.id)["turn"] == "working")
            scout_chat = member(scout.id)["chat_session_id"]
            await chat.finish(scout_chat, "PR #881 is up. @reviewer over to you.")

            # the hand-off woke reviewer, in its own member chat
            await wait_for(lambda: member(reviewer.id)["turn"] == "working")
            reviewer_chat = member(reviewer.id)["chat_session_id"]
            assert reviewer_chat and reviewer_chat != scout_chat
            assert "scout mentioned you with @reviewer" in chat.texts_to(reviewer_chat)[0]
            await wait_for(lambda: len(events) >= 2)
            assert events[1]["message"]["mentions"] == [reviewer.id]

            await c.call("bot.group.stop", {"group_id": g["id"]})
            assert chat.interrupted == [reviewer_chat]
            await chat.finish(reviewer_chat, "Two notes. @scout please fix them.")
            await asyncio.sleep(0.05)

            res = await c.call("bot.group.members", {"group_id": g["id"]})
            lines = [(m["author"], m["text"], m["mentions"]) for m in res["messages"]]
            assert lines[-1] == ("bot", "Two notes. @scout please fix them.", [])
            assert len(chat.texts_to(scout_chat)) == 1  # scout was never woken again
            assert {m["turn"] for m in res["group"]["members"]} == {"idle"}

            # the CLI talks to the same daemon (blocking client: run it off the loop)
            code = await asyncio.to_thread(cli_main, ["bot", "group", "list", "--json"])
            assert code == 0
            listed = json.loads(capsys.readouterr().out)
            assert [x["name"] for x in listed["groups"]] == ["release"]
            code = await asyncio.to_thread(
                cli_main,
                ["bot", "group", "post", "--group", "release", "--text", "@digest summary?"],
            )
            out = capsys.readouterr().out
            assert code == 0 and "woke: " in out
            code = await asyncio.to_thread(cli_main, ["bot", "group", "stop", "--group", "release"])
            assert code == 0
            code = await asyncio.to_thread(
                cli_main, ["bot", "group", "members", "--group", "release", "--messages"]
            )
            out = capsys.readouterr().out
            assert "digest" in out and "Stopped." in out
        finally:
            await c.close()
