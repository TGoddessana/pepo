"""Stats & Usage (docs/11 section 2): the parsers on synthetic records in the agents' real
formats, the scan (incremental, deduplicated), the questions, the counters and plan usage."""

from __future__ import annotations

import json
import sqlite3
import time

import pytest

from pepo.contracts import p5_data as c
from pepo.contracts.rpc import RpcError
from pepo.contracts.testing import FakeDaemon
from pepo.settings import update_settings
from pepo.usage import records, statusline
from pepo.usage.pricing import claude_cost, claude_model_key, codex_cost, codex_model_key
from pepo.usage.records import CodexContext, codex_delta, parse_claude_line, parse_codex_line

from . import fixtures as fx

NOW = int(time.time() * 1000)
HOUR = 3_600_000


async def daemon(tmp_path, *enabled: str) -> FakeDaemon:
    d = FakeDaemon.open(tmp_path)
    if enabled:
        update_settings(d.paths, {"usage_enabled": {name: True for name in enabled}})
    await d.setup_modules("accounts", "usage")
    return d


# ---------------------------------------------------------------- pricing (orca's tables)


def test_model_names_follow_orca():
    assert claude_model_key("claude-3-5-sonnet-20241022") == "claude-sonnet-3-5"
    assert claude_model_key("claude-sonnet-4-5-20250929") == "claude-sonnet-4-5"
    assert claude_model_key("claude-opus-4.0") == "claude-opus-4"
    assert claude_model_key("claude-haiku-4-5[1m]") == "claude-haiku-4-5"
    assert claude_model_key("model_placeholder_m26") == "claude-opus-4-6"
    assert claude_model_key("claude-opus-9") is None  # unknown versions stay unpriced
    assert codex_model_key("gpt-5-codex") == "gpt-5"
    assert codex_model_key("gpt-5.1-codex-max-high") == "gpt-5.1-codex-max"
    assert codex_model_key("gpt-5.5 (high)") == "gpt-5.5"
    assert codex_model_key("gpt-5.5 (preview)") is None
    assert codex_model_key("gpt-5.4-2026-01-01") == "gpt-5.4"
    assert codex_model_key("gpt-6.1-terra-x") is None  # exact names only for these


def test_costs():
    # sonnet 4.5: 3 in, 15 out, 0.3 cache read, 3.75 write (5m), 6 write (1h) per million
    cost = claude_cost(
        "claude-sonnet-4-5", input_=1_000_000, output=1_000_000, cache_read=1_000_000,
        cache_write=1_000_000, cache_write_1h=400_000,
    )  # fmt: skip
    assert cost == pytest.approx(3 + 15 + 0.3 + 0.6 * 3.75 + 0.4 * 6)
    long = claude_cost(
        "claude-sonnet-4-5", input_=1_000_000, output=0, cache_read=0, cache_write=0,
        long_context=True,
    )  # fmt: skip
    assert long == pytest.approx(6)
    # codex: cached tokens are part of input and billed at the cached rate
    assert codex_cost("gpt-5", input_=1_000_000, cached_input=400_000, output=100_000) == (
        pytest.approx(0.6 * 1.25 + 0.4 * 0.125 + 0.1 * 10)
    )
    assert codex_cost("mystery", input_=1, cached_input=0, output=1) is None


# ---------------------------------------------------------------- claude lines


def test_claude_line_rules():
    line = json.dumps(fx.claude_assistant("s1", "/work/app", NOW, "done"))
    ev = parse_claude_line(line, "fallback", "nokey")
    assert ev is not None
    assert (ev.input, ev.output, ev.cache_read, ev.cache_write, ev.cache_write_1h) == (
        100,
        50,
        1000,
        200,
        50,
    )
    assert ev.event_key == f"msg_s1_{NOW}:req_s1_{NOW}" and ev.session_id == "s1"
    assert ev.cwd == "/work/app" and ev.cost_usd is not None
    # user lines, lines without tokens and broken lines carry no usage
    assert (
        parse_claude_line(json.dumps(fx.claude_user("s1", "/w", NOW, "assistant?")), "f", "k")
        is None
    )
    empty = fx.claude_assistant("s1", "/w", NOW, "x", usage={"input_tokens": 0, "output_tokens": 0})
    assert parse_claude_line(json.dumps(empty), "f", "k") is None
    assert parse_claude_line('{"type": "assistant", broken', "f", "k") is None
    # no message id: the row's uuid, then the caller's fallback key
    rec = fx.claude_assistant("s1", "/w", NOW, "x")
    del rec["message"]["id"], rec["requestId"]
    assert parse_claude_line(json.dumps(rec), "f", "k").event_key == f"uuid:a-s1-{NOW}"
    del rec["uuid"]
    assert parse_claude_line(json.dumps(rec), "f", "k").event_key == "k"
    # a 1h cache write never exceeds the whole cache write
    odd = fx.claude_assistant(
        "s1",
        "/w",
        NOW,
        "x",
        usage={
            "input_tokens": 1,
            "cache_creation_input_tokens": 10,
            "cache_creation": {"ephemeral_1h_input_tokens": 99},
        },
    )
    assert parse_claude_line(json.dumps(odd), "f", "k").cache_write_1h == 10


