"""Lane M: the pure parts (error mapping, backoff, asked-by, mention matching, splitting) and
tools/fake-gh itself."""

from __future__ import annotations

import asyncio
import os

import pytest

from pepo.connectors.github.asked_by import ASKED_BY_MAX_CHARS, asked_by_line, with_asked_by
from pepo.connectors.github.connector import _api_path, _num_from_url
from pepo.connectors.github.gh import GhRunner, classify, parse_json_stream
from pepo.connectors.github.polling import (
    MAX_BACKOFF_S,
    PollError,
    backoff_s,
    iso_ms,
    iso_now,
    mention_regex,
    ms_iso,
    poll_interval_s,
    split_text,
)
from tests.fakes.github import FAKE_GH, FakeGitHub
from tests.waiting import patience


@pytest.mark.parametrize(
    "text,code",
    [
        ("gh: API rate limit exceeded for user ID 1. (HTTP 403)", "rate_limited"),
        ("gh: You have exceeded a secondary rate limit (HTTP 403)", "rate_limited"),
        ("HTTP 403: abuse detection mechanism", "rate_limited"),
        ("gh: Too Many Requests (HTTP 429)", "rate_limited"),
        ("gh: Bad credentials (HTTP 401)", "needs_token"),
        ("To get started with GitHub CLI, please run:  gh auth login", "needs_token"),
        ("gh: Resource not accessible by integration (HTTP 403)", "forbidden"),
        ("gh: Not Found (HTTP 404)", "not_found"),
        ("gh: Validation Failed (HTTP 422)", "validation"),
        ("error connecting to api.github.com", "network"),
        ("something odd", "unknown"),
    ],
)
def test_classify(text, code):
    assert classify(text) == code


def test_post_retryable_by_code():
    assert PollError("rate_limited", "x").retryable_post
    assert PollError("network", "x").retryable_post
    assert not PollError("not_found", "x").retryable_post
    assert not PollError("needs_token", "x").retryable_post


def test_poll_error_redacts():
    e = PollError("unknown", "token ghp_" + "a" * 36 + " leaked")
    assert "ghp_" not in str(e) and "***" in e.message


def test_backoff():
    assert backoff_s("rate_limited", 1, 60) == 60
    assert backoff_s("rate_limited", 2, 60) == 120
    assert backoff_s("rate_limited", 1, 60, retry_after=300) == 300
    assert backoff_s("rate_limited", 9, 60) == MAX_BACKOFF_S
    assert backoff_s("network", 1, 60) == 60
    assert backoff_s("network", 3, 60) == 240
    assert backoff_s("network", 20, 60) == MAX_BACKOFF_S
    assert backoff_s("network", 1, 0.05) == 0.05


def test_poll_interval_env(monkeypatch):
    assert poll_interval_s() == 60
    monkeypatch.setenv("PEPO_CONNECTOR_POLL_S", "0.5")
    assert poll_interval_s() == 0.5
    monkeypatch.setenv("PEPO_CONNECTOR_POLL_S", "nope")
    assert poll_interval_s() == 60


def test_times():
    assert iso_ms("2026-12-11T10:00:00Z") == iso_ms("2026-12-11T10:00:00.000Z")
    assert ms_iso(iso_ms("2026-12-11T10:00:00.123Z")) == "2026-12-11T10:00:00.123Z"
    assert iso_ms(None) == 0 and iso_ms("garbage") == 0
    whole = iso_now(ms=False)
    assert whole.endswith("Z") and "." not in whole
    assert iso_ms(iso_now()) - iso_ms(iso_now(back_ms=5000)) >= 4990


def test_mention_regex():
    m = mention_regex("@scout")
    assert m.search("hey @scout, look") and m.search("(@Scout)") and m.search("@scout")
    assert not m.search("@scout-bot") and not m.search("me@scout.dev") and not m.search("@scouts")


def test_split_text():
    assert split_text("short", 10) == ["short"]
    text = "para one\n\npara two is longer\n\nthree"
    parts = split_text(text, 20)
    assert all(len(p) <= 20 for p in parts) and " ".join(parts).count("para") == 2
    assert split_text("x" * 25, 10) == ["x" * 10, "x" * 10, "x" * 5]


def test_asked_by():
    assert asked_by_line([], "Scout") is None
    assert asked_by_line(["maya"], "Scout") == "asked by maya via Scout"
    assert asked_by_line(["maya", "lee", "maya"], "Scout") == "asked by maya, lee via Scout"
    many = [f"person-number-{i}" for i in range(20)]
    line = asked_by_line(many, "Scout")
    assert line is not None and len(line) <= ASKED_BY_MAX_CHARS and "others via Scout" in line
    long = asked_by_line(["x" * 300, "lee"], "Scout")
    assert long is not None and len(long) <= ASKED_BY_MAX_CHARS
    assert long.endswith("and 1 other via Scout") and "…" in long
    assert with_asked_by("Done.", ["maya"], "Scout") == "Done.\n\nasked by maya via Scout"
    already = "Done.\n\nAsked by maya via Scout"
    assert with_asked_by(already, ["maya"], "Scout") == already
    assert with_asked_by("Done.", [], "Scout") == "Done."


