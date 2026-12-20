"""Lane F end to end on a real daemon: `pepo bot ...` as the owner and from a bot chat (caller
token checked by the daemon), with the fake ChatService standing in for lane E."""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pepo.bots.core_rpc  # noqa: F401  (see note below)
from pepo.bots.core_testing import FakeChatService
from pepo.client import AsyncClient
from pepo.contracts.rpc import RpcError
from pepo.daemon.testing import running_daemon

PEPO = [sys.executable, "-m", "pepo.cli.main"]

# pepo.bots.rpc imports its parts only in setup(), after the daemon picked its handlers, so a
# fresh daemon process serves no bot.* method. Importing core_rpc here registers them for this
# in-process daemon; the integrator fix is to import the parts when pepo.bots.rpc is imported.


async def pepo(*args: str, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    full = {k: v for k, v in os.environ.items() if k not in ("PEPO_CALLER", "PEPO_CALLER_TOKEN")}
    full.update(env or {})
    proc = await asyncio.create_subprocess_exec(
        *PEPO,
        *args,
        env=full,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    return proc.returncode or 0, out.decode(), err.decode()


async def test_cli_owner_and_bot_chat_caller(tmp_path):
    async with running_daemon(tmp_path, modules=["store", "bots"]) as (daemon, sock):
        chat = FakeChatService(daemon)
        daemon.register_service("chat", chat)

        code, out, err = await pepo(
            "bot", "create", "--name", "scout", "--purpose", "Triage bugs in acme/web."
        )
        assert code == 0, err
        bot = json.loads(out)
        home = daemon.paths.bot_home(bot["folder"])
        assert (home / "SOUL.md").read_text() == "Triage bugs in acme/web.\n"
        code, out, err = await pepo("bot", "create", "nova")
        assert code == 0, err

        code, out, _ = await pepo("bot", "list", "--plain")
        assert "scout  bot:scout  claude" in out and "Triage bugs in acme/web." in out

        code, out, err = await pepo("bot", "chat", "open", "--bot", "scout")
        assert code == 0, err
        opened = json.loads(out)
        bc_id = opened["bot_chat"]["id"]
        token = chat.starts[0]["env"]["PEPO_CALLER_TOKEN"]
        as_bot = {"PEPO_CALLER": f"bot-chat:{bc_id}", "PEPO_CALLER_TOKEN": token}

        code, out, err = await pepo("bot", "reply", "--text", "On it.", env=as_bot)
        assert code == 0, err
        notes = chat.events_of(opened["chat"]["id"], "assistant_text")
        assert notes[-1].data == {"text": "On it.", "via": "bot.reply"}

        code, out, err = await pepo("bot", "show", env=as_bot)  # --bot defaults to itself
        assert code == 0, err and json.loads(out)["bot"]["name"] == "scout"
        code, out, err = await pepo("bot", "set", "--bot", "nova", "--model", "x", env=as_bot)
        assert code == 2 and "acts only as itself" in err
        code, out, err = await pepo("bot", "create", "--name", "evil", env=as_bot)
        assert code == 2 and "only the owner" in err

        bad = {**as_bot, "PEPO_CALLER_TOKEN": "forged"}
        code, out, err = await pepo("bot", "reply", "--text", "x", env=bad)
        assert code != 0 and "bad token" in err

        code, out, err = await pepo("bot", "reply", "--text", "x")  # owner: no chat to reply
        assert code == 2 and "bot's chat" in err

        # wake queues while the turn runs, through the owner's chat send
        await pepo("bot", "chat", "send", bc_id, "--text", "first")
        await pepo("bot", "chat", "send", bc_id, "--text", "second")
        assert [t for _, t, _ in chat.sends] == ["first"]
        await chat.finish_turn(opened["chat"]["id"])
        assert [t for _, t, _ in chat.sends] == ["first", "second"]

        code, out, err = await pepo("bot", "pause", "scout", "--plain")
        assert code == 0 and out.strip() == "scout paused"
        code, out, err = await pepo("bot", "chat", "send", bc_id, "--text", "third")
        assert code == 2 and "paused" in err

        code, out, err = await pepo("bot", "chats", "--bot", "scout", "--plain")
        assert bc_id in out and "home" in out

        code, out, err = await pepo("bot", "delete", "scout", "--purge")
        assert code == 0, err
        assert not home.exists()
        code, out, err = await pepo("bot", "delete", "nova")
        assert code == 0 and json.loads(out)["folder_kept"] is True

        c = await AsyncClient(socket_path=sock, client="test").connect()
        try:
            assert (await c.call("bot.list", {}))["bots"] == []
            try:
                await c.call("bot.get", {"bot": "scout"})
                raise AssertionError("expected NOT_FOUND")
            except RpcError as e:
                assert e.code == 1001
        finally:
            await c.close()