def test_claude_long_context_is_per_request():
    usage = {"input_tokens": 150_000, "output_tokens": 10, "cache_read_input_tokens": 60_000}
    ev = parse_claude_line(
        json.dumps(fx.claude_assistant("s", "/w", NOW, "x", usage=usage)), "f", "k"
    )
    assert ev.long_context is True  # 210k prompt on sonnet 4.5 (threshold 200k)
    assert ev.cost_usd == pytest.approx((150_000 * 6 + 10 * 22.5 + 60_000 * 0.6) / 1e6)


# ---------------------------------------------------------------- codex lines


def test_codex_delta_cases():
    u = fx.codex_usage
    a = records._raw(u(100, 10, 20))
    b = records._raw(u(300, 30, 50))
    step = records._raw(u(200, 20, 30))
    assert codex_delta(b, step, a) == ("event", step, b)  # last step is what was billed
    assert codex_delta(a, None, a) is None  # nothing new
    kind, delta, nxt = codex_delta(b, None, a)  # totals only: the difference
    assert kind == "event" and delta["input"] == 200 and delta["output"] == 30 and nxt == b
    assert codex_delta(a, None, b) == ("baseline", None, a)  # totals went down: a new baseline
    assert codex_delta(None, step, a)[2]["input"] == 300  # last only: totals move on
    assert codex_delta(None, None, a) is None


def test_codex_file_lines_and_rate_limits(tmp_path):
    limits = {
        "primary": {"used_percent": 42.5, "window_minutes": 300, "resets_in_seconds": 600},
        "secondary": {
            "used_percent": 7,
            "window_minutes": 10080,
            "resets_at": (NOW + HOUR) // 1000,
        },
        "plan_type": "plus",
    }
    path = fx.codex_session(
        tmp_path,
        "0199aaaa-0000-7000-8000-000000000001",
        "/work/app",
        NOW - HOUR,
        [("fix the bug", "fixed"), ("add a test", "added")],
        limits=limits,
    )
    ctx = CodexContext()
    events = [ev for line in path.read_text().splitlines() if (ev := parse_codex_line(line, ctx))]
    assert [(e.input, e.cache_read, e.output, e.reasoning) for e in events] == [
        (1000, 400, 200, 50),
        (1100, 400, 200, 50),
    ]
    assert events[0].model == "gpt-5.1-codex" and events[0].cwd == "/work/app"
    assert events[0].session_id == "0199aaaa-0000-7000-8000-000000000001"
    assert events[0].event_key.startswith("turn-0199aaaa-0000-7000-8000-000000000001-0|")
    windows, plan = records.codex_windows(ctx.limits["rate_limits"], ctx.limits["at"])
    assert plan == "plus"
    assert [(w["name"], w["used_percent"], w["window_minutes"]) for w in windows] == [
        ("session", 42.5, 300),
        ("weekly", 7.0, 10080),
    ]
    assert windows[0]["resets_at"] == ctx.limits["at"] + 600_000
    assert windows[1]["resets_at"] == (NOW + HOUR) // 1000 * 1000
    # the context survives a round trip, so the next scan goes on from here
    again = CodexContext.load(json.loads(json.dumps(ctx.dump())))
    assert again.previous == ctx.previous and again.model == "gpt-5.1-codex"


# ---------------------------------------------------------------- scanning


