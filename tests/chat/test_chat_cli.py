"""`pepo chat ...` against a real daemon (the CLI blocks, so it runs in a thread)."""

from __future__ import annotations

import asyncio
import json

from pepo.cli.main import main
from pepo.daemon.testing import running_daemon

from .conftest import wait_until


async def run(capsys, *argv: str) -> str:
    rc = await asyncio.to_thread(main, list(argv))
    assert rc == 0
    return capsys.readouterr().out


async def test_chat_cli_round_trip(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("PEPO_CHAT_FAKE", raising=False)
    work = tmp_path / "w"
    work.mkdir()
    async with running_daemon(tmp_path, modules=["store", "attention", "chat"]) as (d, sock):
        chat = d.service("chat")
        cid = (
            await run(capsys, "chat", "start", "--agent", "fake", "--cwd", str(work), "hi")
        ).strip()
        assert cid.startswith("chat_")
        await wait_until(lambda: chat.status(cid) == "done")
        await run(capsys, "chat", "send", cid, "!bash echo from-cli")
        await wait_until(lambda: chat.status(cid) == "waiting")
        out = await run(capsys, "chat", "history", cid)
        assert "assistant_text: echo: hi" in out
        rid = next(ln.split()[2] for ln in out.splitlines() if "permission_request" in ln)
        await run(capsys, "chat", "respond", cid, rid, "allow_once")
        await wait_until(lambda: chat.status(cid) == "done")
        res = json.loads(await run(capsys, "chat", "history", cid, "--json"))
        texts = [e["data"].get("text") for e in res["events"] if e["kind"] == "tool_result"]
        assert texts == ["from-cli"]
        await run(capsys, "chat", "send", cid, "!sleep 5")
        await wait_until(lambda: chat.status(cid) == "working")
        await run(capsys, "chat", "interrupt", cid)
        assert chat.status(cid) == "interrupted"


def test_start_help_names_the_agents_that_have_a_chat(capsys):
    """The help used to say "claude | fake (token-free test double)" though Codex and the ACP
    agents start here too; the stand-in used by tests is not something to offer."""
    import pytest

    with pytest.raises(SystemExit):
        main(["chat", "start", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "claude (default), codex, or an ACP agent's id from `pepo agent catalog`" in text
    assert "fake" not in text and "test double" not in text
