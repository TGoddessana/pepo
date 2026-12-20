"""`pepo connectors ...` against a real in-process daemon: add, set-token from stdin (never an
argument), list, test, outbox, threads, remove. The Slack API root points at a closed port
(tests/conftest.py), so the connector never reaches anything."""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

from pepo.cli.connectors import parse_settings
from pepo.daemon.testing import running_daemon

PEPO = [sys.executable, "-m", "pepo.cli.main"]


async def pepo(*args: str, stdin: str | None = None) -> tuple[int, str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("PEPO_CALLER", "PEPO_CALLER_TOKEN")}
    proc = await asyncio.create_subprocess_exec(
        *PEPO,
        *args,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate(stdin.encode() if stdin is not None else b"")
    return proc.returncode or 0, out.decode(), err.decode()


def test_parse_settings():
    assert parse_settings(['channels=["C1","C2"]', "label=acme", "n=3"]) == {
        "channels": ["C1", "C2"],
        "label": "acme",
        "n": 3,
    }
    with pytest.raises(SystemExit):
        parse_settings(["novalue"])


async def test_cli_flow(tmp_path):
    secret = "xoxb-cli-secret-0123456789"
    async with running_daemon(tmp_path, modules=["store", "bots", "connectors"]) as (daemon, _):
        code, out, err = await pepo("bot", "create", "--name", "scout")
        assert code == 0, err
        code, out, err = await pepo(
            "connectors",
            "add",
            "--bot",
            "scout",
            "--kind",
            "slack",
            "--owner-id",
            "UOWN",
            "--set",
            'channels=["C1"]',
        )
        assert code == 0, err
        cfg = json.loads(out)
        cid = cfg["id"]
        assert cfg["settings"] == {"channels": ["C1"], "owner_id": "UOWN"}

        code, out, err = await pepo("connectors", "list", "--plain")
        assert code == 0, err
        assert f"! {cid}  Slack  Slack  needs_token (missing: bot_token, app_token)" in out

        # the value comes on stdin; argv has only the id and the token name
        code, out, err = await pepo("connectors", "set-token", cid, "bot_token", stdin=secret)
        assert code == 0, err
        assert secret not in out and secret not in err
        hub = daemon.service("connectors")
        assert hub.tokens.get(cid, "bot_token") == secret
        code, out, err = await pepo("connectors", "set-token", cid, "nope", stdin="x")
        assert code == 2 and "bot_token, app_token" in err
        code, out, err = await pepo("connectors", "set-token", cid, "app_token", stdin="")
        assert code == 2 and "no token given" in err

        code, out, err = await pepo("connectors", "test", cid, "--plain")
        assert code == 1 and "needs_token" in out

        code, out, err = await pepo("connectors", "update", cid, "--disable", "--plain")
        assert code == 0 and f"updated {cid}" in out
        code, out, _ = await pepo("connectors", "list")
        assert json.loads(out)["statuses"][0]["state"] == "off"

        code, out, _ = await pepo("connectors", "outbox", "--plain")
        assert out.strip() == "outbox empty"
        code, out, _ = await pepo("connectors", "threads", "--plain")
        assert code == 0 and out.strip() == ""

        code, out, err = await pepo("connectors", "remove", cid, "--plain")
        assert code == 0 and f"removed {cid}" in out
        assert hub.tokens.get(cid, "bot_token") is None
        code, out, _ = await pepo("connectors", "list", "--plain")
        assert "no connectors" in out