async def test_tracking_is_off_until_enabled(tmp_path):
    d = await daemon(tmp_path)
    fx.claude_session(
        d.paths.agent_home / ".claude", "s1", "/work/app", NOW - HOUR, [("hi", "hello")]
    )
    states = (await d.invoke("usage.refresh", {})).scan
    assert [s.enabled for s in states] == [False, False, False, False]
    snap = await d.invoke("usage.summary", {})
    assert snap.summary.turns == 0 and not any(s.has_data for s in snap.scan)
    # an agent cannot turn it on, the owner can
    with pytest.raises(RpcError):
        await d.invoke(
            "usage.set-enabled", {"provider": "claude", "enabled": True}, caller="terminal:t1"
        )
    states = (await d.invoke("usage.set-enabled", {"provider": "claude", "enabled": True})).scan
    assert states[0].enabled is True
    await d.invoke("usage.refresh", {})
    assert (await d.invoke("usage.summary", {})).summary.turns == 1


async def test_scan_is_incremental_and_counts_a_response_once(tmp_path):
    d = await daemon(tmp_path, "claude", "codex")
    home = d.paths.agent_home / ".claude"
    path = fx.claude_session(home, "s1", "/work/app", NOW - HOUR, [("one", "1"), ("two", "2")])
    # a fork copies history under another session id: the same message ids must not count twice
    fork = fx.claude_project_dir(home, "/work/app") / "s1-fork.jsonl"
    fork.write_text(path.read_text().replace('"sessionId": "s1"', '"sessionId": "s1-fork"'))
    fx.codex_session(
        d.paths.agent_home / ".codex",
        "0199aaaa-0000-7000-8000-000000000002",
        "/work/app",
        NOW - HOUR,
        [("a", "b")],
    )
    await d.invoke("usage.refresh", {})
    snap = await d.invoke("usage.summary", {"provider": "claude"})
    assert snap.summary.turns == 2 and snap.summary.input_tokens == 200
    assert snap.summary.total_tokens == 2 * (100 + 50 + 1000 + 200)
    assert snap.summary.cache_reuse_rate == pytest.approx(1000 / 1300)
    assert snap.summary.estimated_cost_usd == pytest.approx(
        2 * (100 * 3 + 50 * 15 + 1000 * 0.3 + 150 * 3.75 + 50 * 6) / 1e6
    )
    # new lines: only they are read, a half-written last line waits
    fx.write_jsonl(
        path,
        [
            fx.claude_user("s1", "/work/app", NOW, "three"),
            fx.claude_assistant("s1", "/work/app", NOW, "3"),
        ],
        append=True,
    )
    with open(path, "a") as f:
        f.write(json.dumps(fx.claude_assistant("s1", "/work/app", NOW + 1000, "4"))[:-10])
    await d.invoke("usage.refresh", {})
    assert (await d.invoke("usage.summary", {"provider": "claude"})).summary.turns == 3
    with open(path, "a") as f:
        f.write(json.dumps(fx.claude_assistant("s1", "/work/app", NOW + 1000, "4"))[-10:] + "\n")
    await d.invoke("usage.refresh", {})
    snap = await d.invoke("usage.summary", {})
    assert snap.summary.turns == 5 and {p.provider for p in snap.providers} == {"claude", "codex"}
    assert d.events_of("usage.updated")
    # a file replaced by a shorter one is read again from the start, its old rows dropped
    path.write_text(
        json.dumps(fx.claude_assistant("s9", "/work/app", NOW, "fresh", message_id="m9")) + "\n"
    )
    await d.invoke("usage.refresh", {})
    claude = (await d.invoke("usage.summary", {"provider": "claude"})).summary
    # the fork still holds the first two responses, the rewritten file one new
    assert claude.turns == 3
    # force reads everything again and lands on the same numbers
    await d.invoke("usage.refresh", {"force": True})
    assert (await d.invoke("usage.summary", {"provider": "claude"})).summary.turns == 3


