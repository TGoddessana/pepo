import asyncio
import shutil

import pytest

import pepo.notify as notify
from pepo.attention import ACTIVITY_TOPIC, Attention
from pepo.client import AsyncClient
from pepo.contracts.models import NeedsYouEntry
from pepo.contracts.runtime import AttentionService
from pepo.contracts.testing import FakeDaemon
from pepo.daemon.testing import running_daemon
from tests.waiting import patience


def entry(kind, ref, at, title=None):
    return NeedsYouEntry(key=f"{kind}:{ref}", kind=kind, ref=ref, title=title or ref, at=at)


@pytest.fixture
async def fake(tmp_path):
    d = FakeDaemon.open(tmp_path)
    await d.setup_modules("notify", "attention")
    return d


async def settle():
    for _ in range(3):
        await asyncio.sleep(0)


async def test_implements_protocol(fake):
    att = fake.service("attention")
    assert isinstance(att, Attention)
    for name in ("add_source", "changed", "record"):
        assert callable(getattr(att, name))
    _: AttentionService = att  # structural


async def test_union_sorted_by_at_and_deduped(fake):
    att = fake.service("attention")
    chat = [entry("permission", "r1", at=30), entry("question", "r2", at=10)]
    items = [entry("item", "u1", at=20), entry("permission", "r1", at=99, title="dup")]
    att.add_source("chat", lambda: chat)
    att.add_source("items", lambda: items)
    await settle()
    assert [e.key for e in att.entries] == ["question:r2", "item:u1", "permission:r1"]
    assert att.entries[-1].title == "r1"  # first source wins on duplicate keys
    ev = fake.events_of("needs_you.changed")
    assert len(ev) == 1 and ev[0]["count"] == 3
    assert [e["key"] for e in ev[0]["entries"]] == ["question:r2", "item:u1", "permission:r1"]


async def test_changed_is_coalesced_and_publishes_only_on_difference(fake):
    att = fake.service("attention")
    rows = [entry("agent", "a1", at=1)]
    att.add_source("agents", lambda: list(rows))
    await settle()
    base = att.recomputes
    n_events = len(fake.events_of("needs_you.changed"))

    for _ in range(100):
        att.changed()
    await settle()
    assert att.recomputes == base + 1
    assert len(fake.events_of("needs_you.changed")) == n_events  # same list: no publish

    rows.append(entry("agent", "a2", at=2))
    for _ in range(10):
        att.changed()
    await settle()
    assert att.recomputes == base + 2
    ev = fake.events_of("needs_you.changed")
    assert len(ev) == n_events + 1 and ev[-1]["count"] == 2


async def test_reads_are_never_stale(fake):
    att = fake.service("attention")
    rows = []
    att.add_source("s", lambda: list(rows))
    await settle()
    rows.append(entry("agent", "x", at=5))
    att.changed()
    # no await: the pending recompute runs on read
    assert [e.key for e in att.entries] == ["agent:x"]


async def test_broken_source_keeps_last_good_entries(fake, caplog):
    att = fake.service("attention")
    state = {"fail": False}

    def src():
        if state["fail"]:
            raise RuntimeError("db hiccup")
        return [entry("item", "i1", at=1)]

    att.add_source("items", src)
    att.add_source("other", lambda: [entry("agent", "a", at=2)])
    await settle()
    state["fail"] = True
    att.changed()
    await settle()
    assert [e.key for e in att.entries] == ["item:i1", "agent:a"]
    assert any("items" in r.getMessage() for r in caplog.records)


async def test_record_activity_and_read_marks(fake, monkeypatch):
    calls = []

    async def fake_run(argv, timeout=5.0):
        calls.append(argv)
        return 0

    monkeypatch.setattr(notify, "run_quiet", fake_run)
    att = fake.service("attention")
    a = att.record(kind="done", subject="agent:ag_1", title="wk-1 finished", body="all green")
    b = att.record(kind="needs_you", subject="item:u1", title="scout asks", notify=False)
    await settle()
    assert calls == []  # PEPO_NO_NOTIFY=1 (conftest)

    got = att.list_activity()
    assert [e.id for e in got] == [b.id, a.id]
    assert [e.id for e in att.list_activity(kind="done")] == [a.id]
    assert att.mark_read([a.id, "act_missing"]) == 1
    assert [e.id for e in att.list_activity(unread_only=True)] == [b.id]
    ev = fake.events_of(ACTIVITY_TOPIC)
    assert [e["unread"] for e in ev] == [1, 2, 1]
    assert ev[0]["entry"]["title"] == "wk-1 finished"
    assert ev[-1]["read_ids"] == [a.id, "act_missing"]


async def test_record_notifies_when_enabled(fake, monkeypatch):
    calls = []

    async def fake_run(argv, timeout=5.0):
        calls.append(argv)
        return 0

    monkeypatch.setattr(notify, "run_quiet", fake_run)
    monkeypatch.delenv("PEPO_NO_NOTIFY")
    monkeypatch.setattr(
        notify, "desktop_command", lambda t, b=None, platform=None, **kw: ["true", t]
    )
    att = fake.service("attention")
    att.record(kind="failed", subject="dispatch:d1", title="worker failed")
    att.record(kind="done", subject="agent:a", title="quiet", notify=False)
    await fake.service("notify").drain()
    assert calls == [["true", "worker failed"]]


def test_desktop_commands_pass_text_as_argv():
    title, body = 'he said "hi" \\ end', "line'2"
    mac = notify.desktop_command(title, body, platform="darwin")
    assert mac[0] == "osascript" and mac[-2:] == [title, body]
    assert all(title not in part for part in mac[:-2])
    assert notify.desktop_command("t", platform="win32") == []
    if shutil.which("notify-send"):
        assert notify.desktop_command("t", "b", platform="linux")[-2:] == ["t", "b"]


# ---------------------------------------------------------------- real daemon


async def test_needs_you_and_activity_over_socket(tmp_path):
    async with running_daemon(tmp_path) as (d, sock):
        att = d.service("attention")
        events = []
        c = await AsyncClient(socket_path=sock, client="test").connect(
            lambda t, s, data: events.append((t, data))
        )
        await c.subscribe(["needs_you.changed"])
        att.add_source("t", lambda: [entry("question", "q1", at=7)])
        for _ in patience():
            if events:
                break
            await asyncio.sleep(0.01)
        assert events[0][1]["count"] == 1
        assert [e["key"] for e in (await c.call("needs_you.list"))["entries"]] == ["question:q1"]
        assert (await c.call("system.status"))["needs_you"] == 1

        rec = att.record(kind="done", subject="agent:a", title="done!")
        lst = await c.call("activity.list", {"unread_only": True})
        assert [e["id"] for e in lst["entries"]] == [rec.id]
        assert await c.call("activity.read", {"ids": [rec.id]}) == {"ok": True}
        assert (await c.call("activity.list", {"unread_only": True}))["entries"] == []
        await c.close()
