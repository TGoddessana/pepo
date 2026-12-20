"""Contracts v2.6 (Bots UI): schema 005, display_text/source, posted, activity, overview, steps."""

from __future__ import annotations

import sqlite3

import pytest

from pepo.contracts import connectors as C
from pepo.contracts import rpc
from pepo.contracts.models import BotActivityEntry, BotOverview
from pepo.contracts.steps import STEP_LABEL_MAX, step_label
from pepo.contracts.testing import FakeDaemon


def test_migration_005_bot_activity(tmp_path):
    d = FakeDaemon.open(tmp_path)
    c = d.store.conn
    version = c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
    assert int(version) >= 5
    c.execute("INSERT INTO bots(id,name,folder,created_at,updated_at) VALUES('b','s','s',1,1)")
    c.execute("INSERT INTO bot_activity(id,bot_id,kind,at,data) VALUES('a','b','asked',1,'{}')")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO bot_activity(id,bot_id,kind,at) VALUES('x','b','nope',1)")
    c.execute("DELETE FROM bots WHERE id='b'")
    assert c.execute("SELECT count(*) FROM bot_activity").fetchone()[0] == 0


def test_v26_methods_and_topics():
    assert tuple(map(int, rpc.CONTRACT_VERSION.split("."))) >= (2, 7, 0)
    assert "bot.activity.list" in rpc.METHODS and "bot.overview" in rpc.METHODS
    assert rpc.TOPICS["bot.activity.entry"] is rpc.BotActivityEntryEvent
    assert rpc.TOPICS["bot.activity"] is rpc.BotActivityEvent  # unchanged meaning
    rpc.BotActivityListParams.model_validate({"bot": "scout", "limit": 5, "before": 10})
    with pytest.raises(ValueError):
        rpc.BotActivityListParams.model_validate({"limit": 0})


def test_v26_records():
    e = BotActivityEntry(id="bact_1", bot_id="b", kind="asked", at=1, place_label="#general")
    assert e.is_owner is False
    o = BotOverview(bot_id="b", name="scout")
    assert o.state == "resting" and o.steps == [] and o.next_run is None
    src = C.MessageSource(kind="github", place_label="poor-code#2", is_owner=True)
    assert src.model_dump()["kind"] == "github"
    pd = C.PostedData(
        connector_id="c", kind="slack", ok=False, error="x", origin="turn_end", outbox_id="out_1"
    )
    assert pd.attempts == 1
    t = rpc.BotTemplate(id="t", name="T", category="coding", description="d")
    assert t.connectors == [] and t.watches is None


@pytest.mark.parametrize(
    ("name", "inp", "want"),
    [
        (
            "Bash",
            {"command": "gh api x", "description": "Fetch the README from GitHub"},
            "Fetch the README from GitHub",
        ),
        (
            "Bash",
            {"command": "gh api repos/a/b/readme -H x | head -n 5"},
            "Ran gh api repos/a/b/readme",
        ),
        ("Read", {"file_path": "/a/b/README.md"}, "Read README.md"),
        ("Edit", {"file_path": "/a/b/x.py"}, "Edited x.py"),
        ("Write", {"file_path": "x.txt"}, "Wrote x.txt"),
        ("Grep", {"pattern": "TODO"}, "Searched for TODO"),
        ("WebFetch", {"url": "https://github.com/a"}, "Fetched github.com"),
        ("TodoWrite", {"todos": []}, "Updated the plan"),
        ("mcp__linear__get_issue", {}, "Used linear get_issue"),
        ("Weird", {}, "Weird"),
    ],
)
def test_step_label(name, inp, want):
    assert step_label(name, inp) == want


def test_step_label_is_short_and_ascii():
    s = step_label("Bash", {"description": "word " * 40})
    assert len(s) <= STEP_LABEL_MAX and s.endswith("...") and s.isascii()
    assert step_label("Other", {}, summary="Did a thing") == "Did a thing"