async def test_scope_range_and_breakdowns(tmp_path):
    d = await daemon(tmp_path, "claude", "codex")
    d.store.conn.execute(
        "INSERT INTO projects(id,name,path,created_at) VALUES('p1','acme/web','/work/web',1)"
    )
    d.store.conn.execute(
        "INSERT INTO worktrees(id,project_id,name,path,branch,created_at) VALUES('w1','p1','fix','/ws/web/fix','fix',1)"
    )
    home = d.paths.agent_home / ".claude"
    fx.claude_session(home, "in-main", "/work/web", NOW - HOUR, [("a", "b")])
    fx.claude_session(
        home,
        "in-worktree",
        "/ws/web/fix/src",
        NOW - 2 * HOUR,
        [("a", "b")],
        model="claude-opus-4-6",
    )
    fx.claude_session(
        home, "elsewhere", "/other/notes", NOW - 3 * HOUR, [("a", "b")], model="claude-opus-9"
    )
    fx.claude_session(home, "old", "/work/web", NOW - 40 * 24 * HOUR, [("a", "b")])
    await d.invoke("usage.refresh", {})
    everything = await d.invoke("usage.summary", {"range": "all"})
    assert everything.summary.turns == 4 and everything.summary.sessions == 4
    assert everything.summary.has_unpriced_models is True  # claude-opus-9 has no price
    month = await d.invoke("usage.summary", {"range": "30d"})
    assert month.summary.turns == 3
    pepo = await d.invoke("usage.summary", {"range": "30d", "scope": "pepo"})
    assert pepo.summary.turns == 2 and pepo.summary.has_unpriced_models is False
    assert [r.label for r in pepo.projects] == [
        "acme/web"
    ] and pepo.summary.top_project == "acme/web"
    assert {r.label for r in month.projects} == {"acme/web", "notes"}
    assert {r.label for r in month.models} == {
        "claude-sonnet-4-5-20250929",
        "claude-opus-4-6",
        "claude-opus-9",
    }
    assert (
        len(month.daily) >= 1
        and sum(p.total_tokens for p in month.daily) == month.summary.total_tokens
    )
    assert [s.session_id for s in month.recent_sessions] == ["in-main", "in-worktree", "elsewhere"]
    assert month.recent_sessions[0].project_label == "acme/web"
    one = await d.invoke("usage.summary", {"range": "all", "project_id": "p1"})
    assert one.summary.turns == 3


async def test_opencode_database(tmp_path):
    d = await daemon(tmp_path, "opencode")
    folder = d.paths.agent_home / ".local" / "share" / "opencode"
    folder.mkdir(parents=True)
    db = sqlite3.connect(folder / "opencode.db")
    db.execute(
        "CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT, time_created INTEGER, time_updated INTEGER)"
    )
    db.execute(
        "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT)"
    )
    db.execute("INSERT INTO session VALUES ('ses_1', '/work/app', ?, ?)", (NOW - HOUR, NOW))
    data = {
        "role": "assistant",
        "modelID": "big-pickle",
        "providerID": "opencode",
        "cost": 0.0125,
        "tokens": {
            "input": 100,
            "output": 40,
            "reasoning": 10,
            "cache": {"read": 500, "write": 50},
        },
        "time": {"created": NOW - HOUR, "completed": NOW - HOUR + 5000},
    }
    db.execute(
        "INSERT INTO message VALUES ('msg_1', 'ses_1', ?, ?, ?)",
        (NOW - HOUR, NOW - HOUR, json.dumps(data)),
    )
    db.execute(
        "INSERT INTO message VALUES ('msg_0', 'ses_1', ?, ?, ?)",
        (NOW - HOUR, NOW - HOUR, json.dumps({"role": "user"})),
    )
    db.commit()
    await d.invoke("usage.refresh", {})
    snap = await d.invoke("usage.summary", {"provider": "opencode"})
    assert (
        snap.summary.turns == 1 and snap.summary.input_tokens == 650
    )  # input includes both cache buckets
    assert snap.summary.estimated_cost_usd == pytest.approx(0.0125)  # its own recorded cost
    assert snap.models[0].label == "opencode/big-pickle" and snap.projects[0].label == "app"
    # a later row is picked up, the first is not read twice
    data["tokens"]["input"] = 7
    db.execute(
        "INSERT INTO message VALUES ('msg_2', 'ses_1', ?, ?, ?)", (NOW, NOW, json.dumps(data))
    )
    db.commit()
    db.close()
    await d.invoke("usage.refresh", {})
    assert (await d.invoke("usage.summary", {"provider": "opencode"})).summary.turns == 2