def test_url_helpers():
    assert _num_from_url("https://api.github.com/repos/o/r/issues/12") == 12
    assert _num_from_url("https://api.github.com/repos/o/r/pulls/7") == 7
    assert _num_from_url("https://github.com/o/r/pull/7#discussion_r1") == 7
    assert _num_from_url(None) is None
    assert _api_path("https://api.github.com/repos/o/r/issues/comments/5") == (
        "repos/o/r/issues/comments/5"
    )
    assert _api_path("https://ghe.acme.com/api/v3/repos/o/r") == "repos/o/r"


def test_parse_json_stream():
    assert parse_json_stream("") is None
    assert parse_json_stream('{"a":1}') == {"a": 1}
    assert parse_json_stream("[1,2][3]\n") == [1, 2, 3]
    assert parse_json_stream('{"a":1}{"b":2}') == [{"a": 1}, {"b": 2}]


async def test_fake_gh_paginate_fields_and_errors(monkeypatch):
    assert os.access(FAKE_GH, os.X_OK)
    async with FakeGitHub() as gh:
        for k, v in gh.env().items():
            monkeypatch.setenv(k, v)
        gh.add_repo("o/r")
        for i in range(5):
            gh.add_issue("o/r", f"t{i}")
        run = GhRunner()
        got = await run.api("repos/o/r/issues?per_page=2&state=all", paginate=True)
        assert sorted(i["number"] for i in got) == [1, 2, 3, 4, 5]
        one = await run.api("repos/o/r/issues?per_page=2&state=all")
        assert len(one) == 2
        made = await run.api(
            "repos/o/r/issues/1/comments", method="POST", fields={"body": "a=b\nc"}
        )
        assert made["body"] == "a=b\nc" and gh.posted()[0]["body"] == "a=b\nc"
        with pytest.raises(PollError) as e:
            await run.api("repos/o/missing/issues")
        assert e.value.code == "not_found"
        gh.fail_next("/user", 403, "You have exceeded a secondary rate limit")
        with pytest.raises(PollError) as e:
            await run.api("user")
        assert e.value.code == "rate_limited"
    with pytest.raises(PollError) as e:  # server gone
        await GhRunner().api("user")
    assert e.value.code == "network"


async def test_gh_timeout(monkeypatch, tmp_path):
    slow = tmp_path / "slow-gh"
    slow.write_text("#!/bin/sh\nsleep 5\n")
    slow.chmod(0o755)
    monkeypatch.setenv("PEPO_GH_BIN", str(slow))
    with pytest.raises(PollError) as e:
        await GhRunner(timeout_s=0.2).api("user")
    assert e.value.code == "network"
    await asyncio.sleep(0)


async def test_cancelled_gh_call_does_not_leave_gh_running(monkeypatch, tmp_path):
    """Stopping the connector mid-call (daemon shutdown) kills the gh child process."""
    pidfile = tmp_path / "pid"
    slow = tmp_path / "slow-gh"
    slow.write_text(
        "#!/usr/bin/env python3\nimport os, time\n"
        f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\ntime.sleep(30)\n"
    )
    slow.chmod(0o755)
    monkeypatch.setenv("PEPO_GH_BIN", str(slow))
    task = asyncio.create_task(GhRunner().api("user"))
    for _ in patience():
        if pidfile.exists() and pidfile.read_text():
            break
        await asyncio.sleep(0.02)
    pid = int(pidfile.read_text())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    alive = True
    for _ in patience():
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            alive = False
            break
        await asyncio.sleep(0.02)
    if alive:
        os.kill(pid, 9)
    assert not alive


async def test_poke_during_a_poll_is_not_lost(monkeypatch):
    """A poke that lands while a pass runs starts the next pass at once, not an interval later."""
    from pepo.connectors.github.polling import PollingConnector

    monkeypatch.setenv("PEPO_CONNECTOR_POLL_S", "30")
    gate = asyncio.Event()
    passes: list[int] = []

    class Slow(PollingConnector):
        kind = "test"

        async def _poll(self) -> None:
            passes.append(len(passes))
            if len(passes) == 1:
                await gate.wait()

    class Ctx:
        config = type("C", (), {"id": "conn_x", "settings": {}})()

        def set_status(self, *a):
            pass

    c = Slow(Ctx())  # type: ignore[arg-type]
    await c.start()
    for _ in patience():
        if passes:
            break
        await asyncio.sleep(0.01)
    c.poke()  # while the first pass is still running
    gate.set()
    for _ in patience():
        if len(passes) >= 2:
            break
        await asyncio.sleep(0.01)
    await c.stop()
    assert len(passes) >= 2
