"""Contracts v2.3 (P3): schema 004, new records, redaction, tool policies."""

from __future__ import annotations

import sqlite3

import pytest

from pepo.chat import tool_policy
from pepo.contracts import automations as A
from pepo.contracts import connectors as C
from pepo.contracts import rpc
from pepo.contracts.models import Bot
from pepo.contracts.testing import FakeDaemon


def test_migration_004_applies_and_keeps_bot_chats(tmp_path):
    d = FakeDaemon.open(tmp_path)
    c = d.store.conn
    assert int(c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]) >= 4
    names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for t in (
        "automations",
        "automation_runs",
        "connectors",
        "external_threads",
        "connector_cursors",
        "access_requests",
        "bot_suggestions",
    ):
        assert t in names
    c.execute("INSERT INTO bots(id,name,folder,created_at,updated_at) VALUES('b','s','s',1,1)")
    c.execute("INSERT INTO chat_sessions(id,cwd,created_at,updated_at) VALUES('c','/',1,1)")
    c.execute(
        "INSERT INTO bot_chats(id,bot_id,chat_session_id,kind,created_at)"
        " VALUES('bc','b','c','look',1)"
    )
    assert c.execute("SELECT tool_policy FROM chat_sessions").fetchone()[0] == "default"
    with pytest.raises(sqlite3.IntegrityError):
        c.execute(
            "INSERT INTO automations(id,name,prompt,dtstart,timezone,created_at,updated_at)"
            " VALUES('a','n','p',1,'UTC',1,1)"
        )  # neither bot nor project


def test_every_method_and_topic_has_models():
    for name, (p, r) in rpc.METHODS.items():
        assert p and r, name
    for name in (
        "automations.create",
        "connectors.set-token",
        "bot.access.approve",
        "bot.suggest",
        "bot.template.list",
    ):
        assert name in rpc.METHODS
    assert tuple(map(int, rpc.CONTRACT_VERSION.split("."))) >= (2, 3, 0)
    assert "automation.run" in rpc.TOPICS and "connector.status" in rpc.TOPICS


def test_bot_defaults_include_look_around_and_tidy_up():
    b = Bot(id="b", name="n", folder="n", created_at=1, updated_at=1)
    assert b.look_around.on and b.look_around.every == "every-4h"
    assert b.tidy_up.at == "03:00"


def test_run_transitions():
    assert A.can_move("pending", "dispatching")
    assert A.can_move("dispatched", "completed")
    assert not A.can_move("completed", "pending")
    assert A.is_final("skipped_missed")
    assert A.once_due_at(A.Once(), 1000) == 1000 + A.WAIT_EXPIRY_MS


def test_event_trigger_aliases():
    t = A.EventTrigger.model_validate(
        {"id": "1", "source": "slack", "event": "mentioned", "in": ["C1"], "from": ["slack:U1"]}
    )
    assert t.in_ == ["C1"] and t.from_ == ["slack:U1"]
    assert t.model_dump(by_alias=True)["in"] == ["C1"]


def test_place_key_and_handle():
    p = C.Place(connector_id="conn_1", kind="slack", workspace="T1", channel="C1", thread="1.2")
    assert p.key == "conn_1|T1|C1|1.2"
    assert C.bot_handle("Scout Bot!") == "scout-bot"


@pytest.mark.parametrize(
    "secret",
    [
        "xoxb-1234567890-abcdefghij",
        "xapp-1-A0123-4567-abcdef0123",
        "123456789:AAH" + "x" * 32,
        "ghp_" + "a" * 36,
        "lin_api_" + "b" * 30,
    ],
)
def test_redact(secret):
    out = C.redact(f"token={secret} ok")
    assert secret not in out and "***" in out
    assert C.redact("Authorization: Bearer abc.def") == "Authorization: Bearer ***"


@pytest.mark.parametrize(
    ("cmd", "ok"),
    [
        ("gh pr view 12 --json title", True),
        ("git log -5 && git status", True),
        ("pepo bot item list --json", True),
        ("pepo bot suggest --title 'x' --ask 'y'", True),
        ("gh pr merge 12", False),
        ("git push", False),
        ("cat a | sh", False),
        ("echo $(whoami)", False),
        ("ls > out.txt", False),
        ("rm -rf /", False),
        ("pepo bot item done 3", False),
        ("find . -delete", False),
        ("gh pr list 2>&1", True),
        # orca's gitReads / rg / date rules (tool-call-side-effects.ts): reads that write or run
        ("git branch -a", True),
        ("git branch", True),
        ("git branch -D main", False),
        ("git branch new-name", False),
        ("git diff --output=x.patch", False),
        ("git diff --ext-diff", False),
        ("git -c core.pager=sh log", False),
        ("git log -O order.txt", False),
        ("rg --pre ./run.sh foo", False),
        ("rg TODO src", True),
        ("date +%F", True),
        ("date -s 12:00", False),
    ],
)
def test_read_only_shell(cmd, ok):
    assert tool_policy.read_only_command(cmd) is ok


def test_policy_decisions():
    assert tool_policy.decide("default", "Bash", {"command": "rm x"}) is None
    assert tool_policy.decide("none", "Read", {})[0] is False
    assert tool_policy.decide("read_only", "Edit", {})[0] is False
    assert tool_policy.decide("read_only", "Grep", {})[0] is True
    assert tool_policy.sdk_tools("none") == []