# ---------------------------------------------------------------- counters


async def test_counters_follow_working_time_and_pull_requests(tmp_path, monkeypatch):
    d = await daemon(tmp_path)
    svc = d.service("usage")
    clock = {"now": 1_000_000}
    monkeypatch.setattr("pepo.usage.service.now_ms", lambda: clock["now"])
    agent = {"id": "as_1", "agent": "claude", "state": "working", "ended_at": None}
    d.publish("agent.status", {"agent": agent})
    d.publish("agent.status", {"agent": agent})  # the same state again is not a second start
    clock["now"] += 90_000
    d.publish("agent.status", {"agent": {**agent, "state": "done"}})
    clock["now"] += 10_000
    d.publish("agent.status", {"agent": agent})  # a second run of work
    clock["now"] += 30_000
    d.publish("agent.status", {"agent": {**agent, "ended_at": clock["now"]}})
    stats = await d.invoke("usage.stats", {})
    assert stats.total_agents_spawned == 2 and stats.total_agent_time_ms == 120_000
    assert stats.first_event_at == 1_000_000
    d.store.conn.execute("INSERT INTO projects(id,name,path,created_at) VALUES('p1','n','/p',1)")
    d.store.conn.execute(
        "INSERT INTO worktrees(id,project_id,name,path,branch,created_at) VALUES('w1','p1','fix','/w','fix',1)"
    )
    for _ in range(2):  # a retry for the same branch is one pull request
        d.publish(
            "workspace.updated", {"worktree_id": "w1", "domain": "review", "action": "create"}
        )
    d.publish("workspace.updated", {"worktree_id": "w1", "domain": "review", "action": "comment"})
    assert (await d.invoke("usage.stats", {})).total_prs_created == 1
    # work still running when the daemon stops is counted up to that moment
    d.publish("agent.status", {"agent": {**agent, "id": "as_2"}})
    clock["now"] += 5_000
    svc.shutdown()
    assert svc.stats().total_agent_time_ms == 125_000


# ---------------------------------------------------------------- plan usage


async def test_claude_statusline_report_and_codex_records(tmp_path):
    d = await daemon(tmp_path)
    payload = {
        "session_id": "s1",
        "rate_limits": {
            "five_hour": {"used_percentage": 37.5, "resets_at": (NOW + HOUR) // 1000},
            "seven_day": {"utilization": 12, "resets_at": "2099-01-01T00:00:00Z"},
        },
    }
    # reported by an agent's own status line: any caller may report, the numbers are clamped
    await d.invoke("usage.report-limits", {"payload": payload}, caller="terminal:t1")
    limits = {
        "primary": {"used_percent": 250, "window_minutes": 300, "resets_in_seconds": 3600},
        "plan_type": "pro",
    }
    fx.codex_session(
        d.paths.agent_home / ".codex",
        "0199aaaa-0000-7000-8000-000000000003",
        "/w",
        NOW - 60_000,
        [("a", "b")],
        limits=limits,
    )
    state = await d.invoke("usage.limits", {})
    by = {p.provider: p for p in state.limits}
    assert [(w.name, w.used_percent, w.window_minutes) for w in by["claude"].windows] == [
        ("session", 37.5, 300),
        ("weekly", 12.0, 10080),
    ]
    assert by["claude"].account_id is None and by["claude"].account_label == "System default"
    assert by["codex"].plan == "pro" and by["codex"].windows[0].used_percent == 100.0
    assert d.events_of("usage.updated")[-1]["kind"] == "limits"
    # a payload without limits changes nothing; a window past its reset reads as started anew
    await d.invoke(
        "usage.report-limits",
        {
            "payload": {
                "rate_limits": {
                    "five_hour": {"used_percentage": 80, "resets_at": (NOW - HOUR) // 1000}
                }
            }
        },
    )
    again = {p.provider: p for p in (await d.invoke("usage.limits", {})).limits}
    assert (
        again["claude"].windows[0].used_percent == 0.0
        and again["claude"].windows[0].resets_at is None
    )


def test_statusline_script_and_settings(tmp_path):
    d = FakeDaemon.open(tmp_path)
    settings = {"hooks": {}}
    # no usage service (a daemon started without it): nothing is added
    assert statusline.with_usage_statusline(d, settings, None) is settings
    d.register_service("usage", object())
    out = statusline.with_usage_statusline(d, settings, None)
    script = statusline.script_path(d.paths)
    assert (
        out["statusLine"] == {"type": "command", "command": f"'{script}'"}
        and "statusLine" not in settings
    )
    text = script.read_text()
    assert (
        text.startswith("#!/bin/sh") and '"rate_limits"' in text and "pepo.usage.statusline" in text
    )
    assert script.stat().st_mode & 0o777 == 0o700
    # the person's own status line is left alone, in the default folder or an account's
    home = d.paths.agent_home / ".claude"
    home.mkdir(parents=True)
    (home / "settings.json").write_text(
        json.dumps({"statusLine": {"type": "command", "command": "mine"}})
    )
    assert statusline.with_usage_statusline(d, settings, None) is settings
    account = tmp_path / "account-home"
    account.mkdir()
    assert "statusLine" in statusline.with_usage_statusline(
        d, settings, {"CLAUDE_CONFIG_DIR": str(account)}
    )
    (account / "settings.json").write_text("{ not json")
    assert (
        statusline.with_usage_statusline(d, settings, {"CLAUDE_CONFIG_DIR": str(account)})
        is settings
    )
    assert statusline.with_usage_statusline(d, None, None) is None


def test_statusline_script_runs_and_stays_silent(tmp_path, monkeypatch):
    """The script itself, with a stand-in for python: it forwards a payload with rate_limits once
    per interval and prints nothing; other payloads spawn nothing."""
    import subprocess
    import sys

    d = FakeDaemon.open(tmp_path)
    sink = tmp_path / "got.txt"
    fake_python = tmp_path / "fake-python"
    fake_python.write_text(f"#!/bin/sh\ncat >> {sink}\necho >> {sink}\n")
    fake_python.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(fake_python))
    script = statusline.ensure_script(d.paths)
    env = {"PATH": "/usr/bin:/bin", "PEPO_SOCKET": "/nowhere.sock", "PEPO_AGENT_SESSION_ID": "as_1"}

    def run(payload: str) -> str:
        res = subprocess.run(
            [str(script)], input=payload, capture_output=True, text=True, env=env, timeout=10
        )
        assert res.returncode == 0
        return res.stdout

    def sent() -> int:
        return sink.read_text().count("rate_limits") if sink.exists() else 0

    def wait_for(count: int) -> None:  # the forward runs in the background
        deadline = time.time() + 10
        while sent() < count and time.time() < deadline:
            time.sleep(0.05)

    assert run('{"model": {"id": "x"}}') == ""
    assert run('{"rate_limits": {"five_hour": {"used_percentage": 1}}}\n') == ""
    wait_for(1)
    assert sent() == 1
    assert run('{"rate_limits": {"five_hour": {"used_percentage": 2}}}') == ""
    time.sleep(1.0)
    assert sent() == 1  # inside the 15 s interval: not sent again, and the first payload had none
    without_socket = {k: v for k, v in env.items() if k != "PEPO_SOCKET"}
    res = subprocess.run(
        [str(script)],
        input='{"rate_limits": {}}',
        capture_output=True,
        text=True,
        env=without_socket,
        timeout=10,
    )
    assert res.returncode == 0 and res.stdout == ""
    assert c.USAGE_PROVIDERS == ("claude", "codex", "opencode", "muse")


def test_statusline_script_takes_the_folder_as_plain_text(tmp_path):
    """A PEPO_HOME with shell characters in its name is a name, not a command."""
    import subprocess

    from pepo.contracts.paths import PepoPaths

    root = tmp_path / "it's $(touch PWNED) home"
    paths = PepoPaths(
        home=root, workspaces=root / "w", skills_home=root / "s", agent_home=root / "a"
    )
    paths.ensure()
    script = statusline.ensure_script(paths)
    env = {"PATH": "/usr/bin:/bin", "PEPO_SOCKET": "/nowhere.sock", "PEPO_AGENT_SESSION_ID": "as_1"}
    res = subprocess.run(
        [str(script)],
        input='{"rate_limits": {}}',
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=10,
    )
    assert res.returncode == 0 and res.stdout == ""
    assert (paths.run_dir / "statusline-as_1.stamp").exists()
    assert not list(tmp_path.glob("**/PWNED"))
